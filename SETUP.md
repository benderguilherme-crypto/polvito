# Préparer un projet et lire les résultats

## Préparer : `/setup` (session) ou `potato setup` (terminal)

```bash
potato session --workspace "$PWD"      # puis : /setup
potato setup --workspace "$PWD"        # même diagnostic, hors session
```

1. **Diagnostic, sans rien exécuter** — aucun modèle, aucun script du dépôt, aucune
   installation, aucun réseau. Potato lit l'état Git (branche, révision, changements
   locaux), les fichiers suivis et la configuration existante. Chaque information porte
   son origine : *observée* (Git), *déclarée* (`package.json` « test », configuration
   Potato), *déduite* (fichiers `test_*.py`, configuration pytest) ou *inconnue*. Une
   commande lue dans un README reste un indice : elle n'est jamais proposée d'office.
2. **Proposition** — commandes exactes, répertoire (racine, copie du commit HEAD),
   confinement de `verify.py` (réseau coupé, HOME temporaire), délai (300 s par recette),
   prérequis, scripts associés (`pretest`, `posttest`), différence exacte du fichier
   `.potato/verification.json` qui serait créé ou modifié, et une empreinte.
3. **Après ton « oui »** — les recettes s'exécutent confinées, une réservation au
   governor par commande locale ; le verdict est celui de la vérification officielle
   (« 0 test » = échec). Si tout réussit, le fichier est écrit atomiquement ; c'est le
   seul chemin touché. Si une recette échoue, rien n'est écrit sauf second « oui »
   explicite (`--save-failing` en terminal), et l'échec reste mémorisé.
4. **Commit de préparation** — les runs lisent la configuration *commitée*. Potato ne
   la commite pas ; il affiche la procédure :

   ```bash
   git add .potato/verification.json
   git commit -m "chore: declare Potato verification" -- .potato/verification.json
   ```

Projet inconnu : `/setup --command "<commande>"` (répétable, exécutée sans shell).
Relancer `/setup` reconnaît une configuration déjà validée (rien à refaire ;
`--recheck` pour réexécuter). Si le projet change entre la proposition et le « oui »,
rien ne part : la nouvelle proposition doit être relue.

L'état de préparation est donné **par usage**, jamais en « prêt » global : lecture,
écriture, recettes (validées, en échec, jamais exécutées), publication GitHub, avec
l'action précise qui débloque.

## Piloter l'application : `/setup --usage` ou `potato setup --usage`

Les recettes prouvent que les tests passent ; un **scénario d'usage** prouve qu'un
utilisateur obtient le résultat attendu. Le projet le décrit dans `.potato/usage.json`
(version `potato-usage-1`) :

```json
{"version": "potato-usage-1", "surface": "cli",
 "doctor": {"command": ["python3", "todo.py", "--version"], "output_contains": "todo 1.0"},
 "features": [{"id": "add-task", "title": "Ajouter une tâche",
   "reach": "python3 todo.py add <texte>",
   "drive": [{"command": ["python3", "todo.py", "add", "pain"]},
             {"command": ["python3", "todo.py", "list"]}],
   "end_state": {"output_contains": "1. pain", "files": {"tasks.json": "pain"}}}]}
```

- Entrées : `prepare` (facultatif), `doctor` (obligatoire, doit rester en lecture :
  un fichier modifié le fait échouer), `features` (la carte : accès utilisateur,
  pilotage par commandes sans shell, état final observable — sortie et/ou fichiers),
  `cleanup` (facultatif). Délai par étape : 300 s au plus.
- Après « oui » (ou `--confirm <empreinte>`), tout s'exécute sur UNE copie confinée du
  commit HEAD (réseau coupé, governor), dans l'ordre. La preuve est écrite dans
  `<runtime>/setup/usage-evidence/…` avant le nettoyage, qui ne termine que les
  processus lancés par ce scénario puis détruit la copie ; une preuve disparue fait
  échouer l'exécution.
- États par fonctionnalité : **enregistré** (fichier valide, jamais exécuté avec
  succès), **VÉRIFIÉ** (exécution réussie de CE contenu, sur ce code), **en échec**,
  **périmé** (le code a changé), **non piloté**. Modifier le fichier repasse à
  « enregistré ».
- Portée : surface `cli` seulement. `web`, `desktop`, `mobile`, `api`, `library` sont
  acceptés comme déclaration mais **jamais pilotés ni déclarés vérifiés**. Potato ne
  génère pas ce fichier : il l'affiche, l'exécute et le juge.

## Lire un résultat : `/report` ou `potato report <run>`

Le rapport commence par un **bilan** relu dans les états officiels, sans modèle :
demande, état réel, travail exécuté, vérification finale, fichiers, puis l'échelle de
livraison — exécuté · vérifié · *clone seulement* ou appliqué · commité · publié ·
fusionné — chaque marche établie par sa propre preuve. Suivent les appels enregistrés
(modèles, contrôles de connexion, commandes locales, plafond) et la **prochaine action
réellement disponible** (`/resume` seulement si reprenable, `/commit` seulement pour une
livraison appliquée non commitée, `/publish`, `/pr`, `/merge`, ou relance explicite).
Le détail existant (compte rendu final, rapport technique, vues des parcours) suit.

## Limites connues

- Détection automatique : projets Python (unittest, pytest configuré) et script
  `test` de `package.json` (npm, yarn, pnpm). Le reste (Go, Rust, Makefile…) se déclare
  avec `--command`.
- La validation tourne sur le commit HEAD, sans les modifications non commitées ni les
  fichiers de secrets. Dépendances non versionnées (`node_modules`, paquets Python hors
  runtime approuvé) : la recette échoue ; Potato n'installe rien.
- Les recettes en VM (`vm-loopback`) ne sont pas exécutées par `/setup`, seulement par
  un run. Le délai n'est pas réglable dans le fichier.
- Les contrôles de connexion d'un run ordinaire ne sont pas inscrits au registre du
  governor : le bilan donne la partie connue et dit que le total exact est inconnu.
- Les écrans de `/setup` sont en français ; le bilan suit la langue de la demande.
  Le texte d'action d'une mission vient de sa vue officielle (en anglais).
