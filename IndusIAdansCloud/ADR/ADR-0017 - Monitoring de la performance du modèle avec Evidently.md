# ADR-0017 : Monitoring de la performance du modèle avec Evidently

- Status: Accepted (mis en œuvre)
- Date: 2026-12-08
- Deciders: Romain
- Tags: `monitoring`, `ml`, `drift`, `mlflow`

## Context

Les ADR-0014 à 0016 surveillent le **système** : l'API répond-elle, vite et sans erreur ? Mais une API en parfaite santé peut servir un modèle qui se trompe de plus en plus. Les commandes changent (saison, nouvelle zone, météo), et le modèle a été entraîné sur des commandes passées.

Aujourd'hui, la qualité du modèle n'est mesurée **qu'hors ligne**, au moment de l'entraînement, sur un jeu d'évaluation tiré de l'historique (ADR-0010). L'ADR-0010 relevait cette limite : « les garde-fous jugent le candidat sur des commandes passées, pas sur son comportement réel en production ».

Nous avons pourtant tout ce qu'il faut pour mesurer la performance **réelle** :
- chaque prédiction est enregistrée avec sa probabilité, sa décision et la version du modèle (`predictions`) ;
- la vraie réponse (`express_eligible`) arrive plus tard, avec l'import ERP horaire (`outcome_recorded_at`) ;
- les données d'entraînement de chaque modèle sont figées dans un snapshot DuckLake, référencé dans son run MLflow.

Trois questions se posent :
1. **Dérive des données** : les commandes récentes ressemblent-elles encore à celles de l'entraînement ?
2. **Dérive des prédictions** : la part de commandes déclarées éligibles change-t-elle ?
3. **Performance réelle** : sur les commandes dont on connaît maintenant le résultat, le modèle a-t-il eu raison ?

## Decision

Nous mesurons la dérive et la performance réelle du modèle avec **Evidently** (bibliothèque Python open source, licence Apache 2.0), dans une **tâche Prefect**. Les rapports et les scores sont enregistrés dans **MLflow**, et les indicateurs clés sont envoyés à **Traceway** pour les alertes.

### Flow `model-monitoring`

Un nouveau flow Prefect (`src/orchestration/flows.py`), lancé **une fois par jour** (`MODEL_MONITORING_CRON`, par défaut `0 6 * * *`), et à la demande depuis l'interface Prefect. Sa tâche `monitor-model` :

1. **Référence** : les données d'entraînement du champion, lues dans le snapshot DuckLake enregistré dans son run MLflow. Un champion entraîné sur les données synthétiques est comparé à ces mêmes données (le générateur est déterministe) ; à défaut, à l'historique étiqueté antérieur à la période. La probabilité de référence est celle que le champion donne à ces données.
2. **Période courante** : les commandes reçues et prédites ces **7 derniers jours** (`MODEL_MONITORING_WINDOW_DAYS`), jointes à leur prédiction et, quand elle est connue, à leur vraie réponse.
3. **Rapport Evidently** :
   - dérive des 12 variables du modèle (`FEATURE_COLUMNS`), avec les tests par défaut d'Evidently selon le type de variable ;
   - dérive de la probabilité prédite et de la part de commandes éligibles ;
   - qualité de classification (précision, rappel, ROC AUC, matrice de confusion) sur les commandes dont la réponse est connue, par version du modèle.
4. **Enregistrement dans MLflow**, dans une expérience dédiée `livraison-express-monitoring` : un run par exécution, avec le rapport HTML en artefact, les indicateurs en métriques, et en tags la version du champion et la période analysée.
5. **Envoi à Traceway** : les mêmes indicateurs sous forme de jauges OpenTelemetry, et un log structuré « monitoring du modèle » (ADR-0016).

Si moins de `MIN_MONITORING_ROWS = 200` commandes ont une réponse connue sur la période, la qualité réelle n'est pas calculée (score trop bruité). La dérive des données est calculée dans tous les cas.

### Métriques et alertes

