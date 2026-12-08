# Alertes et moniteurs Traceway (ADR-0014)

Configuration des alertes de [ADR-0014](../../IndusIAdansCloud/ADR/), appliquée par [`apply.sh`](apply.sh) avec le CLI `traceway-write` (2.1.16 ou plus).

| Fichier | Rôle |
|---|---|
| `channel.json` | Canal e-mail. Le destinataire vient de `TRACEWAY_ALERT_EMAIL`, jamais du dépôt. |
| `rules/*.json` | Une règle d'alerte par fichier. Le script y ajoute l'identifiant du canal. |
| `dashboards/*.json` | Tableaux de bord, importés en mode `upsert` (remplace celui du même nom). |
| `monitors/*.json` | Moniteurs HTTP. Le script construit l'URL à partir de `API_BASE_URL` et de `path`. |

Les seuils sont des premières valeurs, à ajuster après quelques semaines d'observation.

```bash
TRACEWAY_PROJECT_ID=<id> TRACEWAY_ALERT_EMAIL=<destinataire> API_BASE_URL=<url de l'API> ./apply.sh
```

Le script retrouve chaque élément par son nom : renommer une règle dans un fichier en crée une nouvelle (supprimer l'ancienne dans Traceway).
