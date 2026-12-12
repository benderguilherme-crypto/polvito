"""`/setup` : préparer un projet pour Potato — diagnostic, proposition, état de préparation.

Rien ici n'exécute le projet : le diagnostic lit des fichiers et l'état Git (sans
verrou), il ne lance aucun modèle, aucun script du dépôt, aucune installation et
aucun réseau. Chaque information garde son origine :

- ``declared`` : écrite explicitement par le projet (``package.json`` « test »,
  ``.potato/verification.json``) — déclarée, jamais vérifiée pour autant ;
- ``inferred`` : déduite de fichiers (tests Python présents, configuration pytest) ;
- ``unknown`` : rien de lisible ne permet de conclure.

Une commande lue dans un README n'est qu'un indice, jamais une proposition.
L'exécution confirmée, l'enregistrement et la mémoire des validations sont dans
``project_setup_run``.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import project_history as history

CONFIG_PATH = ".potato/verification.json"
CONFIG_VERSION = "potato-verification-1"
# Délai de verify.py pour une recette sans `timeout_seconds` ; le fichier du projet
# ne peut pas le changer (clé hors schéma).
DEFAULT_TIMEOUT = 300
NPM_PLACEHOLDER = re.compile(r"no test specified", re.IGNORECASE)
SHELL_TOKENS = {"&&", "||", "|", ";", ">", ">>", "<", "&", "2>", "2>&1"}
README_HINT = re.compile(r"(python3? -m (?:pytest|unittest)[^`\n]*|pytest\b[^`\n]*|npm (?:run )?test"
                         r"|yarn test|pnpm test|make test|cargo test|go test[^`\n]*)")
OTHER_MARKERS = {"go.mod": "Go", "Cargo.toml": "Rust", "Gemfile": "Ruby", "pom.xml": "Java",
                 "build.gradle": "Java/Kotlin", "composer.json": "PHP", "mix.exs": "Elixir"}
MAX_LISTED = 8


@dataclass
class Recipe:
    id: str
    command: list[str]
    origin: str                     # declared | inferred | explicit | existing
    source: str                     # d'où vient la commande
    runs_also: list[str] = field(default_factory=list)  # scripts associés (pretest…)

    def as_config(self) -> dict[str, Any]:
        return {"id": self.id, "command": list(self.command), "expect": "success",
                "required": True}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(path: Path, limit: int = 400_000) -> bytes | None:
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= limit:
            return path.read_bytes()
    except OSError:
        pass
    return None


# --- Diagnostic -------------------------------------------------------------------

def _git_state(workspace: Path) -> dict[str, Any]:
    state: dict[str, Any] = {"is_repo": False, "root": None, "branch": None, "head": None,
                             "tracked_changes": [], "untracked": []}
    try:
        root = history.git(workspace, "rev-parse", "--show-toplevel").strip()
    except history.HistoryUnavailable:
        return state
    state.update(is_repo=True, root=root)
    state["branch"] = history.git(root, "branch", "--show-current", check=False).strip() or None
    head = history.git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}",
                       check=False).strip()
    state["head"] = head or None
    raw = history.git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      check=False)
    entries = raw.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC":
            index += 1  # chemin d'origine du renommage
        (state["untracked"] if code == "??" else state["tracked_changes"]).append(path)
    return state


def _files(workspace: Path, git_state: dict[str, Any]) -> list[str]:
    if git_state["is_repo"] and git_state["head"]:
        listed = history.git(workspace, "ls-files", "-z", check=False).split("\0")
        return sorted(item for item in listed if item)
    found = []
    for path in sorted(workspace.rglob("*")):
        relative = path.relative_to(workspace)
        if any(part.startswith(".") or part == "node_modules" for part in relative.parts):
            continue
        if path.is_file():
            found.append(relative.as_posix())
        if len(found) > 5000:
            break
    return found


def _tool(name: str) -> dict[str, Any]:
    """Outil du PATH, sans l'exécuter. Les approbations de runtimes ne sont lues que par le
    runner de vérification : sous /Users, la visibilité reste inconnue jusqu'à l'exécution."""

    found = shutil.which(name)
    if not found:
        return {"name": name, "path": None, "visible": False}
    real = Path(found).resolve()
    return {"name": name, "path": str(real), "visible": not real.is_relative_to("/Users")}


def diagnose(workspace: str | Path) -> dict[str, Any]:
    """État du projet, lu sans rien exécuter du projet ; chaque fait garde son origine."""

    workspace = Path(workspace).resolve()
    git_state = _git_state(workspace)
    root = Path(git_state["root"]) if git_state["root"] else workspace
    files = _files(root, git_state)
    inputs: dict[str, str | None] = {}

    def read(relative: str) -> bytes | None:
        data = _read(root / relative)
        inputs[relative] = _sha(data) if data is not None else None
        return data

    languages: list[dict[str, Any]] = []
    declared: list[dict[str, Any]] = []
    unsupported: list[str] = []
    python_tests = [item for item in files if re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$",
                                                        item)]
    python_markers = [name for name in ("pyproject.toml", "setup.py", "setup.cfg",
                                        "requirements.txt", "pytest.ini", "tox.ini")
                      if name in files]
    pyproject = (read("pyproject.toml") or b"").decode("utf-8", "replace") \
        if "pyproject.toml" in files else ""
    pytest_config = [name for name in ("pytest.ini", "conftest.py") if name in files]
    if "[tool.pytest" in pyproject:
        pytest_config.append("pyproject.toml [tool.pytest…]")
    for name in ("setup.cfg", "tox.ini"):
        if name in files and b"pytest" in (read(name) or b""):
            pytest_config.append(f"{name} (section pytest)")
    if python_tests or python_markers or any(item.endswith(".py") for item in files):
        languages.append({"name": "Python", "origin": "inferred",
                          "evidence": (python_markers + python_tests)[:MAX_LISTED]
                          or [next(item for item in files if item.endswith(".py"))]})
    package: dict[str, Any] | None = None
    if "package.json" in files:
        raw = read("package.json")
        try:
            package = json.loads(raw or b"")
            if not isinstance(package, dict):
                raise ValueError("objet attendu")
        except ValueError as error:
            package = {"__invalid__": str(error)[:120]}
        languages.append({"name": "JavaScript/Node", "origin": "declared",
                          "evidence": ["package.json"]})
        scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
        test = scripts.get("test")
        if isinstance(test, str):
            declared.append({"source": "package.json scripts.test", "command": test,
                             "placeholder": bool(NPM_PLACEHOLDER.search(test)),
                             "hooks": {name: scripts[name] for name in ("pretest", "posttest")
                                       if isinstance(scripts.get(name), str)}})
    for name, language in OTHER_MARKERS.items():
        if name in files:
            unsupported.append(f"{language} ({name})")
    makefile = (read("Makefile") or b"").decode("utf-8", "replace") if "Makefile" in files else ""
    if re.search(r"^test\s*:", makefile, re.MULTILINE):
        declared.append({"source": "Makefile (cible test)", "command": "make test",
                         "placeholder": False, "hooks": {}, "manual_only": True})
    hints = []
    for name in [item for item in files if re.fullmatch(r"README(\.[a-zA-Z]+)?", item)][:2]:
        text = (read(name) or b"").decode("utf-8", "replace")
        for match in README_HINT.finditer(text):
            hint = match.group(0).strip().rstrip(".,;:")
            if hint not in hints:
                hints.append(hint)
    config = _config_state(root, git_state, inputs)
    tools = {name: _tool(name) for name in _needed_tools(languages, package)}
    return {"workspace": str(workspace), "root": str(root), "git": git_state,
            "files_count": len(files), "languages": languages, "declared_tests": declared,
            "python": {"tests": python_tests[:MAX_LISTED], "test_count": len(python_tests),
                       "pytest_config": pytest_config,
                       "tests_package": "tests/__init__.py" in files},
            "package": package, "lockfiles": [name for name in
                                              ("package-lock.json", "yarn.lock",
                                               "pnpm-lock.yaml") if name in files],
            "node_modules_tracked": any(item.startswith("node_modules/") for item in files),
            "unsupported": unsupported, "readme_hints": hints[:5], "config": config,
            "tools": tools, "inputs": inputs}


def _needed_tools(languages: list[dict[str, Any]], package: dict[str, Any] | None) -> list[str]:
    python = any(item["name"] == "Python" for item in languages)
    node = ["node", "npm"] if package is not None else []
    return ["git", *(["python3"] if python else []), *node]


def validate_config_bytes(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    """Le même analyseur que les runs (`potato.parse_project_verification`), sans copie :
    /setup ne peut pas juger valide un fichier qu'un run refuserait."""

    import potato

    try:
        potato.parse_project_verification(data, CONFIG_PATH)
    except SystemExit as error:
        return None, str(error.code)
    raw = json.loads(data)
    if not any(item.get("required", True) for item in raw["recipes"]):
        return None, "aucune recette obligatoire (required)"
    return raw, None


