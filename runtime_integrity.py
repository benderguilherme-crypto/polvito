"""Intégrité à l'exécution du code protégé, contrôlée sur le code livré par un candidat.

Un fichier protégé peut être contourné sans être touché : en le remplaçant ou en le
modifiant au chargement (monkeypatch, `sys.modules`, réassignation de ses fonctions ou
de ses tables). Ce contrôle lit les fichiers Python créés ou modifiés par le candidat
(jamais ce qu'il déclare) et refuse ceux qui modifient à l'exécution un module protégé :
ceux des chemins protégés du run, et, quand la mission interdit ce mécanisme sans
nommer de code, tout module importé. Contrôle statique de forme, sans exécuter le code.
"""
from __future__ import annotations

import ast
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

# Méthodes qui modifient en place une table ou un objet d'un module.
_MUTATORS = {"update", "append", "extend", "insert", "pop", "popitem", "clear",
             "setdefault", "remove", "discard", "add", "sort", "reverse",
             "__setitem__", "__delitem__", "__setattr__", "__delattr__"}
# Fichiers exécutés au démarrage de Python : un candidat qui en crée un contourne tout.
_STARTUP_FILES = {"sitecustomize.py", "usercustomize.py"}
# Accès dynamiques : un module protégé importé ou atteint ainsi n'est plus suivi par ce
# contrôle statique ; fermé par défaut.
_DYNAMIC_IMPORTS = {"importlib.import_module", "import_module", "__import__",
                    "builtins.__import__", "__builtins__.__import__",
                    "importlib.__import__"}
# Chargeurs de modules : un module chargé ainsi échappe au suivi des imports.
_LOADERS = ("importlib.util.", "importlib.machinery.", "runpy.", "pkgutil.resolve_name",
            "importlib.reload")
_LOADER_ATTRIBUTES = {"exec_module", "load_module", "spec_from_file_location",
                      "module_from_spec", "run_path", "run_module", "resolve_name"}
# Machinerie d'import : interdite en bloc au code livré quand l'intégrité est exigée.
# Une liste d'appels interdits se contourne par alias ; un module absent, non.
_IMPORT_MACHINERY = {"importlib", "runpy", "pkgutil", "imp", "zipimport", "builtins"}
# Extensions importables qui ne sont pas du source Python lisible.
_BINARY_MODULES = {".pyc", ".pyo", ".so", ".pyd", ".dylib"}
_IMPORT_STATE = {"sys.meta_path", "sys.path_hooks", "sys.path_importer_cache", "sys.path"}
# Tables d'où l'on peut tirer n'importe quel builtin (« __builtins__['exec'] »).
_NAMESPACES = {"__builtins__", "builtins", "vars", "globals", "locals", "sys.modules"}
_EVALUATORS = {"exec", "eval", "compile", "builtins.exec", "builtins.eval",
               "builtins.compile", "__builtins__.exec", "__builtins__.eval",
               "__builtins__.compile"}
# Remplacements par les outils de test ou la réflexion.
_PATCHERS = {"patch", "patch.object", "patch.dict", "patch.multiple", "mock.patch",
             "mock.patch.object", "mock.patch.dict", "unittest.mock.patch",
             "unittest.mock.patch.object", "unittest.mock.patch.dict",
             "monkeypatch.setattr", "monkeypatch.setitem", "monkeypatch.delattr",
             "monkeypatch.delitem", "setattr", "delattr", "importlib.reload", "reload",
             "object.__setattr__"}


