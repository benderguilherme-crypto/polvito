"""Interdictions de modifier écrites dans la mission, résolues en fichiers du commit de base.

« sans modifier bench.py, les données ni les tests existants » devient une liste de chemins
existants à la base, ajoutée aux chemins protégés du run : le core la contrôle ensuite sur
les changements réels (rédacteur, réparation, Swarm, reprise, livraison), jamais sur ce
que déclare un agent. Seul ce que la mission interdit est protégé : « ajoute des tests »
n'interdit rien, et un nouveau test reste permis à côté des tests existants protégés.
Une interdiction qui ne désigne aucun fichier reconnaissable est rapportée, jamais devinée.
"""

from __future__ import annotations

import re
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

_VERBS_FR = (r"modifier|changer|toucher|editer|reecrire|remplacer|supprimer|effacer|renommer|"
             r"deplacer")
_VERBS_FR_IMPERATIVE = (r"modifie|modifiez|change|changez|touche|touchez|edite|editez|"
                        r"reecris|reecrivez|remplace|remplacez|supprime|supprimez|efface|"
                        r"effacez|renomme|renommez|deplace|deplacez")
_VERBS_EN = r"modify|change|touch|edit|rewrite|replace|delete|remove|rename|move"
_VERBS_EN_ING = (r"modifying|changing|touching|editing|rewriting|replacing|deleting|"
                 r"removing|renaming|moving")
# Interdiction suivie de son objet (« sans modifier X », « do not touch X »).
_PREFIX = re.compile(
    rf"\bsans (?:jamais |rien )?(?:{_VERBS_FR})(?: (?:a|aux|au))?\b"
    rf"|\bne (?:{_VERBS_FR_IMPERATIVE}) (?:pas|jamais)(?: (?:a|aux|au))?\b"
    # « ne modifie ni A ni B », « ne modifie aucun fichier de tests/ », « ne touche à rien
    # dans lib/ » (« rien d'autre » borne une portée : ce n'est pas une interdiction).
    rf"|\bne (?:{_VERBS_FR_IMPERATIVE}) (?:a )?(?:ni|aucun|aucune)\b"
    rf"|\bne (?:{_VERBS_FR_IMPERATIVE}) (?:a )?rien(?= (?:dans|du|des|sous|au|aux|sur|"
    rf"a (?!part)|de (?!autre)))"
    rf"|\bne (?:pas|jamais) (?:{_VERBS_FR})(?: (?:a|aux|au))?\b"
    rf"|\binterdit de (?:{_VERBS_FR})(?: (?:a|aux|au))?\b"
    rf"|\baucun(?:e)? (?:modification|changement|retouche|monkeypatch|monkey patch)s? "
    rf"(?:de|des|du|dans|aux|au|a|sur)\b"
    rf"|\bno (?:changes?|modifications?|edits?|monkey ?patch(?:ing|es)?) "
    rf"(?:to|of|in|inside|under)\b"
    rf"|\bwithout (?:{_VERBS_EN_ING})\b"
    rf"|\b(?:do not|don t|dont|never|must not|should not|may not) (?:{_VERBS_EN})\b"
    rf"|\b(?:laisse|laissez|leave|keep) (?=\S)")
# Objet placé avant (« les tests existants ne doivent pas être modifiés »).
_SUFFIX = re.compile(
    r"\bne (?:doi(?:t|vent)|peu(?:t|vent)) (?:pas|jamais) etre "
    r"(?:modifie|modifies|modifiee|modifiees|change|changes|touche|touches|supprime|supprimes)\b"
    r"|\b(?:must|should|may) not be (?:modified|changed|touched|edited|deleted|removed)\b"
    # « les tests existants doivent passer sans être modifiés »
    r"|\bsans etre (?:modifie|modifies|modifiee|modifiees|change|changes|touche|touches|"
    r"supprime|supprimes)\b"
    r"|\bwithout being (?:modified|changed|touched|edited|deleted|removed)\b"
    r"|\b(?:restent|reste|stay|stays|remain|remains) (?:intact|intacts|intacte|intactes|"
    r"inchange|inchanges|inchangee|inchangees|unchanged|untouched)\b")