def _committed_config(root: Path) -> bytes | None:
    """Contenu de la configuration au commit HEAD (octets exacts), ou None."""

    import subprocess

    result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "show",
                             f"HEAD:{CONFIG_PATH}"], capture_output=True, env=history._env())
    return result.stdout if result.returncode == 0 else None


def read_config(path: Path) -> tuple[bytes | None, str | None]:
    """La configuration telle que les runs la lisent : (octets, None), (None, None) si
    absente, (None, raison) si présente mais inutilisable.

    Pas de limite de taille (`potato.load_project_verification` n'en a pas) : un fichier
    valide ne doit jamais paraître « absent » ici et « valide » pour un run. Un lien
    symbolique ou un fichier spécial est présent mais refusé : jamais pris pour une
    absence, qui ferait proposer puis écrire une autre configuration.
    """

    if path.is_symlink():
        return None, "lien symbolique : les runs n'acceptent que le fichier commité tel quel"
    if not path.exists():
        return None, None
    if not path.is_file():
        return None, "n'est pas un fichier ordinaire"
    try:
        return path.read_bytes(), None
    except OSError as error:
        return None, f"illisible ({type(error).__name__})"


def _config_state(root: Path, git_state: dict[str, Any], inputs: dict[str, Any]
                  ) -> dict[str, Any]:
    data, unusable = read_config(root / CONFIG_PATH)
    inputs[CONFIG_PATH] = _sha(data) if data is not None else unusable
    state: dict[str, Any] = {"path": CONFIG_PATH, "present": data is not None or bool(unusable),
                             "sha256": _sha(data) if data is not None else None,
                             "text": data.decode("utf-8", "replace") if data is not None else None}
    committed = _committed_config(root) if git_state["head"] else None
    if unusable:
        state.update(status="invalid", error=unusable, raw=None, unusable=True,
                     at_head="absent" if committed is None else "differs")
        return state
    if data is None:
        state["status"] = "absent"
        state["at_head"] = "absent" if committed is None else "deleted_locally"
        return state
    raw, error = validate_config_bytes(data)
    state.update(status="valid" if raw is not None else "invalid", error=error, raw=raw,
                 at_head=("absent" if committed is None else
                          "same" if committed == data else "differs"))
    return state