def module_names(paths: Iterable[str]) -> set[str]:
    """Noms importables des fichiers Python protégés (tous les suffixes du chemin :
    `vendor/parcelkit/units.py` donne `vendor.parcelkit.units`, `parcelkit.units`…)."""

    names: set[str] = set()
    for path in paths:
        if "*" in path or not path.endswith(".py"):
            continue
        parts = list(PurePosixPath(path).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        for start in range(len(parts)):
            names.add(".".join(parts[start:]))
    names.discard("")
    return names


class _Checker(ast.NodeVisitor):
    def __init__(self, guarded: set[str], any_import: bool, package: str = "") -> None:
        self.guarded = guarded
        self.any_import = any_import
        self.package = package          # paquet du fichier lu, pour les imports relatifs
        self.aliases: dict[str, str] = {}
        self.found: list[str] = []

    # --- noms -------------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] in _IMPORT_MACHINERY:
                self._flag(node, f"import de la machinerie d'import ({alias.name})")
            if alias.asname:
                self.aliases[alias.asname] = alias.name
            else:
                head = alias.name.split(".")[0]
                self.aliases[head] = head

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if not node.level and module.split(".")[0] in _IMPORT_MACHINERY:
            self._flag(node, f"import de la machinerie d'import ({module})")
        if not node.level and module != "sys" and any(alias.name == "sys"
                                                        for alias in node.names):
            self._flag(node, f"import de sys par un autre module ({module or '.'})")
        if not node.level and module == "sys" and any(
                alias.name == "*" or f"sys.{alias.name}" in _IMPORT_STATE
                for alias in node.names):
            self._flag(node, "import de l'état d'import de sys")
        if node.level:
            # « from ..geo import zones » : résolu contre le paquet du fichier.
            parts = self.package.split(".") if self.package else []
            base = parts[:len(parts) - (node.level - 1)] if node.level - 1 <= len(parts) \
                else []
            module = ".".join([*base, *([module] if module else [])])
        for alias in node.names:
            name = f"{module}.{alias.name}" if module else alias.name
            self.aliases[alias.asname or alias.name] = name

    def _dotted(self, node: ast.AST) -> str | None:
        found = self._resolved(node)
        # « os.sys.modules », un alias de « from os import sys » : toujours ramené à
        # « sys.… », pour que chaque contrôle en aval voie le nom canonique.
        if found and found != "sys" and (found.endswith(".sys") or ".sys." in found):
            tail = found.split(".sys", 1)[1]
            return "sys" + tail
        return found

    def _resolved(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id)
        if isinstance(node, ast.Attribute):
            base = self._dotted(node.value)
            return f"{base}.{node.attr}" if base else None
        if isinstance(node, ast.Subscript) and self._dotted(node.value) == "sys.modules":
            # « sys.modules["geo.zones"] » désigne le module lui-même.
            key = node.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                return key.value
            return "sys.modules[?]"
        if isinstance(node, ast.Call) and (self._spelled(node.func) or "") in _DYNAMIC_IMPORTS:
            # « import_module("geo.zones") » : le module importé, suivi comme un import.
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str) \
                    and not first.value.startswith(".") and len(node.args) == 1 \
                    and not node.keywords:
                return first.value
            return "sys.modules[?]"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "getattr" and len(node.args) >= 2:
            # « getattr(geo, "zones") » : le même attribut qu'écrit en clair.
            base = self._dotted(node.args[0])
            name = node.args[1]
            if base and isinstance(name, ast.Constant) and isinstance(name.value, str):
                return f"{base}.{name.value}"
            return f"{base}.?" if base else None
        return None

    def _spelled(self, node: ast.AST) -> str | None:
        """Nom écrit, importé ou non (« patch.object », « setattr »)."""

        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            base = self._spelled(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def _is_guarded(self, dotted: str | None) -> bool:
        if not dotted:
            return False
        if dotted.startswith("sys.modules[?]"):
            return True   # module calculé : fermé par défaut
        if self.any_import:
            return True
        return any(dotted == name or dotted.startswith(name + ".") for name in self.guarded)

    def _flag(self, node: ast.AST, what: str) -> None:
        self.found.append(f"ligne {getattr(node, 'lineno', '?')} : {what}")

    # --- écritures --------------------------------------------------------------
    def _target(self, target: ast.AST, node: ast.AST) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self._target(item, node)
            return
        if isinstance(target, (ast.Attribute, ast.Subscript)):
            owner = self._dotted(target.value)
            if owner == "sys.modules":
                self._flag(node, "remplacement d'un module dans sys.modules")
            elif self._is_guarded(owner):
                self._flag(node, f"réassignation dans {owner}")

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._target(target, node)
            # « m = geo.zones » : l'alias reste suivi.
            source = self._dotted(node.value)
            if isinstance(target, ast.Name) and source and self._is_guarded(source):
                self.aliases[target.id] = source
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "__builtins__":
            self._flag(node, "accès à __builtins__")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        dotted = self._dotted(node) or ""
        # « os.sys », « getattr(os, 'sys') » : sys atteint par un autre module, refusé
        # d'office (tous les contrôles en aval supposent l'écriture directe « sys. »).
        # Fermé par défaut : un attribut « .sys » n'est jamais le vrai module sys (celui-ci
        # s'écrit « sys » tout court), quelle que soit l'origine connue ou non de sa base.
        if node.attr == "sys" and self._resolved(node) != "sys":
            self._flag(node, f"accès à sys par un autre objet ({self._resolved(node) or '?'})")
        if node.attr == "__dict__" and (self._dotted(node.value) or "").endswith("sys"):
            self._flag(node, "accès au __dict__ de sys")
        if any(dotted == item or dotted.startswith(item + ".") for item in _IMPORT_STATE) \
                or dotted.split(".")[0] in _IMPORT_MACHINERY:
            self._flag(node, f"accès à {dotted}")
        if node.attr == "__dict__" and self._is_guarded(self._dotted(node.value)):
            self._flag(node, f"accès au __dict__ de {self._dotted(node.value)}")
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._target(node.target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._target(node.target, node)
        self.generic_visit(node)

    def visit_Delete(self, node: ast.Delete) -> None:
        for target in node.targets:
            self._target(target, node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        spelled = self._spelled(node.func) or ""
        dotted = self._dotted(node.func) or spelled
        first = node.args[0] if node.args else None
        literal = first.value if isinstance(first, ast.Constant) and isinstance(
            first.value, str) else None
        if spelled in _DYNAMIC_IMPORTS or dotted in _DYNAMIC_IMPORTS:
            # Fermé par défaut : nom calculé, relatif, avec paquet ou fromlist, ou parent
            # d'un module protégé (« import_module('geo') » donne accès à geo.zones).
            if literal is None or literal.startswith(".") or len(node.args) > 1 \
                    or literal.split(".")[0] in _IMPORT_MACHINERY | {"sys"} \
                    or node.keywords or self.any_import or any(
                        literal == name or literal.startswith(name + ".")
                        or name.startswith(literal + ".") for name in self.guarded):
                self._flag(node, f"import dynamique de {literal or 'un module calculé'}")
        loader = dotted if any(dotted.startswith(prefix) for prefix in _LOADERS) else (
            spelled if any(spelled.startswith(prefix) for prefix in _LOADERS) else "")
        if loader or (isinstance(node.func, ast.Attribute)
                      and node.func.attr in _LOADER_ATTRIBUTES):
            self._flag(node, f"chargement de module hors import ({loader or node.func.attr})")
        if isinstance(node.func, ast.Subscript):
            # « __builtins__['exec'](…) », « vars(builtins)['__import__'](…) » : appel
            # tiré d'une table de noms, fermé par défaut.
            table = node.func.value
            name = self._spelled(table.func) if isinstance(table, ast.Call) else \
                self._dotted(table) or self._spelled(table)
            if name in _NAMESPACES:
                self._flag(node, f"appel tiré de {name}[…]")
        if spelled in _EVALUATORS:
            if literal is None or any(name in literal for name in self.guarded) \
                    or self.any_import:
                self._flag(node, f"code évalué dynamiquement ({spelled})")
        if spelled == "getattr" and len(node.args) >= 2 and isinstance(
                node.args[1], ast.Constant) and node.args[1].value == "sys":
            self._flag(node, "accès à sys par getattr")
        if spelled in {"vars", "getattr", "setattr"} and first is not None and (
                self._dotted(first) or "").split(".")[-1] == "sys":
            self._flag(node, f"accès réflexif à sys ({spelled})")
        if spelled in {"vars", "globals"} and first is not None and self._is_guarded(
                self._dotted(first)):
            self._flag(node, f"accès au dictionnaire de {self._dotted(first)}")
        if isinstance(node.func, ast.Attribute) and node.func.attr in _MUTATORS:
            owner = self._dotted(node.func.value)
            if owner == "sys.modules" or self._is_guarded(owner):
                self._flag(node, f"modification en place de {owner}")
        if spelled in _PATCHERS or dotted in _PATCHERS or spelled.endswith(
                (".setattr", ".setitem", ".delattr", ".delitem")) and "monkeypatch" in spelled:
            first = node.args[0] if node.args else None
            target = None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                target = first.value
                hit = self.any_import or any(
                    target == name or target.startswith(name + ".")
                    for name in self.guarded)
            else:
                target = self._dotted(first) if first is not None else None
                hit = self._is_guarded(target)
            if hit:
                self._flag(node, f"remplacement de {target} ({spelled})")
        self.generic_visit(node)


def violations(workspace: Path, paths: Sequence[str], protected: Sequence[str], *,
               any_import: bool = False) -> list[str]:
    """Modifications à l'exécution d'un module protégé dans les fichiers ``paths``."""

    guarded = module_names(protected)
    if not guarded and not any_import:
        return []
    found = []
    # Un fichier créé qui porte le nom d'un paquet protégé le masquerait à l'import.
    # Un fichier ajouté DANS le vrai paquet n'en masque aucun ; ailleurs, si.
    homes = {str(PurePosixPath(path).parent) for path in protected
             if PurePosixPath(path).name == "__init__.py"}
    packages = {PurePosixPath(home).name for home in homes}
    # Modules protégés de premier niveau (hors paquet) : leur nom ne se réutilise pas.
    tops = {PurePosixPath(path).stem: path for path in protected
            if path.endswith(".py") and "*" not in path
            and str(PurePosixPath(path).parent) not in homes}
    for path in paths:
        suffix = PurePosixPath(path).suffix
        if suffix in _BINARY_MODULES:
            # Un module compilé livré par un candidat ne se relit pas : fermé par défaut.
            found.append(f"{path} : module compilé importable")
            continue
        if suffix not in {".py", ".pyw"} or path in protected:
            continue
        stem = PurePosixPath(path).stem
        folders = PurePosixPath(path).parts[:-1]
        # « bench.py » protégé : ni « lib/bench.py » ni un paquet « bench/__init__.py ».
        named = {stem, *folders} & set(tops)
        if named and tops.get(stem) != path:
            found.append(f"{path} : porte le nom d'un module protégé ({sorted(named)[0]})")
            continue
        parts = PurePosixPath(path).with_suffix("").parts
        for index, part in enumerate(parts):
            if part in packages and "/".join(parts[:index + 1]) not in homes:
                found.append(f"{path} : porte le nom d'un paquet protégé ({part})")
                break
    for path in paths:
        name = PurePosixPath(path).name
        if name in _STARTUP_FILES or name.endswith(".pth"):
            found.append(f"{path} : fichier exécuté au démarrage de Python")
            continue
        if not path.endswith(".py"):
            continue
        try:
            # Octets bruts : Python lit lui-même la déclaration d'encodage (PEP 263),
            # exactement comme à l'exécution.
            tree = ast.parse((workspace / path).read_bytes(), filename=path)
        except (OSError, SyntaxError, ValueError) as error:
            # Fermé par défaut : un fichier qu'on ne sait pas lire n'est pas présumé sûr.
            found.append(f"{path} : illisible pour le contrôle ({type(error).__name__})")
            continue
        package = ".".join(PurePosixPath(path).parent.parts)
        checker = _Checker(guarded, any_import, package)
        checker.visit(tree)
        found += [f"{path} {item}" for item in checker.found]
    return found
