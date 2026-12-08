#!/bin/sh
# Applique les alertes, tableaux de bord et moniteurs de l'ADR-0014 à un projet Traceway.
#
# Prérequis : traceway-write connecté (traceway-write login), et jq.
#   TRACEWAY_PROJECT_ID   projet Traceway cible (un par environnement)
#   Au moins un canal (jamais commités : dépôt public) :
#   TRACEWAY_ALERT_EMAIL  destinataire des alertes par e-mail (le serveur doit avoir un SMTP)
#   TRACEWAY_TELEGRAM_BOT_TOKEN et TRACEWAY_TELEGRAM_CHAT_ID : alertes sur Telegram.
#                         Une règle n'a qu'un canal : Telegram est préféré quand il est configuré.
#   API_BASE_URL          optionnel : adresse publique de l'API, ex. https://api.example.com.
#                         Sans elle, les moniteurs ne sont pas créés (inutiles en local).
#
# Idempotent : chaque élément est retrouvé par son nom, puis mis à jour ou créé.
set -eu
cd "$(dirname "$0")"
: "${TRACEWAY_PROJECT_ID:?définir TRACEWAY_PROJECT_ID}"
TRACEWAY_ALERT_EMAIL=${TRACEWAY_ALERT_EMAIL:-}
TRACEWAY_TELEGRAM_BOT_TOKEN=${TRACEWAY_TELEGRAM_BOT_TOKEN:-}
TRACEWAY_TELEGRAM_CHAT_ID=${TRACEWAY_TELEGRAM_CHAT_ID:-}
if [ -z "$TRACEWAY_ALERT_EMAIL" ] && [ -z "$TRACEWAY_TELEGRAM_CHAT_ID" ]; then
  echo "définir TRACEWAY_ALERT_EMAIL, ou TRACEWAY_TELEGRAM_BOT_TOKEN et TRACEWAY_TELEGRAM_CHAT_ID" >&2
  exit 1
fi
API_BASE_URL=${API_BASE_URL:-}
TW="traceway-write --project $TRACEWAY_PROJECT_ID"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# id_of KIND COLLECTION NAME : identifiant d'un élément existant, vide sinon.
id_of() {
  $TW "$1" list -o json | jq -r --arg n "$3" ".$2[]? | select(.name == \$n) | .id" | head -n 1
}

# save KIND COLLECTION FILE : met à jour l'élément du même nom, ou le crée.
save() {
  name=$(jq -r .name "$3")
  id=$(id_of "$1" "$2" "$name")
  if [ -n "$id" ]; then
    $TW "$1" update "$id" --file "$3" --yes >/dev/null
    echo "mis à jour : $1 « $name »"
  else
    $TW "$1" create --file "$3" --yes >/dev/null
    echo "créé       : $1 « $name »"
  fi
}

# Canaux : les secrets passent par l'environnement et un fichier temporaire, jamais par la sortie.
if [ -n "$TRACEWAY_ALERT_EMAIL" ]; then
  jq --arg to "$TRACEWAY_ALERT_EMAIL" '.config.recipients = [$to]' channels/email.json > "$tmp/channel.json"
  save channels channels "$tmp/channel.json"
  channel_id=$(id_of channels channels "$(jq -r .name channels/email.json)")
fi
if [ -n "$TRACEWAY_TELEGRAM_CHAT_ID" ]; then
  : "${TRACEWAY_TELEGRAM_BOT_TOKEN:?définir TRACEWAY_TELEGRAM_BOT_TOKEN}"
  jq --arg chat "$TRACEWAY_TELEGRAM_CHAT_ID" \
    '.config.botToken = env.TRACEWAY_TELEGRAM_BOT_TOKEN | .config.chatId = $chat' \
    channels/telegram.json > "$tmp/channel.json"
  save channels channels "$tmp/channel.json"
  channel_id=$(id_of channels channels "$(jq -r .name channels/telegram.json)")
fi

for rule in rules/*.json; do
  jq --argjson c "$channel_id" '.channelId = $c' "$rule" > "$tmp/rule.json"
  save alerts rules "$tmp/rule.json"
done

# Tableaux de bord : "upsert" remplace celui du même nom (partagé par les projets qui l'utilisent).
for dashboard in dashboards/*.json; do
  $TW dashboards import --file "$dashboard" --mode upsert --yes >/dev/null
  echo "appliqué   : dashboards « $(jq -r .name "$dashboard") »"
done

if [ -z "$API_BASE_URL" ]; then
  echo "moniteurs  : ignorés (API_BASE_URL non défini)"
  exit 0
fi
for monitor in monitors/*.json; do
  jq --arg base "${API_BASE_URL%/}" '.config.url = $base + .path | del(.path)' "$monitor" > "$tmp/monitor.json"
  save monitors checks "$tmp/monitor.json"
done