# --- Proposition ------------------------------------------------------------------

class SetupInputError(ValueError):
    """Commande saisie illisible ou dangereuse à exécuter telle quelle."""


def parse_command(text: str) -> list[str]:
    try:
        words = shlex.split(text)
    except ValueError as error:
        raise SetupInputError(f"commande illisible ({error})") from None
    if not words:
        raise SetupInputError("commande vide")
    operators = [word for word in words if word in SHELL_TOKENS]
    if operators:
        raise SetupInputError(
            f"« {' '.join(operators)} » est un opérateur de shell : la recette est exécutée "
            "sans shell. Mets ces étapes dans un script versionné du dépôt, puis donne "
            "la commande qui le lance (ex. --command \"sh scripts/check.sh\").")
    return words


def detect_recipes(diagnosis: dict[str, Any]) -> list[Recipe]:
    """Recettes proposées par détection ; jamais depuis un README."""

    recipes: list[Recipe] = []
    python = diagnosis["python"]
    if python["pytest_config"]:
        recipes.append(Recipe("python-tests", ["python3", "-m", "pytest", "-q"], "inferred",
                              "configuration pytest : " + ", ".join(python["pytest_config"])))
    elif python["test_count"]:
        folders = {item.split("/")[0] if "/" in item else "." for item in python["tests"]}
        start = next(iter(folders)) if len(folders) == 1 else "."
        command = ["python3", "-m", "unittest", "discover", "-s", start]
        if start != "." and python["tests_package"] and start == "tests":
            command += ["-t", "."]
        recipes.append(Recipe("python-tests", command, "inferred",
                              f"{python['test_count']} fichier(s) de test Python "
                              f"({', '.join(python['tests'][:3])}…)"))
    for item in diagnosis["declared_tests"]:
        if item.get("manual_only") or item["placeholder"] \
                or item["source"] != "package.json scripts.test":
            continue
        manager = ("pnpm" if "pnpm-lock.yaml" in diagnosis["lockfiles"] else
                   "yarn" if "yarn.lock" in diagnosis["lockfiles"] else "npm")
        hooks = item["hooks"]
        runs = ([f"pretest : {hooks['pretest']}"] if "pretest" in hooks else []) \
            + [f"test : {item['command']}"] \
            + ([f"posttest : {hooks['posttest']}"] if "posttest" in hooks else [])
        recipes.append(Recipe(f"{manager}-test", [manager, "test"], "declared",
                              f"package.json scripts.test : {item['command']}", runs_also=runs))
    return recipes


