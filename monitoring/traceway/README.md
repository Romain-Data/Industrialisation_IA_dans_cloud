# Alertes et moniteurs Traceway (ADR-0014)

Configuration des alertes de [ADR-0014](../../IndusIAdansCloud/ADR/), appliquée par [`apply.sh`](apply.sh) avec le CLI `traceway-write` (2.1.16 ou plus).

| Fichier | Rôle |
|---|---|
| `channels/email.json` | Canal e-mail. Le destinataire vient de `TRACEWAY_ALERT_EMAIL`, jamais du dépôt. Le serveur Traceway doit avoir un SMTP. |
| `channels/telegram.json` | Canal Telegram. Le jeton du bot et la conversation viennent de `TRACEWAY_TELEGRAM_BOT_TOKEN` et `TRACEWAY_TELEGRAM_CHAT_ID`. |
| `rules/*.json` | Une règle d'alerte par fichier. Le script y ajoute l'identifiant du canal : une règle n'en a qu'un, Telegram s'il est configuré, l'e-mail sinon. |
| `dashboards/*.json` | Tableaux de bord, importés en mode `upsert` (remplace celui du même nom). |
| `monitors/*.json` | Moniteurs HTTP. Le script construit l'URL à partir de `API_BASE_URL` et de `path`. |

Les seuils sont des premières valeurs, à ajuster après quelques semaines d'observation.

```bash
TRACEWAY_PROJECT_ID=<id> TRACEWAY_ALERT_EMAIL=<destinataire> API_BASE_URL=<url de l'API> ./apply.sh

# Alertes sur Telegram (jeton du bot donné par @BotFather, à garder dans un .env non commité)
TRACEWAY_PROJECT_ID=<id> TRACEWAY_TELEGRAM_BOT_TOKEN=<jeton> TRACEWAY_TELEGRAM_CHAT_ID=<conversation> ./apply.sh
```

Pour trouver l'identifiant de la conversation : écrire au bot, puis lire `message.chat.id` dans `https://api.telegram.org/bot<jeton>/getUpdates`.

Le script retrouve chaque élément par son nom : renommer une règle dans un fichier en crée une nouvelle (supprimer l'ancienne dans Traceway).
