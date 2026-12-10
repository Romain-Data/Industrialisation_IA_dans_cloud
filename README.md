# Éligibilité à la livraison express

[![CI](https://github.com/Romain-Data/Industrialisation_IA_dans_cloud/actions/workflows/ci.yml/badge.svg?branch=develop)](https://github.com/Romain-Data/Industrialisation_IA_dans_cloud/actions/workflows/ci.yml)
[![Licence : MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

API qui prédit si une commande peut partir en **livraison express**, à partir de ses caractéristiques (distance, poids, stock, météo, zone, etc.).

Ce dépôt est l'industrialisation d'un POC (notebook de régression logistique) : API, file de traitement, registre de modèles, entraînement reproductible, image Docker, CI/CD et déploiement sur un VPS avec Coolify. Il est réalisé dans le cadre du module « Industrialisation de l'IA dans le cloud ».

| Environnement | URL | Déployé depuis |
|---|---|---|
| Preprod | https://express-delivery-preprod.romaincollery.com | branche `develop` |
| Prod | https://express-delivery.romaincollery.com | GitHub Release `vX.Y.Z` |

Documentation interactive de l'API : `/docs` sur chaque environnement.

## Sommaire

- [Fonctionnement](#fonctionnement)
- [Page du logisticien (temps réel)](#page-du-logisticien-temps-réel)
- [API](#api)
- [Démarrage rapide](#démarrage-rapide)
- [Versions utilisées](#versions-utilisées)
- [Entraînement du modèle](#entraînement-du-modèle)
- [Supervision (Traceway)](#supervision-traceway)
- [Configuration](#configuration)
- [Tests et qualité](#tests-et-qualité)
- [Déploiement](#déploiement)
- [Structure du dépôt](#structure-du-dépôt)
- [Décisions d'architecture](#décisions-darchitecture)
- [Contribuer](#contribuer)

## Fonctionnement

![Architecture des composants (preprod et prod sur le VPS)](IndusIAdansCloud/schemas/architecture.svg)

La version animée, scénario par scénario, est dans [`IndusIAdansCloud/schemas/architecture.html`](IndusIAdansCloud/schemas/architecture.html) : l'ouvrir dans un navigateur après avoir cloné ou téléchargé le dépôt (GitHub n'affiche pas les pages HTML).

Flux d'une commande :

```text
                    POST /v1/orders                    file RabbitMQ (orders)
 client ──────────────────────────────────▶ API FastAPI ───────────────────▶ worker
   │                                           │                                │ prédiction
   │  GET /v1/predictions/{id}                 ▼                                ▼
   └─────────────────────────────────▶  PostgreSQL : commandes, prédictions ◀───┘
                                               │
   PUT /v1/orders/{id}/outcome (résultat réel) │ export des commandes étiquetées
                                               ▼
                       DuckLake (snapshots Parquet versionnés) ──▶ entraînement ──▶ MLflow
                                                                                     │
                                L'API charge le modèle portant l'alias `champion` ◀──┘
```

- **Commandes** : stockées dans une base transactionnelle (SQLite en dev, PostgreSQL en prod) via SQLAlchemy, schéma versionné avec Alembic.
- **File** : RabbitMQ en préprod et en prod (ADR-0013). Sans `RABBITMQ_URL` (développement, tests), la file reste en mémoire, dans le processus de l'API.
- **Prédictions** : calculées de façon asynchrone par un worker, ou de façon synchrone avec `POST /v1/predictions` (`POST /v1/predictions/batch` pour un lot).
- **Résultat réel** : une fois la livraison faite, `PUT /v1/orders/{id}/outcome` enregistre si elle a pu partir en express. C'est la cible d'entraînement.
- **Entraînement** : les commandes étiquetées sont figées dans un snapshot DuckLake, ce qui rend chaque entraînement reproductible. Le modèle est enregistré dans MLflow. Il est comparé au champion actuel sur le même jeu d'évaluation : s'il ne fait pas mieux en ROC AUC, il est écarté. S'il fait mieux et respecte les garde-fous métier (ADR-0010), il devient `champion` ; sinon il reçoit l'alias `challenger` et attend une décision humaine (voir [Orchestration](#orchestration-prefect)).

## Page du logisticien (temps réel)

[`/logisticien`](https://express-delivery.romaincollery.com/logisticien) affiche chaque prédiction dès qu'elle est calculée. Les commandes **éligibles à l'express** sont mises en évidence et notifiées (bannière, et notification du navigateur si on l'autorise). Le parcours ([ADR-0013](IndusIAdansCloud/ADR/ADR-0013%20-%20RabbitMQ%20et%20interface%20temps%20r%C3%A9el%20du%20logisticien.md)) :

```text
ERP (MongoDB) ─flux─▶ PostgreSQL ─▶ RabbitMQ (file orders) ─▶ worker : prédiction
   worker ─▶ RabbitMQ (échange predictions) ─▶ API ─SSE─▶ navigateur du logisticien
```

Le logisticien **prend son poste en activant le flux** (`PUT /v1/erp-stream`) : les commandes arrivées dans l'ERP depuis l'activation sont importées toutes les 2 s et suivent ce parcours. La page n'affiche que les **nouvelles commandes express** (bouton « Traitée », case « Afficher aussi les commandes standard », bouton « Vider la liste ») et compte les commandes reçues depuis l'activation. Sans ERP joignable (préprod), l'activation est refusée. Sans `RABBITMQ_URL` (développement, tests), la file et la diffusion restent en mémoire.

## API

Le contrat de l'API est [`openapi.yml`](openapi.yml) ; les tests vérifient que l'implémentation le respecte.

| Méthode | Route | Rôle |
|---|---|---|
| `GET` | `/health` | Le service répond |
| `GET` | `/health/ready` | Modèle chargé, base joignable, schéma à jour, file joignable, worker actif (503 sinon) |
| `GET` | `/health/system` | Bilan de tous les composants, dont registre MLflow, orchestrateur et import ERP (toujours 200, `degraded` si l'un va mal) |
| `GET` | `/metrics` | Métriques au format Prometheus |
| `POST` | `/v1/orders` | Enregistrer une commande ; sa prédiction est calculée en arrière-plan (202) |
| `GET` | `/v1/orders/{order_id}` | Relire une commande |
| `PUT` | `/v1/orders/{order_id}/outcome` | Enregistrer le résultat réel d'une commande |
| `POST` | `/v1/predictions` | Prédire immédiatement l'éligibilité d'une commande |
| `POST` | `/v1/predictions/batch` | Prédire un lot de 1 à 1000 commandes (`{"orders": [...]}`), sans les enregistrer |
| `GET` | `/v1/predictions/{order_id}` | Relire la prédiction d'une commande |
| `GET` | `/v1/predictions?limit=20` | Dernières prédictions, de la plus récente à la plus ancienne |
| `GET` | `/v1/events/predictions` | Flux temps réel des prédictions (Server-Sent Events) |
| `GET` / `PUT` | `/v1/erp-stream` | État du flux ERP du logisticien ; l'activer ou le couper (`{"active": true}`) |
| `GET` | `/v1/model` | Model card du modèle en service (métriques, variables, limites) |

Exemple :

```bash
curl -X POST https://express-delivery-preprod.romaincollery.com/v1/predictions \
  -H "Content-Type: application/json" \
  -d '{"hour": 14, "day_of_week": 2, "weekend": 0, "distance_km": 3.5,
       "order_value_eur": 89.9, "weight_kg": 2.4, "stock_available": 1,
       "preparation_time_min": 18, "carrier_capacity": 34.5,
       "weather": "clear", "delivery_zone": "centre", "customer_type": "business"}'
```

```json
{"order_id": "CMD-1a2b3c4d", "express_eligible": true, "decision": "oui",
 "probability": 0.9377, "model_version": "2.0.0", "predicted_at": "...", "latency_ms": 24.2}
```

## Démarrage rapide

### Avec Docker Compose (recommandé)

Prérequis : Docker. Deux environnements, chacun dans son fichier :

| Fichier | Contenu | Usage |
|---|---|---|
| [`docker-compose.test.yml`](docker-compose.test.yml) | Toute la chaîne construite depuis les sources : **ERP simulé** (PostgreSQL + MongoDB), notre PostgreSQL, RabbitMQ, API, serveur Prefect et orchestrateur | Tester l'ensemble sur une machine |
| [`docker-compose.prod.yml`](docker-compose.prod.yml) | Images **publiées** par la CI (`APP_VERSION`), branchées sur l'ERP de l'entreprise (`ERP_MONGO_URI`), sans simulateur ; limites de ressources, redémarrage automatique | Exploiter une version publiée |

Aucun mot de passe n'est écrit dans le dépôt : ils sont obligatoires.

```bash
export POSTGRES_PASSWORD=$(openssl rand -hex 16) ERP_POSTGRES_PASSWORD=$(openssl rand -hex 16) \
       RABBITMQ_PASSWORD=$(openssl rand -hex 16)
docker compose -f docker-compose.test.yml up -d --build
```

La stack s'amorce seule : le flow Prefect (toutes les 2 minutes en test) importe les commandes de l'ERP et entraîne le modèle, puis l'API le charge sans redémarrer (2 à 3 minutes au premier démarrage). API : http://127.0.0.1:8000/docs ; page du logisticien : http://127.0.0.1:8000/logisticien ; Prefect : http://127.0.0.1:4200. `docker compose -f docker-compose.test.yml down -v` arrête tout et efface les données.

```bash
# Prod : version publiée, ERP externe. APP_VERSION, POSTGRES_PASSWORD, RABBITMQ_PASSWORD
# et ERP_MONGO_URI viennent de l'environnement (fichier .env non commité, ou Coolify).
docker compose -f docker-compose.prod.yml up -d
```

### En local avec uv

Prérequis : Python 3.12 et [uv](https://docs.astral.sh/uv/).

```bash
uv sync                                     # dépendances, dont les outils de dev et Prefect
uv run alembic upgrade head                 # schéma de la base SQLite (orders.db)
uv run python -m src.training.pipeline      # entraînement -> mlflow.db + mlartifacts/
uv run uvicorn src.serving.api:app --reload # API sur http://localhost:8000
```

Interface MLflow (runs, métriques, versions du modèle) :

```bash
uv run mlflow ui --backend-store-uri sqlite:///mlflow.db
# avec Docker Compose (PostgreSQL publié sur le port APP_POSTGRES_PORT, 5433 par défaut) :
PGPASSWORD="$POSTGRES_PASSWORD" uv run mlflow ui --backend-store-uri postgresql+psycopg://express@localhost:5433/mlflow
```

## Versions utilisées

Versions de référence du projet. Les bibliothèques Python sont figées par [`uv.lock`](uv.lock) ; les services, par les images des fichiers Compose et de la CI.

| Composant | Version | Source |
|---|---|---|
| Python | 3.12 | [`.python-version`](.python-version), image `python:3.12-slim` |
| uv | 0.10 | image `ghcr.io/astral-sh/uv:0.10` du [`Dockerfile`](Dockerfile) |
| FastAPI | 0.142.2 | `uv.lock` |
| scikit-learn | 1.9.1 | `uv.lock` |
| MLflow | 3.16.1 | `mlflow-skinny` dans l'image, `mlflow` complet (interface) en dev |
| Prefect | 3.9.3 | groupe `orchestration` ; serveur `prefecthq/prefect:3.9.3-python3.12` |
| Evidently | 0.7.23 | groupe `orchestration` |
| DuckDB | 2.0.0 | `uv.lock` (snapshots DuckLake) |
| PostgreSQL | 17 | image `postgres:17-alpine` (notre base et l'ERP simulé) |
| RabbitMQ | 4 | image `rabbitmq:4-alpine` (Compose et CI) ; client `pika` 1.5.0 |
| MongoDB | 8 | image `mongo:8` (ERP simulé et CI) ; client `pymongo` 4.20.0 |
| Traceway | 2.1.16 | image `ghcr.io/tracewayapp/traceway:v2.1.16-duckdb` (essai local), CLI `traceway-write` 2.1.16 ou plus |

## Entraînement du modèle

La source des données est choisie par `TRAINING_SOURCE` :

| Valeur | Données |
|---|---|
| `synthetic` (défaut) | Générateur de commandes synthétiques (`src/infrastructure/dev/collect.py`) |
| `ducklake` | Commandes réelles avec résultat connu, figées dans un nouveau snapshot DuckLake (au moins 50) |

```bash
TRAINING_SOURCE=ducklake uv run python -m src.training.pipeline
```

Chaque run MLflow enregistre ses métriques, la liste des variables et la provenance des données (numéro de snapshot DuckLake). L'API charge le champion au démarrage, puis vérifie chaque minute (`MODEL_RELOAD_INTERVAL_SECONDS`) s'il a changé : elle le recharge sans redémarrer. Pour revenir à un modèle précédent, il suffit de replacer l'alias `champion` sur une version antérieure (`python -m src.training.promote --version 3`, par exemple).

## Import des commandes de l'ERP

L'ERP de l'entreprise est simulé par [`erp_simulator/`](erp_simulator/) (PostgreSQL de production et MongoDB analytique). Nous lisons **MongoDB en lecture seule** ([ADR-0007](IndusIAdansCloud/ADR/ADR-0007%20-%20PostgreSQL%2C%20MongoDB%20ou%20autre.md)) par un ETL incrémental et idempotent :

```bash
docker compose -f erp_simulator/docker-compose.erp.yml up -d --build   # ERP simulé
ERP_MONGO_URI=mongodb://localhost:27017 uv run python -m src.etl.erp_import
TRAINING_SOURCE=ducklake uv run python -m src.training.pipeline         # entraînement sur ces données
```

Chaque commande est nettoyée puis validée ; les commandes invalides sont rejetées et comptées. Chaque import est consigné dans la table `erp_imports` (position de reprise et compteurs).

## Orchestration (Prefect)

Le flow `erp-pipeline` ([ADR-0009](IndusIAdansCloud/ADR/ADR-0009%20-%20Orchestration%20du%20r%C3%A9entra%C3%AEnement.md)) tourne toutes les heures : import ERP, puis réentraînement si au moins `RETRAIN_MIN_NEW_ORDERS` nouvelles commandes étiquetées sont arrivées. L'API recharge d'elle-même un nouveau champion (vérification chaque minute), sans redémarrage.

Promotion d'un nouveau modèle ([ADR-0010](IndusIAdansCloud/ADR/ADR-0010%20-%20Garde-fous%20m%C3%A9tier%20et%20contr%C3%B4le%20humain%20de%20la%20promotion.md)) : le candidat et le champion sont notés sur le même jeu d'évaluation. Un candidat meilleur devient champion s'il respecte les garde-fous métier (précision ≥ 0,85, aucun segment dégradé, part d'éligibles stable) ; sinon il reçoit l'alias `challenger` et attend une décision humaine. Chaque version a son propre seuil de décision : le plus bas qui garde une précision d'au moins 0,85, choisi par validation croisée sur ses données d'entraînement (paramètre MLflow `decision_threshold`). Les versions plus anciennes gardent 0,5.

Le garde-fou violé par un challenger se lit dans le log « entraînement terminé » (Traceway, niveau WARNING, attribut `guardrail_failures`) et dans le log du run Prefect ; MLflow le garde dans le tag du même nom. L'alerte Traceway « Challenger en attente de décision » prévient qu'une décision est attendue.

Pour valider le challenger ou revenir à une version précédente (en prod, dans le conteneur de l'orchestrateur) :

```bash
python -m src.training.promote               # valider le challenger
python -m src.training.promote --version 3   # rollback vers la version 3
```

```bash
uv run prefect server start                                   # interface sur http://127.0.0.1:4200
PREFECT_API_URL=http://127.0.0.1:4200/api uv run python -m src.orchestration.serve
```

Le flow `model-monitoring` ([ADR-0017](IndusIAdansCloud/ADR/ADR-0017%20-%20Monitoring%20de%20la%20performance%20du%20mod%C3%A8le%20avec%20Evidently.md)) tourne chaque jour à 6 h (UTC) et surveille le modèle en service avec [Evidently](https://github.com/evidentlyai/evidently) :

- **dérive des données** : les commandes prédites ces 7 derniers jours comparées aux données d'entraînement du champion (son snapshot DuckLake, ou les données synthétiques sur lesquelles il a été entraîné) ;
- **dérive des prédictions** : probabilité prédite et part de commandes déclarées éligibles, sur les seules prédictions du champion (à partir de 200) ;
- **performance réelle** : précision, rappel et ROC AUC sur les commandes dont le résultat est connu, par version du modèle, à partir de 200 résultats.

Chaque exécution est archivée dans MLflow (expérience `livraison-express-monitoring`) avec ses rapports HTML, et ses indicateurs partent vers Traceway pour les alertes. Une alerte prévient un humain : elle ne déclenche aucun réentraînement.

En Docker, l'orchestrateur est une image à part (`--target orchestrator`) : l'image de l'API ne contient ni Prefect ni Evidently.

Sur le VPS, Prefect tourne **en prod seulement**, avec l'ERP simulé du cours (MongoDB) comme source de l'import. La préprod s'entraîne par la tâche planifiée Coolify `train`. L'interface n'est pas exposée sur Internet ; on y accède par tunnel SSH :

```bash
ssh -N -L 4200:127.0.0.1:4200 <utilisateur>@<vps>   # puis http://localhost:4200
```

## Supervision (Traceway)

L'API et l'orchestrateur sont instrumentés avec **OpenTelemetry** ([`src/infrastructure/telemetry.py`](src/infrastructure/telemetry.py)) et envoient métriques, traces et logs à **Traceway**, auto-hébergé ([ADR-0014](IndusIAdansCloud/ADR/ADR-0014%20-%20Monitoring%20des%20m%C3%A9triques%20et%20de%20l%27%C3%A9tat%20de%20sant%C3%A9%20avec%20Traceway.md) à [ADR-0016](IndusIAdansCloud/ADR/ADR-0016%20-%20Monitoring%20des%20logs%20avec%20Traceway.md)) :

- **métriques** : débit, erreurs et latence par route, prédictions par décision et par version, profondeur de la file `orders`, erreurs du worker, scores du dernier entraînement ; aussi lisibles sur `GET /metrics` ;
- **traces** : une trace par commande, de `POST /v1/orders` (ou du flux ERP) jusqu'au worker, à travers RabbitMQ ; un span par tâche Prefect ;
- **logs** : ceux de l'API, du worker et des tâches Prefect, reliés à leur trace. Les journaux d'accès (adresses IP) ne sont pas envoyés.

Sans `OTEL_EXPORTER_OTLP_ENDPOINT`, rien n'est envoyé : l'application fonctionne sans Traceway.

Essayer en local (l'image n'existe qu'en `amd64`, émulée sur un Mac ARM) :

```bash
docker run -d --name traceway --platform linux/amd64 -p 127.0.0.1:8085:80 \
  -v traceway-data:/data -e JWT_SECRET="$(openssl rand -hex 32)" \
  -e DUCKDB_MEMORY_LIMIT=512MB ghcr.io/tracewayapp/traceway:v2.1.16-duckdb
# Créer un compte et un projet sur http://127.0.0.1:8085, puis :
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:8085/api/otel
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <jeton du projet>"
uv run uvicorn src.serving.api:app
```

Les **alertes et moniteurs** sont décrits en JSON dans [`monitoring/traceway/`](monitoring/traceway/) et appliqués par un script, idempotent : relancé, il met à jour au lieu de dupliquer. Il demande le CLI [`traceway-write`](https://github.com/tracewayapp/traceway), version 2.1.16 ou plus, déjà connecté (`traceway-write login`), ainsi que `jq` :

```bash
TRACEWAY_PROJECT_ID=<id du projet> TRACEWAY_ALERT_EMAIL=<destinataire> \
API_BASE_URL=https://<adresse de l'API> monitoring/traceway/apply.sh
```

Sans `API_BASE_URL` (en local), seules les règles d'alerte sont créées : les moniteurs interrogeraient une API qui ne tourne pas en permanence. Pour recevoir les alertes sur Telegram, ajouter `TRACEWAY_TELEGRAM_BOT_TOKEN` et `TRACEWAY_TELEGRAM_CHAT_ID` (l'e-mail devient alors facultatif). Le destinataire et le jeton du bot ne sont jamais écrits dans le dépôt.

## Configuration

Toute la configuration passe par des variables d'environnement ([`src/config.py`](src/config.py)).

| Variable | Défaut (dev) | Rôle |
|---|---|---|
| `DATABASE_URL` | `sqlite:///orders.db` | Base des commandes et prédictions |
| `MLFLOW_TRACKING_URI` | `sqlite:///mlflow.db` | Registre de modèles MLflow |
| `MLFLOW_ARTIFACT_ROOT` | `./mlartifacts` | Fichiers des modèles |
| `DUCKLAKE_CATALOG_URL` | `sqlite:///ducklake.sqlite` | Catalogue des snapshots d'entraînement |
| `DUCKLAKE_DATA_PATH` | `ducklake_data/` | Fichiers Parquet des snapshots |
| `TRAINING_SOURCE` | `synthetic` | Source de l'entraînement (`synthetic` ou `ducklake`) |
| `ERP_MONGO_URI` | `mongodb://localhost:27017` | Base analytique MongoDB de l'ERP, lue en lecture seule (ADR-0007) |
| `ERP_MONGO_DATABASE` / `ERP_MONGO_COLLECTION` | `livraison_express` / `orders` | Base et collection des commandes ERP |
| `ERP_IMPORT_BATCH_SIZE` | `1000` | Taille des lots lus par l'ETL ERP |
| `ERP_PIPELINE_CRON` | `0 * * * *` | Planification du flow Prefect `erp-pipeline` |
| `RETRAIN_MIN_NEW_ORDERS` | `40000` | Nouvelles commandes étiquetées nécessaires pour réentraîner (environ une journée d'ERP en prod) |
| `MODEL_MONITORING_CRON` | `0 6 * * *` | Planification du flow Prefect `model-monitoring` |
| `MODEL_MONITORING_WINDOW_DAYS` | `7` | Période surveillée par le monitoring du modèle |
| `MODEL_RELOAD_INTERVAL_SECONDS` | `60` | Vérification du champion par l'API (0 : désactivée) |
| `PREFECT_API_URL` | — | Serveur Prefect utilisé par l'orchestrateur ; côté API, active la surveillance de l'orchestrateur et de l'import ERP dans `/health/system` |
| `RABBITMQ_URL` | — (file en mémoire) | Broker RabbitMQ `amqp://utilisateur:mot-de-passe@hôte:5672/%2F`, fourni par l'environnement (ADR-0013) |
| `RABBITMQ_ORDERS_QUEUE` / `RABBITMQ_PREDICTIONS_EXCHANGE` | `orders` / `predictions` | File des commandes et échange de diffusion des prédictions |
| `ERP_STREAM_POLL_SECONDS` | `2` | Fréquence de lecture de l'ERP quand le flux du logisticien est actif |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | — (pas d'export) | Adresse OTLP de Traceway, par exemple `https://<traceway>/api/otel` (ADR-0014) |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | — | Toujours `http/protobuf` : Traceway n'accepte pas le gRPC |
| `OTEL_EXPORTER_OTLP_HEADERS` | — | Jeton du projet Traceway, `Authorization=Bearer <jeton>` (secret, fourni par l'environnement) |
| `OTEL_RESOURCE_ATTRIBUTES` | — | Par exemple `deployment.environment=prod` |
| `LOG_LEVEL` | `INFO` | Niveau des logs applicatifs exportés |
| `ERP_IMPORT_MAX_AGE_MINUTES` | `120` | Au-delà, `/health/system` signale un import ERP en retard (si `PREFECT_API_URL` est défini) |
| `PORT` | `8000` | Port de l'API dans le conteneur |

En PostgreSQL, les URL utilisent le driver psycopg 3 : `postgresql+psycopg://utilisateur@hôte:5432/base`. Le mot de passe peut être fourni par la variable standard `PGPASSWORD` plutôt que dans l'URL (c'est ce que font les fichiers docker-compose). Au démarrage, le conteneur crée les bases `mlflow` et `ducklake` si elles n'existent pas, puis applique les migrations.

## Tests et qualité

```bash
uv run pytest           # tests unitaires, d'API, de migrations et d'entraînement
uv run ruff check .     # lint
uv run pylint src       # qualité (score minimal dans pyproject.toml)
```

## Déploiement

![Pipeline CI/CD : du commit à la production](IndusIAdansCloud/schemas/cicd_pipeline.svg)

Le dépôt suit **GitFlow** (détails dans [CONTRIBUTING.md](CONTRIBUTING.md)). La CI GitHub Actions ([`ci.yml`](.github/workflows/ci.yml)) :

1. à chaque push et pull request : `ruff`, `pylint`, `pytest` (avec un MongoDB de test) ;
2. sur `develop` : construit **une fois** les images `linux/amd64` de l'API et de l'orchestrateur, vérifie qu'elles démarrent, les scanne avec Trivy et les publie sur GHCR (tag `sha-xxxxxxx`) ;
3. déploie en **préprod** avec Coolify, attend le résultat, lance des tests de fumée sur l'URL de préprod ([`scripts/smoke_test.py`](scripts/smoke_test.py)) et pose le statut **« Préprod vérifiée »** sur le commit ;
4. la PR `develop` → `main` exige ce statut ; sa fusion **promeut** les mêmes images (tag `X.Y.Z`, sans reconstruction), crée la GitHub Release, déploie en **prod** et vérifie sa santé.

Pour libérer la mémoire du VPS partagé entre deux sessions, le projet s'éteint et se rallume dans l'ordre des dépendances (bases, puis services, puis applications). Les données restent dans les volumes :

```bash
python scripts/coolify_power.py status            # état de chaque ressource
python scripts/coolify_power.py off all           # tout éteindre (--dry-run pour simuler)
python scripts/coolify_power.py on prod           # rallumer la prod
```

Coolify ne met une nouvelle version en service que si `/health/ready` répond ; sinon l'ancienne reste en place et la CI échoue.

L'image Docker ([`Dockerfile`](Dockerfile)) est construite en plusieurs étapes avec uv, tourne avec un utilisateur non root et sert à la fois l'API (`api`, par défaut), l'entraînement (`train`), l'import de l'ERP (`etl`) et les migrations (`migrate`) ; la cible `orchestrator` ajoute Prefect et Evidently pour exécuter les flows. Elle est allégée (base `python:3.12-slim`, aucune dépendance de dev, `mlflow-skinny`, `.dockerignore`) : environ 265 Mo compressés pour l'API et 426 Mo pour l'orchestrateur en 0.6.1 (détails dans l'[ADR-0003](IndusIAdansCloud/ADR/ADR-0003%20-%20Choix%20de%20la%20plateforme%20de%20d%C3%A9ploiement.md#mise-à-jour-2026-12-10--taille-et-optimisation-des-images-docker)).

## Structure du dépôt

```text
src/
  domain/            règles métier : variables, nettoyage, validation, évaluation, garde-fous
  abstraction/       interfaces (stockage des commandes, file, snapshots, collecte)
  infrastructure/    implémentations : SQLAlchemy, DuckLake, MongoDB, RabbitMQ, OpenTelemetry, bootstrap
  serving/           API FastAPI, worker, prédiction, flux temps réel, page du logisticien
  training/          pipeline d'entraînement, registre MLflow, promotion, monitoring du modèle
  etl/               import incrémental des commandes de l'ERP (MongoDB)
  orchestration/     flows Prefect (import ERP, réentraînement, monitoring) et leur planification
migrations/          migrations Alembic
tests/               tests pytest
erp_simulator/       ERP simulé du cours (PostgreSQL + MongoDB), système externe à l'application
monitoring/traceway/ alertes, moniteurs et tableaux de bord Traceway, et leur script d'application
scripts/             tests de fumée, déploiement et extinction / rallumage sur Coolify
notebooks/           notebook du POC d'origine, non utilisé par l'application
IndusIAdansCloud/    notes Obsidian : ADR et schémas
.github/workflows/   CI/CD GitHub Actions (ci.yml)
Dockerfile           images de l'API et de l'orchestrateur
docker-compose.test.yml  toute la chaîne depuis les sources, ERP simulé compris
docker-compose.prod.yml  images publiées, ERP externe
openapi.yml          contrat de l'API
```

## Décisions d'architecture

Les choix structurants sont documentés sous forme d'ADR dans [`IndusIAdansCloud/ADR/`](IndusIAdansCloud/ADR/). Nos numéros suivent l'ordre de rédaction ; la table indique quel ADR traite chaque sujet du barème du cours.

| Sujet du barème | ADR du projet | Contenu |
|---|---|---|
| ADR-0001 : Stockage des commandes | [ADR-0001](IndusIAdansCloud/ADR/ADR-0001%20-%20Stockage%20des%20commandes.md) | SQLAlchemy, SQLite / PostgreSQL, Alembic, snapshots DuckLake |
| ADR-0002 : Stockage des artefacts de modèle | [ADR-0002](IndusIAdansCloud/ADR/ADR-0002%20-%20Stockage%20des%20artefacts%20de%20modele.md) | MLflow, registre, alias `champion`, schéma de données |
| ADR-0003 : Quelle plateforme de déploiement ? | [ADR-0003](IndusIAdansCloud/ADR/ADR-0003%20-%20Choix%20de%20la%20plateforme%20de%20d%C3%A9ploiement.md) | Coolify sur VPS, image Docker unique |
| ADR-0004 : Cloud, on-premise ou local ? | [ADR-0008](IndusIAdansCloud/ADR/ADR-0008%20-%20Cloud%2C%20on-premise%20ou%20local.md) | cloud IaaS (VPS NetCup dans l'UE) auto-administré, local pour le développement, cloud managé et on-premise écartés |
| ADR-0005 : Quelle stratégie de déploiement ? | [ADR-0004](IndusIAdansCloud/ADR/ADR-0004%20-%20Strat%C3%A9gie%20de%20d%C3%A9ploiement.md) | Big Bang protégé par health check après validation en preprod, champion / challenger pour le modèle, CI GitHub Actions, GitFlow |
| ADR-0006 : PostgreSQL, MongoDB, autre ? | [ADR-0007](IndusIAdansCloud/ADR/ADR-0007%20-%20PostgreSQL%2C%20MongoDB%20ou%20autre.md) | MongoDB analytique en lecture seule, ETL |
| ADR-0007 : Sécuriser les entrées, sorties et l'accès à la donnée | [ADR-0005](IndusIAdansCloud/ADR/ADR-0005%20-%20S%C3%A9curisation%20des%20entr%C3%A9es%2C%20sorties%20et%20acc%C3%A8s%20%C3%A0%20la%20donn%C3%A9e.md) | secrets, image, CI, dépôt, limites connues |
| *(hors barème)* | [ADR-0009](IndusIAdansCloud/ADR/ADR-0009%20-%20Orchestration%20du%20r%C3%A9entra%C3%AEnement.md) | orchestration Prefect : import ERP horaire, réentraînement, rechargement du modèle |
| *(hors barème)* | [ADR-0006](IndusIAdansCloud/ADR/ADR-0006%20-%20File%20d'attente.md) | file d'attente des commandes en mémoire (remplacée par l'ADR-0013) |
| Temps réel (bonus) | [ADR-0013](IndusIAdansCloud/ADR/ADR-0013%20-%20RabbitMQ%20et%20interface%20temps%20r%C3%A9el%20du%20logisticien.md) | RabbitMQ, flux SSE, poste du logisticien, flux ERP temps réel |
| *(hors barème)* | [ADR-0010](IndusIAdansCloud/ADR/ADR-0010%20-%20Garde-fous%20m%C3%A9tier%20et%20contr%C3%B4le%20humain%20de%20la%20promotion.md) | garde-fous métier, alias `challenger`, décision humaine, mode shadow (non retenu) |
| ADR-0012 : Estimation des coûts | [ADR-0011](IndusIAdansCloud/ADR/ADR-0011%20-%20Estimation%20budg%C3%A9taire.md) | quote-part du VPS NetCup, comparaison cloud managé, coût humain |
| ADR-0013 : Identification des données personnelles et prise en compte dans l'architecture | [ADR-0012](IndusIAdansCloud/ADR/ADR-0012%20-%20Conformit%C3%A9%20RGPD.md) | inventaire des données personnelles, mesures dans l'architecture, rôles, conservation, hébergement UE |
| ADR-0008 : Solution de monitoring (métrique) ; monitoring de l'état de santé du système entier | [ADR-0014](IndusIAdansCloud/ADR/ADR-0014%20-%20Monitoring%20des%20m%C3%A9triques%20et%20de%20l%27%C3%A9tat%20de%20sant%C3%A9%20avec%20Traceway.md) | Traceway (OpenTelemetry), `/health/system`, métriques RED et applicatives, alertes |
| ADR-0009 : Solution de monitoring (trace) | [ADR-0015](IndusIAdansCloud/ADR/ADR-0015%20-%20Monitoring%20des%20traces%20avec%20Traceway.md) | traces OpenTelemetry de l'API au worker à travers RabbitMQ, tâches Prefect |
| ADR-0010 : Solution de monitoring (logs) | [ADR-0016](IndusIAdansCloud/ADR/ADR-0016%20-%20Monitoring%20des%20logs%20avec%20Traceway.md) | logs de l'API et de Prefect vers Traceway, MLflow référence des scores, conservation 30 jours |
| ADR-0011 : Solution de monitoring (performance du machine learning) | [ADR-0017](IndusIAdansCloud/ADR/ADR-0017%20-%20Monitoring%20de%20la%20performance%20du%20mod%C3%A8le%20avec%20Evidently.md) | Evidently dans un flow Prefect quotidien : dérive, précision réelle, rapports dans MLflow |

## Contribuer

Voir [CONTRIBUTING.md](CONTRIBUTING.md). Merci de respecter le [code de conduite](CODE_OF_CONDUCT.md) et de signaler les failles de sécurité selon [SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE)
