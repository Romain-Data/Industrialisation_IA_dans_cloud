#!/bin/sh
# Applique les alertes, tableaux de bord et moniteurs de l'ADR-0014 à un projet Traceway.
#
# Prérequis : traceway-write connecté (traceway-write login), et jq.
#   TRACEWAY_PROJECT_ID   projet Traceway cible (un par environnement)
#   TRACEWAY_ALERT_EMAIL  destinataire des alertes (jamais commité : dépôt public)
#   API_BASE_URL          optionnel : adresse publique de l'API, ex. https://api.example.com.
#                         Sans elle, les moniteurs ne sont pas créés (inutiles en local).
#
# Idempotent : chaque élément est retrouvé par son nom, puis mis à jour ou créé.
set -eu
cd "$(dirname "$0")"
: "${TRACEWAY_PROJECT_ID:?définir TRACEWAY_PROJECT_ID}"
: "${TRACEWAY_ALERT_EMAIL:?définir TRACEWAY_ALERT_EMAIL}"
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

jq --arg to "$TRACEWAY_ALERT_EMAIL" '.config.recipients = [$to]' channel.json > "$tmp/channel.json"
save channels channels "$tmp/channel.json"
channel_id=$(id_of channels channels "$(jq -r .name channel.json)")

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