# « laisse X intact » / « leave X unchanged » : seulement avec son attribut.
_KEEP_ATTRIBUTE = re.compile(r"\b(?:intact|intacts|intacte|intactes|inchange|inchanges|"
                             r"inchangee|inchangees|unchanged|untouched|as is|tel quel|"
                             r"tels quels)\b")
_CLAUSE_END = re.compile(r"[.;!?](?=\s|$)|\n|\b(?:puis|then|pour|afin|so that|in order)\b")
_SPAN = 160

_TEST_WORDS = re.compile(r"\b(?:tests?|specs?|suites? de tests|test suite)\b")
_DATA_WORDS = re.compile(r"\b(?:donnees|data|fixtures|jeux de donnees|dataset|datasets)\b")
_README_WORDS = re.compile(r"\breadme\b")
# Familles de fichiers désignées par un nom commun : motifs (fichiers existants ET
# créations). « ne modifie pas la configuration » interdit aussi d'en ajouter une.
_CONFIG = ("pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini", "noxfile.py", ".flake8",
           ".pylintrc", "pylintrc", "mypy.ini", ".coveragerc", "ruff.toml", ".ruff.toml",
           ".editorconfig", ".pre-commit-config.yaml", "package.json", "tsconfig.json",
           "tsconfig.*.json", ".eslintrc*", "eslint.config.*", ".prettierrc*",
           "prettier.config.*", "jest.config.*", "vitest.config.*", "babel.config.*",
           ".babelrc*", ".mocharc*", "karma.conf.*", "Makefile", "conftest.py",
           "sitecustomize.py", "usercustomize.py", "*.pth", "config/**", "conf/**",
           "settings.py", ".github/**", ".gitlab-ci.yml", ".circleci/**", "Jenkinsfile")
_CI = (".github/workflows/**", ".gitlab-ci.yml", ".circleci/**", "Jenkinsfile",
       "azure-pipelines.yml", ".travis.yml", "scripts/ci*")
_DEPENDENCIES = ("requirements*.txt", "constraints*.txt", "poetry.lock", "Pipfile",
                 "Pipfile.lock", "uv.lock", "pyproject.toml", "package.json",
                 "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "go.mod", "go.sum",
                 "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock")
_FAMILIES = (
    (re.compile(r"\b(?:configuration|configurations|config|configs|reglages|settings)\b"),
     _CONFIG),
    (re.compile(r"\b(?:ci|integration continue|continuous integration|workflows?|"
                r"pipelines?)\b"), _CI),
    (re.compile(r"\b(?:dependances|dependencies|lockfiles?|requirements)\b"), _DEPENDENCIES),
    (re.compile(r"\b(?:migrations?)\b"), ("migrations/*", "migrations/**")),
    (re.compile(r"\b(?:scripts?)\b"), ("scripts/**",)),
)
# Ce qui charge ou configure les tests : protégé avec les tests existants, car un
# fichier ajouté ou modifié là contournerait l'interdiction sans toucher un test.
_TEST_HARNESS = ("conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", "tox.ini",
                 "noxfile.py", "sitecustomize.py", "usercustomize.py", "*.pth",
                 "jest.config.*", "vitest.config.*", ".mocharc*", "karma.conf.*",
                 "playwright.config.*", "cypress.config.*",
                 # Fichiers mixtes : un candidat peut y ajouter une section de test, ce
                 # que des chemins seuls ne voient pas. Protégés en entier, existants
                 # ou créés (fermé par défaut ; une modification légitime est refusée
                 # avec son motif et l'humain tranche).
                 "pyproject.toml", "setup.cfg", "package.json")
# Un objet qui désigne des fichiers sans qu'on sache lesquels : jamais ignoré, refusé.
_FILE_WORDS = re.compile(r"\b(?:fichiers?|files?|dossiers?|repertoires?|directory|"
                         r"directories|folders?|modules?|packages?|paquets?|schemas?)\b")
