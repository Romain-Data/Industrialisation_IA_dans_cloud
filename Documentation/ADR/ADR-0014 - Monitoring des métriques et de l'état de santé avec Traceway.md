# ADR-0014 : Monitoring des métriques et de l'état de santé avec Traceway

- Status: Accepted
- Date: 2026-12-08
- Deciders: Romain
- Tags: `monitoring`, `observabilité`, `métriques`, `infra`

## Context

Le barème demande le « monitoring de la performance et de l'état de santé du **système entier** (Machine Learning + API de service) ». Le cours le décline en quatre ADR : **métriques** (celui-ci), **traces** (ADR-0015), **logs** (ADR-0016) et **performance du modèle** (ADR-0017).

Aujourd'hui, le projet ne sait de lui-même que ce que disent les health checks et les journaux des conteneurs dans Coolify. `/health/ready` (ADR-0004) couvre l'API : modèle chargé, base joignable, schéma à jour, file joignable, worker actif. Personne n'est prévenu si l'API ralentit, si la file `orders` s'engorge (ADR-0013), si l'import ERP horaire ne tourne plus (ADR-0009) ou si le registre MLflow devient illisible. Le « système entier » comprend aussi ces composants :

| Composant | Rôle | Comment savoir s'il va bien |
|---|---|---|
| API + worker | prédictions (ADR-0006, 0013) | `/health/ready`, métriques HTTP |
| PostgreSQL | commandes, prédictions, journal des imports (ADR-0001) | requête de l'API |
| RabbitMQ | file `orders`, échange `predictions` (ADR-0013) | connexion de l'API, profondeur de la file |
| Registre MLflow | base PostgreSQL `mlflow` et volume d'artefacts, **sans serveur** (ADR-0002) | lecture du champion par l'API |
| Serveur Prefect et orchestrateur | import ERP et réentraînement (ADR-0009) | `/api/health` du serveur, date du dernier import réussi |
| ERP (MongoDB) | source des commandes (ADR-0007) | résultat du dernier import |

L'ADR-0008 annonçait « Prometheus et Grafana ». Mais le projet réserve déjà environ 5,9 Go sur les 8 Go du VPS partagé (ADR-0011, RabbitMQ compris). Une pile Grafana complète demande quatre services et 2 à 3 Go : Prometheus pour les métriques, Loki pour les logs, Tempo pour les traces et Grafana pour l'affichage. C'est plus que ce qui reste.

**Traceway** est une plateforme d'observabilité open source (licence MIT). Elle regroupe métriques, traces, logs, erreurs, moniteurs de disponibilité et alertes dans **un seul conteneur**. Elle reçoit directement le protocole **OpenTelemetry (OTLP)**, sans SDK propriétaire ni *collector* intermédiaire. Le projet est jeune : version 2.0 en septembre 2026, environ 1 800 étoiles sur GitHub, une vingtaine de contributeurs. Le tester fait partie des objectifs de formation.

## Decision

Nous instrumentons l'application et l'orchestrateur avec **OpenTelemetry**, et nous envoyons métriques, traces et logs à **Traceway**, auto-hébergé sur le VPS. Cet ADR fixe la plateforme commune aux ADR-0015 à 0017, l'état de santé du système et les métriques.

### Plateforme Traceway

- **Une instance** pour les deux environnements, dans un service Coolify dédié. L'image est la version mono-conteneur, à version fixée (`ghcr.io/tracewayapp/traceway:v2.1.16-duckdb`), avec un volume `/data`. Elle n'existe qu'en `amd64`, l'architecture du VPS (sur un Mac ARM, elle tourne en émulation).
- **Ressources** : 1 Go de mémoire au plus pour le conteneur (`DUCKDB_MEMORY_LIMIT=512MB`), 0,5 CPU.
- **Un projet Traceway par environnement** (`express-delivery-preprod`, `express-delivery-prod`), chacun avec son jeton d'ingestion, stocké comme secret dans Coolify. L'attribut OpenTelemetry `deployment.environment` est aussi renseigné.
- **Accès** : interface en HTTPS derrière le proxy de Coolify, sur un sous-domaine dédié, avec un compte personnel. `JWT_SECRET` est généré et stocké dans Coolify, et ne change pas d'un déploiement à l'autre. L'inscription se ferme d'elle-même après la création du premier compte : hors mode cloud, Traceway n'accepte qu'une organisation (vérifié dans son code source). Le compte est donc créé juste après le premier déploiement.
- **Envoi** : OTLP en **HTTP/protobuf** (`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`). Traceway n'accepte pas le gRPC, qui est le protocole par défaut du SDK Python : sans ce réglage, les données sont perdues **sans erreur**.
- **Rétention** : 30 jours par défaut (`SQLITE_RETENTION_DAYS`, purge toutes les heures), constatée au démarrage de la version 2.1.16. C'est la durée retenue par l'ADR-0016.
- **Configuration standard** par variables d'environnement : `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`. Sans `OTEL_EXPORTER_OTLP_ENDPOINT` (développement, tests, CI), rien n'est exporté : l'application fonctionne sans Traceway.
- **Code** : un module `src/infrastructure/telemetry.py` initialise OpenTelemetry au démarrage de l'API et de l'orchestrateur. Le domaine n'en dépend pas.

