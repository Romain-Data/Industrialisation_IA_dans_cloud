# ADR-0015 : Monitoring des traces avec Traceway

- Status: Accepted
- Date: 2026-12-08
- Deciders: Romain
- Tags: `monitoring`, `observabilité`, `traces`

## Context

Une commande traverse plusieurs composants avant d'être prédite :

1. elle arrive par `POST /v1/orders` ou par le flux ERP (ADR-0013) ;
2. elle est enregistrée dans PostgreSQL, puis publiée dans la file RabbitMQ `orders` ;
3. le worker la consomme, calcule la prédiction et l'enregistre ;
4. la prédiction est diffusée par l'échange `predictions`, puis envoyée en SSE au navigateur du logisticien.

Quand une prédiction arrive en retard, les métriques (ADR-0014) le montrent, mais elles ne disent pas **où** le temps est passé : base de données, attente dans la file, chargement du modèle ou calcul. Une **trace** suit une requête de bout en bout. Elle est découpée en étapes (*spans*), avec la durée de chacune.

Le flow Prefect `erp-pipeline` (ADR-0009) enchaîne lui aussi plusieurs étapes : import, décision, entraînement. L'interface Prefect affiche la durée de chaque tâche, mais pas leur détail (lecture MongoDB, écriture DuckLake, enregistrement MLflow).

Prefect 3 contient une télémétrie OpenTelemetry des runs (`prefect/telemetry/run_telemetry.py`). Mais elle s'active par un réglage de Prefect Cloud (`cloud.enable_orchestration_telemetry`). On ne peut pas compter dessus avec notre serveur auto-hébergé.

## Decision