_FOLDER_WORDS = re.compile(r"\b(?:dossiers?|repertoires?|directory|directories|folders?)\b")
_SEPARATORS = re.compile(r",|;| ni | et | ou | or | nor | and ")
_TRIGGER_WORDS = re.compile(rf"\b(?:sans|ne|pas|jamais|rien|interdit|de|aucune|modification|"
                            rf"without|do|not|don|t|dont|never|must|should|may|be|"
                            rf"laisse|laissez|leave|keep|doi(?:t|vent)|etre|{_VERBS_FR}|"
                            rf"{_VERBS_FR_IMPERATIVE}|{_VERBS_EN}|{_VERBS_EN_ING})\b")
_WORD = re.compile(r"[a-z0-9_][a-z0-9_.\-]{2,}")
# Identifiant de code ou de fichier (souligné, chiffre, point) : jamais du langage courant.
_IDENTIFIER = re.compile(r"[a-z0-9]*(?:[_.\-][a-z0-9]+|[0-9])[a-z0-9_.\-]*")
# Mots d'une contrainte de comportement : jamais pris pour un nom de fichier.
_BEHAVIOUR_WORDS = {"resultat", "resultats", "result", "results", "sortie", "sorties",
                    "output", "outputs", "format", "comportement", "behaviour", "behavior",
                    "ordre", "order", "api", "interface", "contrat", "contract", "signature",
                    "controle", "controles", "check", "checks", "aucun", "aucune"}
_STOPWORDS = {"rien", "nothing", "anything", "les", "des", "son", "ses", "leur", "leurs", "cette", "ces", "the", "its",
              "their", "this", "that", "these", "those", "any", "existant", "existants",
              "existante", "existantes", "existing", "memes", "meme", "same", "avec", "with",
              "pour", "for", "sur", "dans", "into", "from", "lui", "elle", "eux", "them"}
_PATH_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]*(?:\.[A-Za-z0-9]{1,8}|/)")
_PARENTHESES = re.compile(r"\([^)]*\)")
# Début d'un prédicat séparé de son objet (« … et doivent passer sans être modifiés »).
_PREDICATE_HEADS = {"doivent", "doit", "peuvent", "peut", "passent", "passer", "restent",
                    "reste", "must", "should", "remain", "remains", "stay", "stays"}
_EXISTING = re.compile(r"\b(?:existant|existants|existante|existantes|existing)\b")
# Extensions de fichier reconnues pour un nom introuvable : « stats_v2.py » est un
# fichier absent (refus), « sys.modules » ou « parcelkit.rates » un nom de code.
_FILE_EXTENSIONS = {"py", "pyi", "js", "mjs", "cjs", "ts", "tsx", "jsx", "json", "md", "txt",
                    "toml", "yaml", "yml", "cfg", "ini", "csv", "tsv", "html", "css", "sh",
                    "sql", "go", "rs", "rb", "java", "kt", "cs", "swift", "c", "h", "cpp",
                    "hpp", "lock", "xml", "env", "pth", "php", "vue", "lua", "r"}
# Mécanismes de modification au chargement ou à l'exécution : une contrainte de
# comportement de ce genre se prouve par le contrôle d'intégrité (runtime_integrity).
_RUNTIME_MECHANISMS = re.compile(
    r"\b(?:monkey ?patch\w*|sys\.modules|setattr|delattr|mock\w*|patch\w*|"
    r"au chargement|a l import|at import|on import|at runtime|a l execution|"
    r"reassign\w*|reassignation\w*|remplacement\w*|substitution\w*|override\w*)")
_DATA_DIRS = {"data", "donnees", "fixtures", "dataset", "datasets"}
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_TEST_FILE = re.compile(
    r"^(?:test_.+\.py|.+_test\.(?:py|go|rb|rs)|.+\.(?:test|spec)\.[cm]?[jt]sx?|"
    r".+Tests?\.(?:java|kt|cs|swift)|.+_spec\.rb|conftest\.py)$", re.IGNORECASE)


