# ADR-0016 : Monitoring des logs avec Traceway

- Status: Accepted (mise en œuvre en cours)
- Date: 2026-12-08
- Deciders: Romain
- Tags: `monitoring`, `observabilité`, `logs`, `rgpd`

## Context

L'application écrit déjà des logs avec le module `logging` de Python :
- le worker : modèle indisponible, commande invalide, diffusion en échec ;
- le flux ERP : activation, coupure, ERP injoignable ;
- le diffuseur SSE : navigateur trop lent ;
- l'import ERP : bilan, commandes rejetées ;
- les tâches Prefect, avec `get_run_logger()` : décision de réentraîner, par exemple.

Ces logs partent sur la sortie standard, et ceux de Prefect aussi dans son interface. On les lit dans Coolify, conteneur par conteneur. Cela a des limites :
- aucune recherche entre services (API, worker, orchestrateur) ou entre déploiements ;
- aucune alerte sur un message d'erreur ;
- aucun lien entre un log et la requête qui l'a produit ;
- une durée de conservation qui dépend de Docker et de Coolify, pas d'une décision du projet.

Les scores d'entraînement posent une question à part : où les garder, et où les surveiller ? **MLflow** les enregistre déjà à chaque run, sans limite de durée et rattachés au modèle et au snapshot DuckLake qui les ont produits (ADR-0002, ADR-0010). MLflow ne sait pas les envoyer en OpenTelemetry : son export OpenTelemetry ne concerne que le *tracing* d'applications à base de LLM.

L'ADR-0012 impose aussi des règles aux journaux : pas de donnée personnelle superflue, et **6 mois au plus** pour ceux qui contiennent des adresses IP.

## Decision

