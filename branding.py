"""Identité publique du produit (couche d'affichage).

Trois couches :
- affichage : le nom public est Polvito, son auteur Guilherme Bender ;
- commandes : `polvito` est la commande utilisateur, `potato` reste acceptée ;
- technique : les identifiants historiques (`potato.py`, `~/.potato-runtime`,
  `PotatoSession`, tables, variables d'environnement, intégrations) sont conservés
  tels quels pour ne casser ni données, ni mémoires, ni intégrations existantes.
"""

PRODUCT_NAME = "Polvito"
AUTHOR = "Guilherme Bender"

# Identité Git neutre des dépôts techniques créés par le moteur (clones isolés,
# instantanés de sources). Le banc de mesure garde la sienne : ses empreintes de
# commit servent de clés à l'historique des mesures.
GIT_NAME = "Polvito"
GIT_EMAIL = "polvito@localhost"

# Plus ancienne version de Python vérifiée par les tests ciblés de la commande.
PYTHON_MINIMUM = (3, 13)