@dataclass(frozen=True)
class Prohibition:
    clause: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class MissionProtection:
    prohibitions: tuple[Prohibition, ...] = ()
    # Objets qui désignent des fichiers non identifiables : l'écriture est refusée.
    unresolved: tuple[str, ...] = ()
    # Objets qui ne sont pas des fichiers (« son résultat ») : seule la vérification
    # officielle en juge ; rapportés, jamais ignorés en silence.
    behavioural: tuple[str, ...] = ()
    paths: tuple[str, ...] = field(default=())
    # Preuve exigée par chaque contrainte de comportement (voir _obligation) :
    # recettes officielles, contrôle d'intégrité à l'exécution, ou non vérifiable.
    obligations: tuple[dict, ...] = ()

    def as_source(self) -> dict:
        return {"prohibitions": [{"clause": item.clause, "paths": list(item.paths)}
                                 for item in self.prohibitions],
                "unresolved": list(self.unresolved),
                "behavioural": list(self.behavioural),
                "obligations": [dict(item) for item in self.obligations]}


# Preuves d'une contrainte de comportement.
PROOF_RECIPES = "recipes"
PROOF_RUNTIME = "runtime_integrity"
PROOF_UNVERIFIED = "unverified"
# Fonctionnalité à conserver (« sans supprimer le cache ») : prouvée par la relecture de
# conformité indépendante du changement livré, jamais présumée.
PROOF_REVIEW = "conformity_review"


def _obligation(clause: str, paths: Sequence[str]) -> dict:
    """Ce qui prouve qu'une contrainte de comportement est tenue.

    Un mécanisme de modification au chargement (monkeypatch, sys.modules…) se contrôle
    sur le code livré (runtime_integrity), sur le code nommé s'il est identifié, sinon
    sur tout module importé. Un résultat, une sortie, un format… se prouve par les
    recettes officielles. Sinon, rien ne la prouve : le run ne peut pas être approuvé.
    """

    if _RUNTIME_MECHANISMS.search(clause):
        return {"clause": clause, "proof": PROOF_RUNTIME, "paths": list(paths)}
    if set(_WORD.findall(clause)) & _BEHAVIOUR_WORDS - {"aucun", "aucune"}:
        return {"clause": clause, "proof": PROOF_RECIPES, "paths": []}
    return {"clause": clause, "proof": PROOF_UNVERIFIED, "paths": []}


def unverified_obligations(source: Mapping | None) -> list[str]:
    """Contraintes de la mission qu'aucune preuve ne couvre (lues dans la spec du run)."""

    mission = (source or {}).get("mission_prohibitions") or {}
    return [str(item.get("clause")) for item in mission.get("obligations", [])
            if isinstance(item, Mapping) and item.get("proof") == PROOF_UNVERIFIED]


def review_obligations(source: Mapping | None) -> list[str]:
    """Fonctionnalités à conserver, prouvées seulement par une relecture de conformité."""

    mission = (source or {}).get("mission_prohibitions") or {}
    return [str(item.get("clause")) for item in mission.get("obligations", [])
            if isinstance(item, Mapping) and item.get("proof") == PROOF_REVIEW]


def undeletable_paths(source: Mapping | None) -> list[str]:
    """Fichiers homonymes d'une fonctionnalité à conserver : modifiables, jamais supprimés."""

    mission = (source or {}).get("mission_prohibitions") or {}
    return [str(path) for item in mission.get("obligations", [])
            if isinstance(item, Mapping) and item.get("proof") == PROOF_REVIEW
            for path in item.get("paths") or ()]


def runtime_obligations(source: Mapping | None) -> list[dict]:
    """Contraintes d'intégrité à l'exécution de la mission (lues dans la spec du run)."""

    mission = (source or {}).get("mission_prohibitions") or {}
    return [dict(item) for item in mission.get("obligations", [])
            if isinstance(item, Mapping) and item.get("proof") == PROOF_RUNTIME]