def dump_config(config: dict[str, Any]) -> str:
    """JSON lisible : une recette par ligne, les autres clés indentées normalement."""

    lines = ["{"]
    keys = list(config)
    for position, key in enumerate(keys):
        comma = "," if position < len(keys) - 1 else ""
        if key == "recipes":
            lines.append('  "recipes": [')
            recipes = config["recipes"]
            for index, recipe in enumerate(recipes):
                tail = "," if index < len(recipes) - 1 else ""
                lines.append("    " + json.dumps(recipe, ensure_ascii=False) + tail)
            lines.append("  ]" + comma)
        else:
            value = json.dumps(config[key], ensure_ascii=False, indent=2).replace("\n", "\n  ")
            lines.append(f"  {json.dumps(key)}: {value}{comma}")
    return "\n".join(lines + ["}"]) + "\n"


def _unique_id(wanted: str, taken: set[str]) -> str:
    candidate, index = wanted, 2
    while candidate in taken:
        candidate, index = f"{wanted}-{index}", index + 1
    taken.add(candidate)
    return candidate


def propose(diagnosis: dict[str, Any], commands: Sequence[str] = ()) -> dict[str, Any]:
    """Proposition concrète, figée par une signature ; rien n'est exécuté ni écrit."""

    config = diagnosis["config"]
    explicit = [parse_command(text) for text in commands]
    existing = config.get("raw") if config["status"] == "valid" else None
    taken = {item["id"] for item in (existing or {}).get("recipes", [])}
    recipes: list[Recipe] = []
    if existing is not None:
        recipes = [Recipe(item["id"], list(item["command"]), "existing", CONFIG_PATH)
                   for item in existing["recipes"]]
    added: list[Recipe] = []
    if explicit:
        known = {tuple(item.command) for item in recipes}
        for index, words in enumerate(explicit, 1):
            if tuple(words) not in known:
                added.append(Recipe(_unique_id("custom" if len(explicit) == 1 else
                                               f"custom-{index}", taken), words, "explicit",
                                    "saisie explicite"))
    elif existing is None:
        for item in detect_recipes(diagnosis):
            item.id = _unique_id(item.id, taken)
            added.append(item)
    recipes += added
    content = None
    config_recipes = list((existing or {}).get("recipes", []))
    if added:
        base = dict(existing) if existing is not None else {"version": CONFIG_VERSION}
        base["recipes"] = [*(existing or {}).get("recipes", []),
                           *(item.as_config() for item in added)]
        if existing is None:
            base = {"version": CONFIG_VERSION, "recipes": base["recipes"]}
        content = dump_config(base)
        config_recipes = list(base["recipes"])
    old = config.get("text")
    diff = list(difflib.unified_diff(
        (old or "").splitlines(), (content or "").splitlines(),
        fromfile=f"a/{CONFIG_PATH}" if old is not None else "/dev/null",
        tofile=f"b/{CONFIG_PATH}", lineterm="")) if content is not None else []
    if not recipes:
        status = "needs_input"
    elif content is None:
        status = "keep_existing"
    elif config["status"] == "invalid":
        status = "replace_invalid"
    elif existing is not None:
        status = "extend_existing"
    else:
        status = "create"
    # Une recette confinée en VM n'est pas exécutable par /setup (seulement par un run).
    # Même lecture que verify.py ; une isolation inconnue n'est jamais exécutée par /setup.
    in_vm = [item["id"] for item in (existing or {}).get("recipes", [])
             if _isolation(item) != "seatbelt"]
    proposal = {
        "status": status, "recipes": [dict(vars(item)) for item in recipes],
        "added": [item.id for item in added], "content": content, "diff": diff,
        # Recettes telles qu'elles seront jugées (attente, sortie requise…), au mot près.
        "config_recipes": config_recipes,
        "path": CONFIG_PATH, "cwd": "racine du dépôt (copie du commit HEAD)",
        "head": diagnosis["git"]["head"], "timeout_seconds": DEFAULT_TIMEOUT,
        "vm_recipes": in_vm,
        "prerequisites": _prerequisites(diagnosis, recipes),
        "limits": _limits(diagnosis, recipes),
        "commands": list(commands),
    }
    proposal["signature"] = signature(diagnosis, proposal)
    return proposal


