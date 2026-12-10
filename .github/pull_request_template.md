<!-- Pull request vers `develop` (voir CONTRIBUTING.md). Supprimez les lignes sans objet. -->

## Pourquoi

<!-- Le besoin ou le problème. Lien vers l'issue : « Closes #123 ». -->

## Quoi

<!-- Ce qui change, en quelques puces. -->

## Comment tester

<!-- Commandes, requêtes ou scénario pour vérifier le changement. -->

## Checklist

- [ ] `uv run ruff check .` passe
- [ ] `uv run pylint src` passe (score minimal de `pyproject.toml`)
- [ ] `uv run pytest` passe, avec des tests pour la fonctionnalité ou la correction
- [ ] [`openapi.yml`](../openapi.yml) est à jour si une route ou un schéma change
- [ ] Une migration Alembic, additive et rétrocompatible, accompagne tout changement de modèle SQLAlchemy
- [ ] Un ADR (`IndusIAdansCloud/ADR/`) documente tout choix structurant
- [ ] Nouvelle variable d'environnement : déclarée dans `src/config.py` et documentée dans le README
- [ ] Aucun secret dans le code, les fichiers Compose ou la description (pas même un mot de passe d'exemple ou par défaut)