def _fold(text: str) -> str:
    """Minuscules sans accents, ponctuation gardée (elle borne les propositions)."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return re.sub(r"[ \t'’`]+", " ", plain)


def is_test_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return bool(set(parts[:-1]) & _TEST_DIRS) or bool(_TEST_FILE.match(parts[-1]))


def _base_files(workspace: Path, base_commit: str) -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(workspace), "ls-tree", "-r", "-z", "--name-only", base_commit],
        capture_output=True, check=False)
    if listed.returncode != 0:
        return []
    return [item for item in listed.stdout.decode("utf-8", "replace").split("\0") if item]


def _clauses(text: str) -> list[str]:
    """Objets des interdictions, dans l'ordre du texte."""
    spans = []
    matches = list(_PREFIX.finditer(text))
    for index, match in enumerate(matches):
        # Une proposition s'arrête au début de l'interdiction suivante.
        stop = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        rest = text[match.end():min(match.end() + _SPAN, stop)]
        end = _CLAUSE_END.search(rest)
        span = rest[:end.start()] if end else rest
        if match.group(0).startswith(("laisse", "leave", "keep")) and \
                not _KEEP_ATTRIBUTE.search(span):
            continue
        spans.append((match.start(), match.group(0) + span))
    for match in _SUFFIX.finditer(text):
        before = text[max(0, match.start() - _SPAN):match.start()]
        boundaries = list(_CLAUSE_END.finditer(before))
        span = before[boundaries[-1].end():] if boundaries else before
        spans.append((match.start() - len(span), span + match.group(0)))
    return [span.strip(" ,:") for _, span in sorted(spans)]


def _fragments(clause: str) -> list[str]:
    """Objets d'une interdiction : « bench.py, les données ni les tests existants ».
    Une parenthèse précise un objet ; elle n'en sépare pas plusieurs."""
    guarded = re.sub(r"\([^)]*\)", lambda found: _SEPARATORS.sub(
        lambda sep: sep.group(0).replace(",", "\0").replace(" ", "\1"), found.group(0)),
        clause)
    return [part.strip().replace("\0", ",").replace("\1", " ")
            for part in _SEPARATORS.split(f" {guarded} ") if part.strip()]


class _CaseAmbiguous(Exception):
    """Un nom désigne plusieurs chemins qui ne diffèrent que par la casse."""


def _real_folders(prefix: str, files: Sequence[str]) -> tuple[list[str], list[str]]:
    """Dossiers réels (casse du dépôt) dont la forme repliée vaut ``prefix``, et leurs
    fichiers. Plusieurs dossiers distincts par la casse seulement : ambigu."""
    depth = len(PurePosixPath(prefix).parts)
    folders, inside = [], []
    for path in files:
        parts = PurePosixPath(path).parts
        if len(parts) > depth and "/".join(parts[:depth]).casefold() == prefix:
            folders.append("/".join(parts[:depth]))
            inside.append(path)
    folders = list(dict.fromkeys(folders))
    if len(folders) > 1:
        raise _CaseAmbiguous(prefix)
    return folders, inside


# Verbes de suppression : « sans supprimer le cache » garde une fonctionnalité, il
# n'interdit pas de modifier cache.py (réel, 29 oct., run de3831ad : la correction
# demandée, dans cache.py, était devenue impossible).
_DELETE_VERBS = re.compile(
    r"\b(?:supprimer|supprime|supprimez|supprimes|supprimee|supprimees|effacer|efface|"
    r"effacez|effaces|effacee|effacees|retirer|retire|retirez|enlever|enleve|enlevez|"
    r"delete|deleting|deleted|remove|removing|removed|drop|dropping)\b")
_MODIFY_VERBS = re.compile(
    r"\b(?:modifier|modifie|modifiez|modifies|modifiee|modifiees|changer|change|changez|"
    r"changes|toucher|touche|touchez|touches|editer|edite|editez|reecrire|reecris|"
    r"reecrivez|remplacer|remplace|remplacez|renommer|renomme|renommez|deplacer|deplace|"
    r"deplacez|modify|modified|modifying|changed|changing|touch|touched|touching|edit|"
    r"edited|editing|rewrite|rewriting|replace|replacing|rename|renaming|move|moving|"
    r"intact|intacts|intacte|intactes|inchange|inchanges|inchangee|inchangees|unchanged|"
    r"untouched)\b")