### État de santé du système entier

- **`/health/ready`** ne change pas : il décide si une version de l'API peut être mise en service (ADR-0004). Il ne doit pas échouer parce qu'un composant **non indispensable aux prédictions** est en panne. Par exemple, si l'ERP ou Prefect sont arrêtés, l'API continue de prédire.
- **Nouvelle route `GET /health/system`** : un bilan **informatif** de tous les composants. Elle répond toujours 200, avec `status: ok | degraded` et un état par composant :
  - `api`, `order_store`, `queue`, `worker` et `model` : mêmes contrôles que `/health/ready` ;
  - `model_registry` : le dernier rechargement du champion a réussi (`ModelReloader`) ;
  - `erp_import` : le dernier import réussi date de moins de 2 heures (journal `erp_imports`) ;
  - `orchestrator` : le serveur Prefect répond (`/api/health`), seulement si `PREFECT_API_URL` est défini.

  La route ne renvoie que des états, sans message d'erreur détaillé ni adresse interne (ADR-0005).
- **Moniteurs HTTP de Traceway** sur `/health/ready` et `/health/system`, en preprod et en prod.

### Métriques

- **Deux sorties pour les mêmes mesures** : envoi OTLP vers Traceway, et exposition au format Prometheus sur **`GET /metrics`**, que le contrat d'API (`openapi.yml`, séance 7) impose. Un seul jeu d'instruments OpenTelemetry alimente les deux (`PrometheusMetricReader`).
- **Automatiques** : l'instrumentation FastAPI (`opentelemetry-instrumentation-fastapi`) mesure le débit, les erreurs et la latence (P50, P95, P99) par route, selon la méthode RED. Les routes `/health/*` et le flux SSE `/v1/events/predictions` (connexion longue) sont exclus, pour ne pas fausser les latences.
- **Applicatives**, déclarées avec l'API `Meter` d'OpenTelemetry :

  | Métrique | Type | Attributs |
  |---|---|---|
  | `predictions` | compteur | `decision`, `model_version` |
  | `prediction.duration` | histogramme (ms) | `model_version` |
  | `orders.queue.depth` | jauge | — |
  | `worker.errors` | compteur | `reason` (modèle indisponible, commande invalide, diffusion) |
  | `erp_stream.orders` | compteur | — |
  | `sse.events.dropped` | compteur | — |
  | `model.reload.errors` | compteur | — |
  | `model.served` | jauge | `model_version` |

  `model.served` (jauge, attribut `model_version`) indique la version servie. Les métriques de l'entraînement et du modèle sont décrites dans l'ADR-0016 et l'ADR-0017.
- **Ressources des conteneurs** (CPU, mémoire) : elles restent dans Coolify et ne sont pas dupliquées dans Traceway.

### Alertes

Envoyées sur Telegram (un bot dédié), ou par e-mail si le serveur dispose d'un SMTP : une règle n'a qu'un canal, et Telegram ne demande pas de service d'envoi d'e-mails. Les seuils sont des premières valeurs, à ajuster après quelques semaines d'observation.

| Alerte | Condition |
|---|---|
| API indisponible | moniteur `/health/ready` en échec 3 fois de suite |
| Système dégradé | moniteur `/health/system` : `status` à `degraded` pendant 15 min |
| Erreurs de l'API | taux de réponses 5xx > 5 % sur 5 min |
| Lenteur | P95 de `POST /v1/orders` > 500 ms sur 10 min |
| File engorgée | `orders.queue.depth` > 100 pendant 5 min (minimum de la période : un pic isolé ne suffit pas) |
| Worker en échec | `worker.errors` augmente de plus de 10 en 5 min |
| Prédiction asynchrone lente | durée de la tâche `worker.handle_order` > 500 ms sur 10 min |
| Pipeline ERP en échec | au moins une exécution de `erp-pipeline` en échec sur 2 h (seuil de 1 % : Traceway alerte quand le taux *atteint* le seuil, et 0 % alertait sans aucun échec) |
| Monitoring du modèle en échec | au moins une exécution de `model-monitoring` en échec sur 26 h (une exécution par jour, ADR-0017) |
| Plus aucune donnée | aucune métrique reçue pendant 30 min |

`POST /v1/orders` ne fait que déposer la commande dans la file : la lenteur d'une prédiction se voit sur la tâche `worker.handle_order`. L'échec du pipeline ERP alerte dès le premier import raté, sans attendre que `/health/system` juge l'import trop ancien. Et si l'export vers Traceway s'arrête, aucune autre règle ne se déclenche : l'alerte « plus aucune donnée » couvre ce cas.

Canal, règles et moniteurs sont décrits en JSON dans `monitoring/traceway/` et appliqués par un script idempotent, avec le CLI `traceway-write`. La configuration est versionnée avec le code et se recrée à l'identique sur une nouvelle instance. L'adresse du destinataire n'est pas dans le dépôt, qui est public : elle est passée au script par l'environnement.

### Justification

