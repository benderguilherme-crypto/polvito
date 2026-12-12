"""/blast-radius : conséquences possibles d'une modification envisagée, lues au HEAD.

Analyse statique, sans modèle et sans écriture. Elle sépare :
- les liens observés : imports résolus vers un fichier suivi (Python, JS/TS), et
  références au symbole dans un fichier qui importe sa définition ;
- les conséquences probables : consommateurs indirects (deuxième saut), mentions
  du nom sans import (chaînes, configuration, documentation), fichiers aux imports
  dynamiques non résolus.

La couverture est déclarée : seuls Python et JS/TS sont résolus ; les autres
langages ne sont vus qu'à travers le texte ; les dépendances dynamiques, la
réflexion et les formats d'échange ne sont pas suivis.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

import project_history as history

PY_IMPORT = re.compile(r"^\s*(?:from\s+(\.*[\w.]*)\s+import\s+([\w*, ()]+)|import\s+([\w., ]+))")
JS_IMPORT = re.compile(r"""(?:import\s[^'"]*?from\s*|import\s*\(\s*|require\s*\(\s*|import\s+)['"]([^'"]+)['"]""")
DYNAMIC = re.compile(r"importlib\.import_module|__import__\(|require\(\s*[^'\"\s)]|import\(\s*[^'\"\s)]"
                     r"|getattr\(\s*\w+\s*,\s*[^'\"]")
JS_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
TEST_HINT = re.compile(r"(^|/)(tests?|spec|__tests__)/|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$")
MAX_LIST = 12


def is_test(path: str) -> bool:
    return bool(TEST_HINT.search(path))


def _python_module(path: str) -> str | None:
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return None
    parts = list(pure.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def _resolve_python(name: str, importer: str, modules: dict[str, str]) -> list[str]:
    """Module importé -> fichiers suivis ; un import relatif part du paquet de l'importeur."""

    if name.startswith("."):
        dots = len(name) - len(name.lstrip("."))
        package = list(PurePosixPath(importer).parent.parts)
        package = package[: len(package) - (dots - 1)] if dots > 1 else package
        name = ".".join([*package, name.lstrip(".")]).strip(".")
    found = []
    candidate = name
    while candidate:
        # Les dépôts plats (scripts à la racine) importent par nom court : même règle.
        for key in (candidate, candidate.split(".")[-1] if "." not in candidate else None):
            if key and key in modules and modules[key] not in found:
                found.append(modules[key])
        if found:
            break
        candidate = candidate.rpartition(".")[0]
    return found


def _resolve_js(spec: str, importer: str, files: set[str]) -> list[str]:
    if not spec.startswith("."):
        return []
    base = PurePosixPath(importer).parent / spec
    normal = PurePosixPath(*[part for part in _normalize(base.parts)])
    raw = str(normal)
    for candidate in (raw, *(raw + suffix for suffix in JS_SUFFIXES),
                      *(f"{raw}/index{suffix}" for suffix in JS_SUFFIXES)):
        if candidate in files:
            return [candidate]
    return []


def _normalize(parts: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for part in parts:
        if part == "..":
            if out:
                out.pop()
        elif part not in (".", ""):
            out.append(part)
    return out


def import_graph(workspace: Path | str, revision: str) -> dict[str, Any]:
    """Arêtes importeur -> importé résolues au HEAD, et fichiers aux imports dynamiques."""

    files = history.tracked(workspace, revision)
    fileset = set(files)
    modules: dict[str, str] = {}
    for path in files:
        module = _python_module(path)
        if module:
            modules.setdefault(module, path)
            modules.setdefault(module.split(".")[-1], path)
    edges: dict[str, set[str]] = {}
    raw = history.git(workspace, "grep", "-n", "-I", "-E", "-e",
                      r"^[[:space:]]*(from[[:space:]]+[^[:space:]]+[[:space:]]+import"
                      r"|import[[:space:]])", revision, "--", "*.py", check=False)
    for hit in history._grep_hits(raw, revision):
        match = PY_IMPORT.match(hit["text"])
        if not match:
            continue
        names = [match.group(1)] if match.group(1) is not None else \
            [item.strip().split(" ")[0] for item in (match.group(3) or "").split(",")]
        if match.group(1) is not None and set(match.group(1)) == {"."}:
            # `from . import x` : chaque nom importé est un module du paquet.
            names = [match.group(1) + item.strip(" ()").split(" ")[0]
                     for item in (match.group(2) or "").split(",") if item.strip(" ()")]
        for name in names:
            for target in _resolve_python(name, hit["path"], modules):
                if target != hit["path"]:
                    edges.setdefault(hit["path"], set()).add(target)
    raw = history.git(workspace, "grep", "-n", "-I", "-E", "-e", r"(import|require)", revision, "--",
                      *(f"*{suffix}" for suffix in JS_SUFFIXES), check=False)
    for hit in history._grep_hits(raw, revision):
        for spec in JS_IMPORT.findall(hit["text"]):
            for target in _resolve_js(spec, hit["path"], fileset):
                edges.setdefault(hit["path"], set()).add(target)
    raw = history.git(workspace, "grep", "-n", "-I", "-E", "-e",
                      r"importlib|__import__|require\(|import\(|getattr\(", revision,
                      "--", check=False)
    dynamic = sorted({hit["path"] for hit in history._grep_hits(raw, revision)
                      if DYNAMIC.search(hit["text"])})
    return {"files": files, "edges": edges, "dynamic": dynamic}


def analyze(workspace: Path | str, change: str, *, pinned: history.Pin | None = None
            ) -> dict[str, Any]:
    pinned = pinned or history.pin(workspace)
    root, head = pinned.workspace, pinned.head
    found = history.anchors(root, head, change)
    graph = import_graph(root, head)
    edges = graph["edges"]
    reverse: dict[str, set[str]] = {}
    for importer, targets in edges.items():
        for target in targets:
            reverse.setdefault(target, set()).add(importer)
    targets = list(found["paths"])
    direct = sorted({consumer for target in targets for consumer in reverse.get(target, ())}
                    - set(targets))
    second = sorted({consumer for item in direct for consumer in reverse.get(item, ())}
                    - set(direct) - set(targets))
    dependencies = sorted({dep for target in targets for dep in edges.get(target, ())})
    observed_refs: list[dict[str, Any]] = []
    textual: list[dict[str, Any]] = []
    linked = set(targets) | set(direct)
    for symbol in found["symbols"]:
        for hit in history.references(root, head, symbol):
            if hit["path"] in targets and any(
                    line["path"] == hit["path"] and line["line"] == hit["line"]
                    for line in found["lines"]):
                continue  # la définition elle-même
            item = {**hit, "symbol": symbol}
            (observed_refs if hit["path"] in linked else textual).append(item)
    stems = {PurePosixPath(path).stem for path in targets}
    mentions = []
    for stem in sorted(stems):
        if len(stem) < 3:
            continue
        for hit in history.references(root, head, stem, limit=80):
            if hit["path"] not in linked and hit["path"] not in {item["path"] for item in mentions}:
                mentions.append({**hit, "name": stem})
    tests_observed = sorted({path for path in direct if is_test(path)}
                            | {item["path"] for item in observed_refs if is_test(item["path"])})
    tests_probable = sorted(({path for path in second if is_test(path)}
                             | {item["path"] for item in textual + mentions
                                if is_test(item["path"])}) - set(tests_observed))
    languages = sorted({PurePosixPath(path).suffix for path in targets} - {".py", *JS_SUFFIXES})
    limits = [
        "analyse statique au HEAD : imports Python et JS/TS résolus ; autres langages vus "
        "seulement par le texte",
        "dépendances dynamiques, réflexion, formats d'échange (JSON, base, réseau) non suivis",
    ]
    if languages:
        limits.append("fichiers visés hors Python/JS (" + ", ".join(languages)
                      + ") : seuls les liens textuels sont listés")
    if pinned.dirty:
        limits.append("modifications non commitées non prises en compte")
    if not targets:
        limits.append("aucun fichier ni symbole de la modification trouvé au HEAD : rien "
                      "n'est analysé, nomme le fichier ou la fonction visés")
    dynamic = [path for path in graph["dynamic"] if path not in targets][:MAX_LIST]
    return {"pin": pinned.as_dict(), "change": history.clean(change, 400), "anchors": found,
            "observed": {"files": targets, "dependencies": dependencies, "consumers": direct,
                         "references": observed_refs[:MAX_LIST * 2], "tests": tests_observed},
            "probable": {"indirect_consumers": second[:MAX_LIST],
                         "textual_references": textual[:MAX_LIST],
                         "name_mentions": mentions[:MAX_LIST], "tests": tests_probable[:MAX_LIST],
                         "dynamic_imports": dynamic},
            "limits": limits}


def render(result: dict[str, Any]) -> list[str]:
    observed, probable = result["observed"], result["probable"]
    revision = result["pin"]["revision"][:12]
    lines = [f"Impact possible de : « {result['change'][:160]} » (HEAD {revision}, sans modèle)."]
    if not observed["files"]:
        lines += [f"Limite : {item}." for item in result["limits"]]
        return lines
    lines.append("Liens observés dans le code :")
    lines.append("  Fichiers directement concernés : " + ", ".join(observed["files"]) + ".")
    for anchor in result["anchors"]["lines"][:4]:
        lines.append(f"  Définition : {anchor['path']}:{anchor['line']} — {anchor['text'][:100]}")
    if observed["dependencies"]:
        lines.append("  Dépendances (importées par ces fichiers) : "
                     + ", ".join(observed["dependencies"][:MAX_LIST]) + ".")
    lines.append("  Consommateurs (importent ces fichiers) : "
                 + (", ".join(observed["consumers"][:MAX_LIST]) or "aucun import repéré") + ".")
    for item in observed["references"][:8]:
        lines.append(f"  Utilise {item['symbol']} : {item['path']}:{item['line']} — "
                     f"{item['text'][:90]}")
    lines.append("  Tests reliés : " + (", ".join(observed["tests"]) or "aucun test n'importe "
                                         "ces fichiers") + ".")
    lines.append("Conséquences seulement probables (à vérifier) :")
    shown = False
    if probable["indirect_consumers"]:
        lines.append("  Consommateurs indirects (2e saut) : "
                     + ", ".join(probable["indirect_consumers"]) + ".")
        shown = True
    for item in probable["textual_references"][:5]:
        lines.append(f"  Même nom sans import repéré : {item['path']}:{item['line']} — "
                     f"{item['text'][:80]}")
        shown = True
    for item in probable["name_mentions"][:5]:
        lines.append(f"  Mention de « {item['name']} » : {item['path']}:{item['line']}")
        shown = True
    if probable["tests"]:
        lines.append("  Tests peut-être concernés : " + ", ".join(probable["tests"]) + ".")
        shown = True
    if probable["dynamic_imports"]:
        lines.append("  Imports dynamiques non résolus : " + ", ".join(probable["dynamic_imports"])
                     + ".")
        shown = True
    if not shown:
        lines.append("  Aucune.")
    lines += [f"Limite : {item}." for item in result["limits"]]
    return lines


def entry_chain(edges: dict[str, set[str]], target: str) -> list[str]:
    """Plus courte chaîne d'imports d'un fichier jamais importé jusqu'à ``target``.

    Un fichier de test n'est retenu comme point d'entrée qu'à défaut d'un autre."""

    reverse: dict[str, set[str]] = {}
    for importer, targets in edges.items():
        for item in targets:
            reverse.setdefault(item, set()).add(importer)
    paths = {target: [target]}
    queue, roots = [target], []
    while queue:
        current = queue.pop(0)
        importers = sorted(reverse.get(current, ()))
        if not importers and current != target:
            roots.append(current)
        for importer in importers:
            if importer not in paths and len(paths[current]) < 8:
                paths[importer] = [*paths[current], importer]
                queue.append(importer)
    chosen = next((root for root in roots if not is_test(root)),
                  roots[0] if roots else target)
    return list(reversed(paths[chosen]))