def _isolation(recipe: dict[str, Any]) -> str:
    from verification_vm import VMBackendError, recipe_isolation

    try:
        return recipe_isolation(recipe)
    except VMBackendError:
        return "unknown"


def _prerequisites(diagnosis: dict[str, Any], recipes: list[Recipe]) -> list[str]:
    found = []
    for name in sorted({item.command[0] for item in recipes}):
        tool = diagnosis["tools"].get(name) or _tool(name)
        if not tool["path"]:
            found.append(f"{name} : introuvable dans le PATH — la recette ne pourra pas "
                         "démarrer. Installe-le toi-même ; Polvito n'installe rien.")
        elif not tool["visible"]:
            found.append(f"{name} : {tool['path']} est sous /Users : lisible dans le "
                         "confinement seulement si ce runtime est approuvé (potato "
                         f"verification-runtime approve {tool['path']}) ; sinon la recette "
                         "échouera. Rien n'est approuvé d'office.")
        else:
            found.append(f"{name} : {tool['path']} (visible dans le confinement)")
    if any(item.command[:3] == ["python3", "-m", "pytest"] for item in recipes):
        found.append("module pytest importable par ce python3 (non contrôlé avant "
                     "exécution : rien n'est lancé pendant le diagnostic)")
    package = diagnosis.get("package") or {}
    if any(item.command[0] in {"npm", "yarn", "pnpm"} for item in recipes) and (
            package.get("dependencies") or package.get("devDependencies")) \
            and not diagnosis["node_modules_tracked"]:
        found.append("dépendances npm : node_modules n'est pas versionné, il n'existera pas "
                     "dans la copie vérifiée ; si les tests en ont besoin, la recette échouera "
                     "(aucune installation automatique, réseau coupé)")
    return found


def _limits(diagnosis: dict[str, Any], recipes: list[Recipe]) -> list[str]:
    limits = ["Exécuté sur une copie du commit HEAD : tes modifications non commitées et "
              "les fichiers de secrets (.env…) n'y sont pas.",
              "Confinement de verify.py : réseau coupé, HOME temporaire, aucune lecture de "
              "/Users hors du dossier vérifié et des runtimes approuvés.",
              f"Délai : {DEFAULT_TIMEOUT} s par recette (valeur de verify.py, non réglable "
              "dans le fichier)."]
    if any(item.runs_also for item in recipes):
        limits.append("Les scripts associés (pretest, posttest) sont du code du dépôt : ils "
                      "s'exécutent avec la recette, dans le même confinement.")
    return limits


def signature(diagnosis: dict[str, Any], proposal: dict[str, Any]) -> str:
    """Empreinte de ce qui a été montré : un changement entre-temps l'invalide."""

    payload = {"head": diagnosis["git"]["head"],
               "tracked_changes": sorted(diagnosis["git"]["tracked_changes"]),
               "inputs": diagnosis["inputs"], "config": diagnosis["config"].get("sha256"),
               "recipes": [(item["id"], item["command"]) for item in proposal["recipes"]],
               "content": proposal["content"]}
    data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    return _sha(data)[:16]


def changed_between(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Ce qui a bougé depuis la proposition montrée (noms lisibles)."""

    if not old:
        return ["proposition introuvable"]
    found = []
    if old.get("head") != new["git"]["head"]:
        found.append(f"HEAD {str(old.get('head'))[:12]} → {str(new['git']['head'])[:12]}")
    if old.get("config") != new["config"].get("sha256"):
        found.append(CONFIG_PATH)
    for path, digest in new["inputs"].items():
        if (old.get("inputs") or {}).get(path) != digest:
            found.append(path)
    if sorted(old.get("tracked_changes") or []) != sorted(new["git"]["tracked_changes"]):
        found.append("modifications locales suivies")
    return found or ["recettes proposées"]


def snapshot(diagnosis: dict[str, Any]) -> dict[str, Any]:
    """Ce qu'il faut garder de la proposition pour expliquer un écart à la confirmation."""

    return {"head": diagnosis["git"]["head"], "config": diagnosis["config"].get("sha256"),
            "inputs": dict(diagnosis["inputs"]),
            "tracked_changes": list(diagnosis["git"]["tracked_changes"])}