Nous envoyons les logs de l'API, du worker et de l'orchestrateur Prefect à **Traceway** (plateforme choisie dans l'ADR-0014) par **OpenTelemetry**, en gardant la sortie standard. **MLflow reste la référence** pour les informations d'entraînement et les scores. Traceway en reçoit une copie, pour la surveillance et les alertes.

### Envoi des logs

- **Double sortie** : le module `telemetry` ajoute au `logging` Python un *handler* OpenTelemetry qui exporte en OTLP vers Traceway. La sortie standard reste active : les logs restent lisibles dans Coolify si Traceway est indisponible.
- **Logs de Prefect** : `get_run_logger()` renvoie un logger Python standard. Une fois le *handler* installé dans le processus `serve()` de l'orchestrateur, les logs des tâches partent vers Traceway **et** vers l'interface Prefect, sans modifier les flows.
- **Corrélation** : chaque log émis pendant une trace porte son `trace_id` et son `span_id` (ADR-0015). Depuis une trace, on voit ses logs, et inversement.
- **Niveaux** : `INFO` et au-dessus en prod et en preprod, `DEBUG` seulement en local. Le niveau se règle par `LOG_LEVEL`.

### Scores d'entraînement : MLflow d'abord, Traceway en copie

À la fin de la tâche `train`, au moment où le code enregistre le run dans MLflow, il émet aussi vers Traceway :
- un **log structuré** « entraînement terminé », avec ces attributs : `model_version`, `run_id`, `roc_auc`, `precision`, `recall`, `training_rows`, `promotion_decision` ;
- les **jauges** de l'ADR-0017 (scores du dernier modèle entraîné).

```
tâche Prefect "train"
   ├─ mlflow.log_metric(...)        ──▶ MLflow    (référence, sans limite de durée)
   └─ log structuré + jauges OTel   ──▶ Traceway  (tableau de bord et alertes, 30 jours)
```

Ainsi, **Prefect** dit si le traitement s'est bien passé, **MLflow** dit ce que vaut le modèle produit, et **Traceway** réunit les deux pour surveiller et alerter.

### Contenu et conservation

- **Contenu** :
  - uniquement des identifiants : `order_id`, `model_version`, `run_id`, numéro d'import ;
  - **jamais** les variables d'une commande, ni un secret, ni une URL de connexion (elles contiennent des mots de passe), ni le corps d'une requête.
- **Les journaux d'accès d'uvicorn ne sont pas exportés** vers Traceway : ils contiennent l'adresse IP des appelants, et les métriques et traces (ADR-0014, 0015) donnent déjà le débit, les codes de réponse et la latence.
- **Conservation** : **30 jours** dans Traceway, une durée suffisante pour analyser un incident. La rétention de Traceway n'est pas documentée : à vérifier à l'installation. Si elle n'existe pas, une tâche planifiée purgera les données plus anciennes.

### Alertes

En plus de celles de l'ADR-0014 :
- tout log `ERROR` ou `CRITICAL` du worker ou de l'orchestrateur, regroupé par message pour éviter les rafales ;
- l'échec de la tâche `import-erp` après ses 3 reprises ;
- un entraînement terminé avec `promotion_decision = challenger` : un humain doit trancher (ADR-0010).

### Justification

- **OpenTelemetry plutôt que la lecture des journaux Docker** : un seul protocole pour les trois signaux, et la corrélation avec les traces sans effort supplémentaire.
- **Garder la sortie standard** : la supervision ne doit pas devenir un point de panne du diagnostic.
- **MLflow reste la référence des scores** : il les garde sans limite et les relie au modèle et aux données (reproductibilité, ADR-0001). Traceway les purge au bout de 30 jours. Dupliquer à l'émission coûte une ligne de code et apporte les tableaux de bord et les alertes que MLflow n'a pas.
- **Exclure les journaux d'accès** : ils sont la principale source d'adresses IP. Les exclure évite d'appliquer à Traceway la conservation de 6 mois de l'ADR-0012, et les métriques contiennent déjà l'information utile.
- **30 jours** : on analyse un incident dans les jours qui suivent. Garder plus longtemps coûte du disque et prolonge la conservation de données liées aux commandes, sans usage identifié.

## Consequences

**Positives**
- On cherche dans les logs de tous les services au même endroit, et on passe directement d'un log à sa trace.
- Les erreurs du worker et de l'orchestrateur déclenchent une alerte, au lieu de rester dans un journal que personne ne lit.
- Un `challenger` en attente déclenche une notification, ce que l'ADR-0010 laissait à faire.
- La durée de conservation des logs devient une décision écrite.

**Négatives**
- Les logs existent en double (Coolify et Traceway, plus l'interface Prefect pour l'orchestrateur) : il y a plusieurs endroits où appliquer les règles de contenu.
- Les scores existent en deux exemplaires : si l'envoi vers Traceway échoue, MLflow reste juste, mais le tableau de bord est incomplet.
- La rétention automatique de Traceway n'est pas confirmée : une purge sera peut-être à écrire.
- Sans les journaux d'accès dans Traceway, l'enquête sur un abus (beaucoup d'appels depuis une même IP) passe par les journaux du proxy de Coolify.

**Neutres**
- Les journaux du proxy de Coolify gardent les adresses IP. Leur conservation reste réglée par Coolify (ADR-0012).

**Mesures d'atténuation**
- La relecture des PR vérifie les messages de log : pas de donnée de commande, pas de secret.
- Un test vérifie que les logs exportés ne contiennent pas les attributs interdits.

## Alternatives considered

- **Grafana Loki** : léger pour un outil de logs, mais un service et une interface de plus ; écarté au profit d'une plateforme unique (ADR-0014).
- **ELK ou OpenSearch** : recherche très puissante, mais plusieurs Go de mémoire ; écarté.
- **Seulement les journaux de Coolify et l'interface Prefect** : déjà en place, mais sans recherche entre services, sans alerte et sans corrélation ; gardés en secours.
- **Traceway comme référence des scores, à la place de MLflow** : un seul endroit, mais 30 jours de conservation et aucun lien avec le modèle et les données ; écarté.
- **Faire lire MLflow par Traceway** : impossible, Traceway ne reçoit que de l'OTLP ; il faudrait un service intermédiaire de plus ; écarté.
- **Exporter aussi les journaux d'accès** : utile pour la sécurité, mais cela fait entrer les adresses IP dans Traceway ; écarté.

## Links

- Related ADRs : [[ADR-0014 - Monitoring des métriques et de l'état de santé avec Traceway]], [[ADR-0015 - Monitoring des traces avec Traceway]], [[ADR-0017 - Monitoring de la performance du modèle avec Evidently]], [[ADR-0002 - Stockage des artefacts de modele]], [[ADR-0005 - Sécurisation des entrées, sorties et accès à la donnée]], [[ADR-0009 - Orchestration du réentraînement]], [[ADR-0010 - Garde-fous métier et contrôle humain de la promotion]], [[ADR-0012 - Conformité RGPD]]
- External references :
  - [OpenTelemetry : logs](https://opentelemetry.io/docs/concepts/signals/logs/)
  - [Prefect : logging](https://docs.prefect.io/v3/develop/logging)