Nous traçons l'API, le worker et l'orchestrateur avec **OpenTelemetry**, et nous envoyons les traces à **Traceway** (plateforme choisie dans l'ADR-0014).

- **Instrumentation automatique** :
  - FastAPI : une trace par requête HTTP (mêmes exclusions que l'ADR-0014 : `/health/*` et flux SSE) ;
  - SQLAlchemy : un *span* par requête SQL ;
  - PyMongo : lectures de l'ERP (import et flux temps réel).
- **Propagation à travers RabbitMQ** : le contexte de trace (en-tête `traceparent`, standard W3C) est ajouté aux en-têtes du message publié dans `orders`, puis relu par le worker. Une seule trace couvre ainsi l'API, l'attente dans la file et la prédiction. Le flux ERP du logisticien ouvre une trace par nouvelle commande (`erp_stream.order`), que le worker poursuit de la même façon. L'échange `predictions` n'est pas tracé : sa seule suite est l'envoi SSE, qui ne l'est pas non plus. Cette propagation est écrite dans `src/infrastructure/rabbitmq.py`, derrière les contrats `OrderQueue` et `PredictionEvents` ; le domaine n'en dépend pas.
- ***Spans* manuels** pour les étapes que l'instrumentation automatique ne voit pas :
  - `worker.handle_order` et `predict` dans le worker ;
  - un *span* par tâche Prefect (`import-erp`, `decide-retraining`, `train`, et `monitor-model` de l'ADR-0017), avec en attributs le nombre de commandes traitées, la décision et la version du modèle produit.
- **Attributs** : `order_id` (identifiant pseudonymisé, ADR-0012), `model_version`, `decision`. **Aucune variable de la commande** (distance, montant, zone…) et aucune adresse IP n'entre dans les *spans*.
- **Requêtes hors trace écartées** : les sondes de santé, le rechargement du modèle et la lecture de l'ERP interrogent les bases en boucle, hors de toute requête tracée. Un échantillonneur (`DropOrphanClientSpans`) écarte ces requêtes SQL ou MongoDB isolées ; les mêmes requêtes, faites pendant une trace, sont gardées.
- **Échantillonnage** : **100 %** des traces. Le volume est faible : au plus environ une commande par seconde quand l'ERP simulé tourne. À revoir si le volume augmente, avec un échantillonnage par ratio (`parentbased_traceidratio`).
- **Lien avec les logs** : les logs émis pendant une trace portent son `trace_id` (ADR-0016).

### Justification

- **Propager le contexte dans RabbitMQ** : sans cela, l'API et le worker produisent deux traces sans lien. L'attente dans la file, première cause de retard possible, reste alors invisible.
- **L'instrumentation automatique d'abord** : elle couvre HTTP, SQL et MongoDB sans toucher au code métier. Les *spans* manuels se limitent aux étapes qu'elle ne voit pas.
- **Nos propres *spans* Prefect plutôt que sa télémétrie intégrée** : ils fonctionnent avec le serveur auto-hébergé, et ils portent les informations métier (commandes importées, version produite).
- **Tout échantillonner** : à ce volume, le coût de stockage est faible, et une trace rare, comme une erreur, n'est jamais perdue.
- **Pas de variables métier dans les traces** : la minimisation de l'ADR-0012 s'applique aussi à la télémétrie. L'`order_id` suffit pour retrouver la commande en base.

## Consequences

**Positives**
- On voit où passe le temps d'une commande, de la réception à l'affichage chez le logisticien.
- Une erreur du worker se rattache à la requête qui l'a provoquée.
- Les étapes lentes de l'import ERP ou de l'entraînement deviennent visibles.

**Négatives**
- La propagation dans RabbitMQ est du code à maintenir : `pika` n'a pas d'instrumentation automatique utilisable ici. Le contexte est écrit dans les en-têtes AMQP par `RabbitMQOrderQueue`, et testé contre un vrai broker.
- Le flux SSE n'est pas tracé, car c'est une connexion longue. La dernière étape (l'envoi au navigateur) n'est mesurée que par le compteur d'événements abandonnés.
- Davantage de dépendances OpenTelemetry dans les images de l'API et de l'orchestrateur.

**Neutres**
- Les traces de Prefect complètent son interface, elles ne la remplacent pas.

**Mesures d'atténuation**
- Un test vérifie, avec un exportateur en mémoire, qu'une commande produit une seule trace, de l'API au worker.
- Revoir l'échantillonnage si l'espace disque de Traceway grossit trop vite.

## Alternatives considered

- **Jaeger** ou **Grafana Tempo** : des outils de traces reconnus, mais un service de plus, seulement pour les traces ; écartés au profit d'une plateforme unique (ADR-0014).
- **Sentry** : très bon pour les erreurs et les performances, mais très lourd à auto-héberger. L'offre SaaS envoie les données hors de notre contrôle ; écarté.
- **La télémétrie OpenTelemetry intégrée à Prefect** : aucun code à écrire, mais elle est pensée pour Prefect Cloud et ne porte pas d'information métier ; écartée.
- **Pas de traces, seulement des logs horodatés** : faisable à ce volume, mais reconstituer à la main le parcours d'une commande entre l'API et le worker est long et fragile ; écarté.
- **Ajouter les variables de la commande aux *spans*** : pratique pour déboguer, mais contraire à la minimisation (ADR-0012) ; écarté.

## Links

- Related ADRs : [[ADR-0014 - Monitoring des métriques et de l'état de santé avec Traceway]], [[ADR-0016 - Monitoring des logs avec Traceway]], [[ADR-0017 - Monitoring de la performance du modèle avec Evidently]], [[ADR-0009 - Orchestration du réentraînement]], [[ADR-0012 - Conformité RGPD]], [[ADR-0013 - RabbitMQ et interface temps réel du logisticien]]
- External references :
  - [OpenTelemetry : traces](https://opentelemetry.io/docs/concepts/signals/traces/)
  - [W3C Trace Context](https://www.w3.org/TR/trace-context/)
  - [OpenTelemetry : instrumentation FastAPI](https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/fastapi/fastapi.html)