- **Un seul conteneur** plutôt que quatre : c'est la seule solution complète qui tient dans la mémoire restante du VPS.
- **OpenTelemetry** : c'est le standard ouvert de l'instrumentation. Le code ne dépend pas de Traceway : pour changer d'outil (Grafana, SigNoz, un service managé), il suffit de changer l'adresse d'envoi.
- **Séparer `/health/ready` et `/health/system`** : la première décide d'un déploiement et doit rester stricte sur ce qui empêche de prédire. La seconde informe sur tout le reste, sans bloquer la mise en service ni redémarrer l'API pour une panne de l'ERP.
- **La fraîcheur de l'import comme signe de vie de l'orchestrateur** : le serveur Prefect peut répondre alors que les runs ne s'exécutent plus. Un import réussi dans les 2 dernières heures prouve que toute la chaîne fonctionne (planificateur, orchestrateur, ERP, base).
- **Auto-hébergé** : la télémétrie reste sur le VPS, dans l'UE (ADR-0012).
- **Une instance partagée** : deux instances doubleraient la mémoire pour une preprod peu utilisée. Les projets séparent les données des deux environnements.

## Consequences

**Positives**
- Métriques, traces, logs et alertes au même endroit, et reliés : d'un pic de latence, on passe à la trace d'une requête, puis à ses logs.
- L'état de tous les composants se lit d'un coup d'œil, et une panne déclenche une alerte au lieu d'attendre qu'un utilisateur la signale.
- Aucun coût de licence ; un service de plus, au lieu de quatre.

**Négatives**
- **Projet jeune** : la version 2.0 a introduit des changements cassants. La documentation (droits des utilisateurs, configuration) est incomplète et la communauté est petite.
- Un service de plus à exploiter, sauvegarder et mettre à jour, et 1 Go de mémoire réservée en plus : le projet passe à environ 86 % du VPS (ADR-0011).
- La supervision tourne **sur la machine qu'elle surveille** : si le VPS tombe, Traceway tombe avec lui, et aucune alerte ne part.
- `/health/system` est publique : elle révèle quels composants sont en panne.
- L'instrumentation ajoute des dépendances aux images, et un léger coût par requête.

**Neutres**
- Traceway peut passer à ClickHouse et PostgreSQL si le volume l'exige. Ce n'est pas nécessaire à notre échelle.
- L'ADR-0008, qui annonçait Prometheus et Grafana, est mis à jour pour renvoyer ici.

**Mesures d'atténuation**
- Fixer la version de l'image de Traceway (pas de `latest`) et lire les notes de version avant chaque mise à jour.
- Ajouter un moniteur externe gratuit (par exemple UptimeRobot) sur `/health/ready` en prod, pour être prévenu même si le VPS entier tombe.
- Si Traceway ne convient pas, revenir à la pile Grafana ou à Grafana Cloud sans toucher au code : seul l'export OTLP change.

## Alternatives considered

- **Prometheus + Grafana** (avec Loki et Tempo pour les autres signaux) : le standard du marché, très documenté, mais quatre services et 2 à 3 Go de mémoire ; écarté pour la mémoire, gardé comme solution de repli.
- **Grafana Cloud (offre gratuite)** : aucune charge sur le VPS, mais la télémétrie part chez un tiers, hors de notre contrôle (ADR-0012), avec des quotas gratuits limités ; écarté.
- **SigNoz** : complet et natif OpenTelemetry, mais il repose sur ClickHouse, trop gourmand pour le VPS ; écarté.
- **Les seuls outils de Coolify** (journaux et métriques des conteneurs) : déjà en place, mais sans métrique applicative, sans trace et sans alerte sur le comportement de l'application ; gardé en complément.
- **Ajouter tous les composants à `/health/ready`** : un seul contrôle, mais une panne de l'ERP ou de Prefect empêcherait de déployer l'API et la ferait redémarrer pour rien ; écarté.
- **Une instance Traceway par environnement** : isolation complète, mais double la mémoire ; écarté.

## Links

- Related ADRs : [[ADR-0015 - Monitoring des traces avec Traceway]], [[ADR-0016 - Monitoring des logs avec Traceway]], [[ADR-0017 - Monitoring de la performance du modèle avec Evidently]], [[ADR-0004 - Stratégie de déploiement]], [[ADR-0008 - Cloud, on-premise ou local]], [[ADR-0009 - Orchestration du réentraînement]], [[ADR-0011 - Estimation budgétaire]], [[ADR-0012 - Conformité RGPD]], [[ADR-0013 - RabbitMQ et interface temps réel du logisticien]]
- External references :
  - [Traceway : dépôt GitHub](https://github.com/tracewayapp/traceway)
  - [Traceway : site officiel](https://tracewayapp.com/)
  - [Guide d'auto-hébergement de Traceway (bitdoze)](https://www.bitdoze.com/traceway-self-host-guide/)
  - [OpenTelemetry : Python](https://opentelemetry.io/docs/languages/python/)
  - [Méthode RED (Tom Wilkie)](https://grafana.com/blog/2018/08/02/the-red-method-how-to-instrument-your-services/)