| Jauge (attribut `model_version`) | Source | Alerte |
|---|---|---|
| `ml.production.precision` | qualité réelle sur 7 jours | < 0,85, le seuil `MIN_PRECISION` de l'ADR-0010 |
| `ml.production.roc_auc` | qualité réelle sur 7 jours | — (suivi) |
| `ml.production.roc_auc_drop` | score d'entraînement de la version moins son score réel | > 0,05 |
| `ml.drift.share` | part des variables en dérive | ≥ 0,5 (dérive du jeu de données au sens d'Evidently) |
| `ml.positive_rate.shift` | écart de la part d'éligibles du champion avec son entraînement, sur ses seules prédictions (au moins 200) | > 0,05, le seuil `MAX_POSITIVE_RATE_SHIFT` de l'ADR-0010 |
| `ml.training.awaiting_decision` | 1 si le dernier candidat est un challenger (ADR-0010) | ≥ 1 : une décision humaine est attendue |
| `ml.training.roc_auc`, `ml.training.precision` | dernier entraînement (ADR-0016) | — (suivi seulement) |

**Une alerte prévient un humain. Elle ne déclenche pas de réentraînement automatique.** Le réentraînement reste fondé sur le volume de nouvelles données (ADR-0009). En cas d'alerte, l'humain lit le rapport Evidently dans MLflow, puis décide : lancer `reentrainement-force`, faire un rollback (ADR-0010) ou attendre.

### Exécution

- Evidently est ajouté au groupe de dépendances `orchestration` : il est présent dans l'image de l'orchestrateur, pas dans celle de l'API.
- Evidently 0.7.23, sa dernière version, ne fonctionne pas avec pandas 3.1 ([evidently#1974](https://github.com/evidentlyai/evidently/issues/1974)) : pandas est limité à `<3.1`, à relâcher quand la correction sera publiée.
- Evidently envoie par défaut des statistiques d'usage à son éditeur : elles sont désactivées (`DO_NOT_TRACK=1`), rien ne sort du VPS (ADR-0012). Les rapports HTML sont autonomes (environ 4 Mo, sans script externe).
- Le flow tourne dans le processus `serve()` existant, sans service de plus.
- La logique de calcul (préparation des jeux, seuils) est dans `src/training/monitoring.py`. Evidently n'y est appelé qu'à un seul endroit.

### Justification

- **Evidently** : il couvre la dérive des données, la dérive des prédictions et la qualité de classification dans une seule bibliothèque. Ses tests statistiques sont choisis selon le type de variable, et il produit un rapport HTML lisible par une personne du métier.
- **Une tâche Prefect plutôt qu'un service** : on réutilise l'orchestrateur existant (planification, reprises, historique), sans mémoire réservée en plus sur le VPS.
- **Les rapports dans MLflow** : ils restent à côté des modèles qu'ils jugent, sans limite de durée. On peut comparer le score d'entraînement et le score réel d'une même version.
- **Les indicateurs dans Traceway** : les alertes ML arrivent au même endroit et par le même canal que les alertes système.
- **Les mêmes seuils que l'ADR-0010** : la règle qui décide la promotion sert aussi à surveiller le modèle en service. Un modèle promu à 0,85 de précision doit tenir 0,85 en production.
- **Une fenêtre de 7 jours, un calcul quotidien** : la réponse arrive avec l'import horaire, et une semaine lisse les variations de jour (week-end, heures). Calculer plus souvent ajouterait du bruit, pas d'information.
- **Pas de réentraînement automatique sur dérive** : une dérive peut venir d'une erreur dans l'ERP plutôt que d'un vrai changement. Réentraîner sur des données fausses serait pire qu'attendre.

## Consequences

**Positives**
- On mesure enfin la performance **en production**, sur les vraies commandes. Cela répond à la limite « hors ligne » des garde-fous de l'ADR-0010.
- Une dérive est détectée avant de devenir une baisse de performance visible par les clients.
- Chaque jour, un rapport HTML est archivé dans MLflow : c'est l'historique de la santé du modèle.

**Négatives**
- La qualité réelle arrive **en retard** : elle dépend de l'arrivée des vraies réponses. Une semaine de mauvaises prédictions peut passer avant l'alerte.
- Sur des données simulées, la dérive dépend du simulateur : les alertes de démonstration seront peut-être à provoquer volontairement.
- Une dépendance lourde de plus dans l'image de l'orchestrateur, et une API d'Evidently qui a beaucoup changé entre ses versions.
- Les seuils de dérive sont génériques : ils sont à ajuster quand on aura vu de vraies variations.

**Neutres**
- Le mode shadow (ADR-0010) reste la seule façon de comparer un challenger sur des commandes réelles. Ce flow surveille seulement le champion en service.

**Mesures d'atténuation**
- Fixer la version d'Evidently et isoler son appel dans une seule fonction, pour faciliter les mises à jour.
- Un test vérifie le flow sur des données synthétiques avec une dérive provoquée (par exemple, toutes les commandes en zone `rural` avec de la neige).
- Revoir les seuils lors de la revue trimestrielle du modèle (ADR-0010).

## Alternatives considered

- **Evidently en service auto-hébergé** (interface et tableaux de bord) : plus visuel, mais un service et une base de plus sur le VPS, alors que MLflow et Traceway affichent déjà rapports et courbes ; écarté.
- **NannyML** : il estime la performance **sans** la vraie réponse. C'est utile quand elle n'arrive jamais, mais nous la recevons avec l'import ERP ; écarté.
- **whylogs / WhyLabs** : profils statistiques légers, mais la plateforme d'analyse est un SaaS ; écarté.
- **Calculs maison (pandas, scipy) seulement envoyés à Traceway** : aucune dépendance, mais il faudrait réécrire les tests de dérive et les rapports ; écarté.
- **Plateformes SaaS** (Arize, Fiddler) : complètes, mais payantes et les données sortent du VPS (ADR-0012) ; écartées.
- **Réentraîner automatiquement en cas de dérive** : réactif, mais risqué si la dérive vient d'une erreur de données ; écarté au profit d'une alerte.

## Mise à jour (2026-12-10) : la dérive des prédictions ne lit que le champion

**Constat.** Le 2026-12-10, le monitoring a alerté : « part d'éligibles : 42,9 % contre 19,0 % à l'entraînement ». C'était un faux positif. Les 70 prédictions de la semaine venaient presque toutes de la version 3 (seuil 0,5, environ 41 % de « oui »), alors que la référence était celle de la version 433, devenue champion la veille (seuil 0,836, 19 % de « oui »). Une version qui décide à un autre seuil ne se compare pas à la référence d'une autre.

**Décision.**

- La dérive des prédictions (probabilité) et la part d'éligibles ne portent plus que sur les prédictions du champion, et seulement à partir de 200 (`MIN_MONITORING_ROWS`). En dessous, elles ne sont pas mesurées : pas de métrique, pas d'alerte.
- La dérive des données reste mesurée sur toute la période : les variables ne dépendent d'aucun modèle.
- La qualité réelle était déjà calculée par version, à son propre seuil.

**Limite assumée de l'exercice.** Les prédictions n'existent que quand une commande passe par l'API, c'est-à-dire quand on utilise la page logisticien. Les commandes du simulateur ERP vont directement dans l'historique, sans prédiction. Le monitoring a donc rarement assez de prédictions pour mesurer la qualité réelle ou la dérive des prédictions. Nous ne compensons pas cette limite du contexte simulé, par exemple en faisant prédire chaque commande importée. Dans un système réel, chaque commande passerait par l'API.

**Alertes ajoutées.**

- « Challenger en attente de décision » : la jauge `ml.training.awaiting_decision` vaut 1 quand un candidat est bloqué par un garde-fou. Traceway n'alerte pas sur un log, d'où cette métrique.
- « Monitoring du modèle en échec » : un échec du flow quotidien ne restait visible que dans Prefect (ADR-0014).

## Links

- Related ADRs : [[ADR-0014 - Monitoring des métriques et de l'état de santé avec Traceway]], [[ADR-0016 - Monitoring des logs avec Traceway]], [[ADR-0001 - Stockage des commandes]], [[ADR-0002 - Stockage des artefacts de modele]], [[ADR-0009 - Orchestration du réentraînement]], [[ADR-0010 - Garde-fous métier et contrôle humain de la promotion]]
- External references :
  - [Evidently : documentation](https://docs.evidentlyai.com/)
  - [Evidently : dépôt GitHub](https://github.com/evidentlyai/evidently)
  - [Google : Rules of Machine Learning (surveiller le modèle en production)](https://developers.google.com/machine-learning/guides/rules-of-ml)
