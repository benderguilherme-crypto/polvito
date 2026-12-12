# Polvito

**Un orchestrateur multi-agents indépendant des fournisseurs d'IA, pour le travail
logiciel sur votre propre machine.**

Polvito coordonne plusieurs agents de programmation sur un projet Git local : un modèle
écrit, un autre relit, les tests du projet tranchent, et rien n'arrive dans votre dépôt
sans votre « oui ». Vous choisissez les fournisseurs, les modèles, les comptes et les
abonnements. Polvito ne fournit, ne revend et ne relaie aucun service d'IA : il pilote
les outils officiels en ligne de commande que vous installez et connectez vous-même.

Auteur : **Guilherme Bender** · Plateforme : **macOS** · Statut : **préversion** · Licence : **Source Available**

> English: see [README.md](README.md). La documentation détaillée est en anglais.

---

## Pourquoi Polvito

Un modèle qui vérifie son propre travail offre une garantie faible. Polvito sépare les
rôles :

- **Celui qui écrit et celui qui relit sont des modèles différents** dès que votre
  équipe le permet.
- **La preuve vient de l'exécution, pas des affirmations.** Les vérifications
  officielles déclarées par le projet tournent dans un environnement confiné ; un modèle
  qui affirme « les tests passent » ne compte pas.
- **Vous gardez la main.** Chaque lancement, chaque écriture dans le projet et chaque
  commit est une décision séparée et explicite. Des budgets plafonnent les appels.
- **Aucune dépendance imposée.** Les fournisseurs sont facultatifs : un seul, plusieurs,
  ou un changement à tout moment.

## Ce que Polvito sait faire

| Type de travail | Exemples |
|---|---|
| Comprendre | `how`, `why`, investigations, revue d'architecture |
| Modifier le code | `bug-fix`, `feature`, `refactoring`, `tdd` |
| Comparer | `arena` (plusieurs implémentations jugées côte à côte) |
| Travaux longs | plans en plusieurs phases, missions, orchestration |
| Livrer | examiner le résultat vérifié, l'appliquer, le commiter, ouvrir une PR |

Tout est accessible depuis une conversation persistante (`polvito session`), par des
commandes ponctuelles et, en option, depuis une interface web locale.

## Fournisseurs

Polvito pilote les outils officiels avec vos propres comptes. Chaque fournisseur est
facultatif : installez seulement ceux que vous voulez utiliser.

| Fournisseur | Outil utilisé | Intégration | Testé par l'auteur (macOS, oct.–nov. 2026) |
|---|---|---|---|
| Anthropic (Claude) | Claude Code (`claude`) | Incluse, facultative | Lecture, écriture et relecture en conditions réelles |
| OpenAI | Codex CLI (`codex`) | Incluse, facultative | Lecture, écriture et relecture en conditions réelles |
| xAI (Grok) | Cursor Agent CLI (`cursor-agent`) | Incluse, facultative | Lecture seule confinée et contrôle des capacités ; aucun run réel à trois modèles pour l'instant |

« Testé » veut dire : utilisé par l'auteur sur son Mac, avec ses comptes et les versions
des outils de l'époque. Ce n'est pas une garantie pour d'autres versions ou
configurations. Les limites connues de chaque intégration sont dans
[LIMITATIONS.md](LIMITATIONS.md).

L'usage d'un fournisseur via Polvito relève de ses conditions et de votre abonnement.
L'auteur n'a pas vérifié que les conditions de chaque fournisseur autorisent cet usage :
vérifiez-les vous-même avant utilisation.

Au moins un fournisseur est nécessaire. La vérification indépendante demande au moins
deux modèles distincts. Les modèles disponibles dépendent de votre propre abonnement.

## Démarrage rapide

```bash
# 1. Prérequis : macOS, Python 3.13 ou plus, Git, au moins un outil de fournisseur connecté.
git clone <adresse-du-dépôt-public> ~/polvito
mkdir -p ~/bin && ln -s ~/polvito/polvito ~/bin/polvito   # ~/bin doit être dans le PATH
polvito --version

# 2. Choisir une fois son équipe (taper le code affiché dans une alerte macOS).
polvito profiles --providers
polvito team set --providers anthropic,openai --priority balanced

# 3. Préparer un projet et ouvrir une conversation.
cd ~/projets/mon-app
polvito setup --workspace .
polvito session --workspace .
```

Étapes détaillées (en anglais) : [INSTALL.md](INSTALL.md), puis
[GETTING-STARTED.md](GETTING-STARTED.md).

## Bon à savoir

- Les messages de l'outil sont aujourd'hui en **français**.
- `polvito` et l'ancienne commande `potato` sont équivalentes. Les noms internes
  (`potato.py`, `~/.potato-runtime`, `.potato/`) sont conservés pour la compatibilité.
- Polvito n'est affilié à aucun fournisseur (Anthropic, OpenAI, xAI, Cursor…). Les noms
  de produits appartiennent à leurs propriétaires. Chaque utilisateur reste responsable
  du respect des conditions de ses fournisseurs.

## Licence

Polvito est un logiciel **Source Available** (code source disponible), sous la
**Polvito Community License 1.0** (voir [LICENSE](LICENSE)). Ce n'est pas une licence
open source. En résumé :

- usage personnel, professionnel et commercial gratuit ;
- modification, forks et redistribution gratuite autorisés, sous la même licence ;
- prestations professionnelles rémunérées (conseil, développement, formation,
  assistance) et produits que vous réalisez avec Polvito autorisés ;
- vendre Polvito, une version dérivée ou un accès payant à Polvito lui-même exige
  l'autorisation écrite de l'auteur ;
- la licence ne revendique aucun droit sur les résultats produits avec Polvito, sans
  rien garantir quant à leur propriété ;
- les composants tiers gardent leurs propres licences (voir [NOTICE](NOTICE)).

Ce résumé n'est pas la licence : seul le fichier [LICENSE](LICENSE), en anglais, fait foi.

© 2026 Guilherme Bender.