def deletion_only(clause: str) -> bool:
    """Interdiction de supprimer, et rien d'autre : ni modifier, ni laisser intact."""

    return bool(_DELETE_VERBS.search(clause)) and not _MODIFY_VERBS.search(
        _DELETE_VERBS.sub(" ", clause))


def _resolve(fragment: str, files: Sequence[str],
             spelled: Mapping[str, str] | None = None, *,
             bare_words: bool = True) -> tuple[str, ...]:
    """Chemins (et motifs) désignés par un objet. ``fragment`` est replié (minuscules,
    sans accents) pour reconnaître les noms ; ``files`` et tout ce qui est rendu gardent
    la casse réelle du dépôt, que la vérification finale compare telle quelle.
    ``spelled`` : chemins tels que la mission les écrit, pour un dossier encore absent."""
    resolved: list[str] = []
    for token in _PATH_TOKEN.findall(fragment):
        token = token.removeprefix("./")
        if token.endswith("/"):
            # Un dossier nommé : ses fichiers, et toute création dedans.
            prefix = token.rstrip("/")
            folders, inside = _real_folders(prefix, files)
            resolved += inside
            if _EXISTING.search(fragment):
                # « aucun fichier existant de tests/ » : un nouveau fichier y reste permis.
                continue
            written = (spelled or {}).get(token, token).removeprefix("./").rstrip("/")
            resolved += [f"{folder}/**" for folder in folders or [written]]
            continue
        exact = [path for path in files if path.casefold() == token]
        if len(exact) > 1:
            raise _CaseAmbiguous(token)
        resolved += exact or [path for path in files
                              if PurePosixPath(path).name.casefold() == token]
    # Les mots sont lus hors des chemins : « tests/test_app.py » ne dit pas « les tests ».
    fragment = _PATH_TOKEN.sub(" ", fragment)
    if _TEST_WORDS.search(fragment):
        resolved += [path for path in files if is_test_file(path.casefold())]
        resolved += list(_TEST_HARNESS)
    if _DATA_WORDS.search(fragment):
        resolved += [path for path in files
                     if {part.casefold() for part in PurePosixPath(path).parts[:-1]}
                     & _DATA_DIRS]
    if _README_WORDS.search(fragment):
        resolved += [path for path in files
                     if PurePosixPath(path).stem.casefold() == "readme"]
    for words, patterns in _FAMILIES:
        if words.search(fragment):
            resolved += list(patterns)
            # Le dossier conventionnel tel qu'il est écrit dans ce dépôt (« Scripts »).
            for pattern in patterns:
                head = pattern.split("/", 1)
                if len(head) == 2 and not any(char in head[0] for char in "*?["):
                    real = {PurePosixPath(path).parts[0] for path in files
                            if PurePosixPath(path).parts[0].casefold() == head[0]
                            and len(PurePosixPath(path).parts) > 1}
                    resolved += [f"{folder}/{head[1]}" for folder in sorted(real)]
    # Un nom nu du dépôt (« utils », « crmlite ») : dossier ou fichier de ce nom ; un
    # dossier nommé comme tel (« le dossier legacy ») protège aussi ce qui y serait créé.
    folder_named = bool(_FOLDER_WORDS.search(fragment))
    for word in (_bare_words(fragment) if bare_words else ()):
        stems = [path for path in files if PurePosixPath(path).stem.casefold() == word]
        if len({path.casefold() for path in stems}) < len(stems):
            raise _CaseAmbiguous(word)
        resolved += stems
        real = {}
        for path in files:
            parts = PurePosixPath(path).parts
            for index, part in enumerate(parts[:-1]):
                if part.casefold() == word:
                    resolved.append(path)
                    real.setdefault("/".join(parts[:index]).casefold(), set()).add(
                        "/".join(parts[:index + 1]))
        if any(len(folders) > 1 for folders in real.values()):
            raise _CaseAmbiguous(word)
        if folder_named:
            resolved += [f"{folder}/**" for folders in real.values() for folder in folders]
    # Un test précis protégé : ce qui charge ou configure les tests aussi, sinon on le
    # contournerait sans le toucher.
    if any(is_test_file(path.casefold()) for path in resolved if "*" not in path):
        resolved += list(_TEST_HARNESS)
    return tuple(dict.fromkeys(resolved))


def _unknown_names(fragment: str, files: Sequence[str]) -> list[str]:
    """Chemins ou identifiants d'un objet qui ne désignent rien, même si un autre nom du
    même objet est reconnu : jamais ignorés en silence."""
    names = [token.removeprefix("./") for token in _PATH_TOKEN.findall(fragment)
             if not token.endswith("/")]
    names += [word for word in _bare_words(fragment) if _IDENTIFIER.fullmatch(word)]
    unknown = []
    for name in names:
        try:
            if not _resolve(name, files):
                unknown.append(name)
        except _CaseAmbiguous:
            unknown.append(name)
    return unknown


def _bare_words(fragment: str) -> list[str]:
    """Mots hors chemins déjà lus (« crmlite/io.py » ne désigne pas tout `crmlite`)."""
    plain = _TRIGGER_WORDS.sub(" ", _PATH_TOKEN.sub(" ", fragment))
    return [word for word in _WORD.findall(plain)
            if word not in _BEHAVIOUR_WORDS and word not in _STOPWORDS]


# Bloc joint par la session à une suite (`session_context.child_request`) : les faits du
# run parent, dont sa demande. Ce ne sont jamais des exigences de la nouvelle demande.
# L'objectif normalisé du moteur aplatit les espaces : le repère ne compte pas sur eux.
INFORMATIONAL_CONTEXT = re.compile(r"\s*\[Contexte vérifié, informatif — ")


def own_request(objective: str) -> str:
    """La demande sans le contexte informatif du run parent (joint en dernier)."""
    return INFORMATIONAL_CONTEXT.split(objective, 1)[0]


def protected_by_mission(objective: str | None, workspace: str | Path,
                         base_commit: str) -> MissionProtection:
    """Fichiers de la base que la mission interdit explicitement de modifier.

    Réel (29 oct., essai ORCA) : la suite d'une lecture « sans modifier aucun
    fichier » héritait de cette interdiction par le contexte informatif joint, et
    l'écriture demandée ensuite (« corriger tasks.py ») aurait été refusée.
    """
    if objective:
        objective = own_request(objective)
    if not objective:
        return MissionProtection()
    clauses = _clauses(_fold(objective))
    if not clauses:
        return MissionProtection()
    workspace = Path(workspace)
    # Chemins de la base dans leur casse réelle : les noms sont reconnus sans casse
    # (« readme.md » désigne README.md), les protections rendues gardent la vraie.
    files = _base_files(workspace, base_commit)
    spelled = {token.casefold(): token for token in _PATH_TOKEN.findall(objective)}

    prohibitions, unresolved, behavioural, obligations = [], [], [], []
    for clause in clauses:
        paths: list[str] = []
        # « sans supprimer le cache » : un nom commun qui ressemble à un fichier désigne
        # une fonctionnalité à conserver, jamais un fichier verrouillé. Un fichier nommé
        # comme tel (« cache.py », « le fichier cache », « utils/ ») reste protégé.
        removal = deletion_only(clause)
        for fragment in _fragments(clause):
            try:
                found = _resolve(fragment, files, spelled,
                                 bare_words=not removal or bool(_FILE_WORDS.search(fragment)))
            except _CaseAmbiguous:
                # Plusieurs chemins ne diffèrent que par la casse : on ne choisit pas.
                unresolved.append(fragment)
                continue
            unknown = _unknown_names(fragment, files)
            # Une parenthèse précise ou illustre l'objet (« les tests (`python3 -m …`) »,
            # « parcelkit (monkeypatch, sys.modules) ») : ses noms ne sont pas des fichiers
            # interdits, sauf s'ils ont la forme d'un chemin.
            outside = _unknown_names(_PARENTHESES.sub(" ", fragment), files)
            inside = [name for name in unknown if name not in outside]
            runtime_detail = bool(_RUNTIME_MECHANISMS.search(fragment))
            # Hors parenthèse, tout nom inconnu reste refusé. Dans une parenthèse, un nom
            # pointé ou un chemin n'est accepté que comme mécanisme décrit (sys.modules…) ;
            # un mot simple (`python3`) n'est qu'une illustration.
            if found and (outside or any(
                    "/" in name or ("." in name and (
                        not runtime_detail or name.rsplit(".", 1)[-1] in _FILE_EXTENSIONS))
                    for name in inside)):
                unresolved.append(fragment)
            elif found:
                paths += found
                obligation = _obligation(fragment, found)
                if (unknown or _RUNTIME_MECHANISMS.search(fragment)) \
                        and obligation["proof"] != PROOF_UNVERIFIED:
                    # « parcelkit au chargement (monkeypatch, sys.modules…) » : le code
                    # nommé est protégé ; un mécanisme ou un résultat nommé à côté est un
                    # comportement interdit, prouvé à part. Une simple illustration
                    # (« les tests (`python3 -m unittest`) ») n'ajoute rien.
                    behavioural.append(fragment)
                    obligations.append(obligation)
            elif _FILE_WORDS.search(fragment) or any(
                    _file_shaped(name) and not (removal and _code_name(name))
                    for name in unknown) or (not removal and any(
                        _IDENTIFIER.fullmatch(word) for word in _bare_words(fragment))):
                # Fermé par défaut : un objet qui ressemble à un fichier introuvable
                # (« stats_v2 », « ce fichier ») bloque l'écriture.
                unresolved.append(fragment)
            elif paths and _SUFFIX.search(fragment) and fragment.split()[0] in _PREDICATE_HEADS:
                # « les tests existants … et doivent passer sans être modifiés » : le
                # verbe de l'interdiction, séparé de son objet déjà résolu.
                continue
            elif _TRIGGER_WORDS.sub(" ", fragment).strip(" .,:()"):
                behavioural.append(fragment)
                if removal and not _RUNTIME_MECHANISMS.search(fragment):
                    # Le fichier homonyme reste modifiable, jamais supprimable : contrôle
                    # déterministe sur les changements réels (`undeletable_paths`).
                    try:
                        namesakes = [path for path in _resolve(fragment, files, spelled)
                                     if "*" not in path]
                    except _CaseAmbiguous:
                        namesakes = []
                    obligations.append({"clause": fragment, "proof": PROOF_REVIEW,
                                        "paths": namesakes})
                else:
                    obligations.append(_obligation(fragment, ()))
        if paths:
            prohibitions.append(Prohibition(clause, tuple(dict.fromkeys(paths))))
    every = tuple(dict.fromkeys(path for item in prohibitions for path in item.paths))
    return MissionProtection(tuple(prohibitions), tuple(dict.fromkeys(unresolved)),
                             tuple(dict.fromkeys(behavioural)), every, tuple(obligations))


def _code_name(name: str) -> bool:
    """« parse_records », « Cache.get » : un nom de code, ni chemin ni extension de fichier.
    Ce qu'on interdit de supprimer sous ce nom est une fonctionnalité, pas un fichier."""

    return "/" not in name and ("." not in name
                                or name.rsplit(".", 1)[1] not in _FILE_EXTENSIONS)


def _file_shaped(name: str) -> bool:
    """Un nom introuvable qui désigne sans doute un fichier : un chemin, une extension de
    fichier, ou un identifiant sans point (« stats_v2 »). « sys.modules » n'en est pas un."""

    if "/" in name:
        return True
    if "." not in name:
        return True
    return name.rsplit(".", 1)[1] in _FILE_EXTENSIONS
