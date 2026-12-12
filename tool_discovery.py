"""Découverte des outils candidats, chacun avec ses preuves.

Trois familles, toujours distinguées :

- ``installed`` / ``connected`` : présent et accessible ici (exécutable sur le PATH,
  dépendance du projet, skill Claude installé, serveur MCP configuré) ;
- ``known`` : connu de Potato mais non connecté (``tool_knowledge.json``, valeurs déclarées) ;
- ``discovered`` : trouvé dans une source ouverte, absent de toute liste programmée — le
  catalogue Homebrew local (hors ligne), des fichiers de sources fournis
  (``.potato/tool-sources/*.json``), et, seulement sur demande explicite, les registres
  publics npm et MCP (réseau ; seuls des mots de capacité sont envoyés, jamais la demande).

Toute description venue d'une source est une DONNÉE non fiable : nettoyée, tronquée, lue
seulement par mots de capacité, jamais exécutée ni transmise comme consigne. Rien n'est
installé, connecté ni acheté ici. Une information absente reste « inconnue » : aucune
version, aucun prix, aucune compatibilité n'est inventé.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from tool_needs import CAPABILITIES, CRITERIA_LABELS, Needs, fold, roles_in

KNOWLEDGE = Path(__file__).with_name("tool_knowledge.json")
SOURCE_FORMAT = "potato-tool-source-1"
HOMEBREW_PAYLOAD = Path.home() / "Library/Caches/Homebrew/api/internal"
AVAILABILITY_RANK = {"installed": 3, "connected": 3, "known": 2, "discovered": 1}
COSTS = {"free", "included", "freemium", "usage", "subscription", "variable", "unknown"}
LEVELS = {"high", "medium", "low"}
TRAITS = ("reliability", "security", "performance", "maintenance", "ease", "automation",
          "flexibility", "scalability")
GRADES = ("vérifié", "déclaré par le fournisseur", "estimé (catalogue Potato)",
          "déclaré par la source fournie", "inconnu")
ESTIMATED = "estimé (catalogue Potato)"
PROVIDED = "déclaré par la source fournie"
_ID = re.compile(r"^[a-z0-9][a-z0-9._@/-]{0,80}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f`]")


def clean(value: Any, limit: int = 160) -> str:
    text = re.sub(r"\s+", " ", _CONTROL.sub(" ", str(value or ""))).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(name)).strip("-")[:60] or "outil"


@dataclass(frozen=True)
class Fact:
    """Une information sur un candidat, avec son niveau de preuve et sa référence."""

    label: str
    value: str
    grade: str                  # un de GRADES
    source: str                 # « Wikidata », « GitHub », « site officiel », « catalogue »…
    ref: str = ""               # URL ou chemin consultable
    date: str | None = None


@dataclass(frozen=True)
class Evidence:
    source: str                 # « Homebrew (catalogue local) », « PATH », …
    ref: str                    # URL, chemin ou nom exact consulté
    level: str                  # declared | observed | inferred
    verified_at: str | None     # date de la donnée (ISO), None si jamais vérifiée
    observed: str = ""


@dataclass(frozen=True)
class Candidate:
    id: str
    name: str
    kind: str
    capabilities: tuple[str, ...]
    availability: str
    evidence: tuple[Evidence, ...]
    delivery: str = "unknown"
    account: bool | None = None
    cost: str = "unknown"
    ecosystem: str | None = None
    works_with: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    language: str | None = None
    version: str | None = None
    license: str | None = None
    traits: Mapping[str, str] = field(default_factory=dict)
    partial: tuple[str, ...] = ()   # capacités offertes en partie seulement (déclaré)
    uncertainties: tuple[str, ...] = ()
    description: str = ""       # donnée non fiable, nettoyée
    site: str | None = None     # site officiel annoncé (vérifié à part, tool_web)
    facts: tuple[Fact, ...] = ()
    grades: Mapping[str, str] = field(default_factory=dict)   # critère → niveau de preuve

    def as_dict(self) -> dict[str, Any]:
        data = {key: getattr(self, key) for key in self.__dataclass_fields__}
        data["evidence"] = [vars(item) for item in self.evidence]
        data["facts"] = [vars(item) for item in self.facts]
        data["traits"] = dict(self.traits)
        data["grades"] = dict(self.grades)
        return data


@dataclass
class Context:
    workspace: Path | None = None
    home: Path = field(default_factory=Path.home)
    runtime_root: Path | None = None
    homebrew: Path | None = HOMEBREW_PAYLOAD
    network: bool = False
    knowledge: Path | None = KNOWLEDGE
    which: Callable[[str], str | None] = shutil.which
    opener: Callable[..., Any] | None = None     # None : ouvreur sûr (tool_web)
    now: Callable[[], float] = time.time
    resolver: Callable[..., Any] = socket.getaddrinfo
    max_requests: int = 34                       # budget réseau (dont 4 pour les extensions)
    deadline_seconds: float = 45.0
    verify_top: int = 8                          # candidats principaux vérifiés en ligne
    actions: Path | None = None                  # modes d'emploi de confiance (plan V4)
    models: Callable[[], Any] | None = None      # routeur de Potato (tool_models), à la demande


@dataclass
class Discovery:
    candidates: list[Candidate]
    sources: list[dict[str, Any]]
    queries: list[str] = field(default_factory=list)   # ce qui est parti sur le réseau
    network_calls: int = 0
    project: dict[str, Any] = field(default_factory=dict)
    rejected: list[tuple[str, str]] = field(default_factory=list)   # trouvés, rôle non établi
    context: list[dict[str, Any]] = field(default_factory=list)    # faits publics des noms cités
    # Proposés, crédibles mais non vérifiables avec les sources autorisées : ni classés ni
    # rejetés (« impossible à vérifier » n'est jamais « inexistant » ni « incompatible »).
    pending: list[tuple[str, str]] = field(default_factory=list)
    deadline: float = float("inf")


def _date(timestamp: float | None) -> str | None:
    if not timestamp:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).date().isoformat()


# --- sources déclarées (connaissances, fichiers fournis, sources simulées) ----------------

def parse_source(data: Any, label: str, ref: str, *, availability: str = "known",
                 trusted: bool = False) -> tuple[list[Candidate], list[str]]:
    """Fichier au format ``potato-tool-source-1`` ; tout champ invalide est ignoré, signalé.

    Seul le catalogue livré avec Potato (``trusted``) fixe disponibilité et niveau de
    preuve. Un fichier du dépôt ou du runtime peut avoir été écrit par n'importe qui : ses
    candidats restent « découverts », preuve « fournie », jamais une décision."""

    problems: list[str] = []
    if not isinstance(data, Mapping) or data.get("format") != SOURCE_FORMAT:
        return [], [f"{ref} : format inconnu (attendu {SOURCE_FORMAT})"]
    level = (data.get("verification") if data.get("verification") in {"declared", "observed"}
             else "declared") if trusted else "provided"
    verified_at = clean(data.get("verified_at"), 32) or None
    default = (data.get("availability") if data.get("availability") in AVAILABILITY_RANK
               else availability) if trusted else "discovered"
    found = []
    for raw in data.get("candidates") or []:
        if not isinstance(raw, Mapping):
            continue
        ident = clean(raw.get("id"), 80).lower()
        if not _ID.match(ident):
            problems.append(f"{ref} : identifiant refusé ({ident[:30]!r})")
            continue
        description = clean(raw.get("description"))
        declared = [item for item in raw.get("capabilities") or [] if isinstance(item, str)]
        capabilities = tuple(dict.fromkeys(
            [item for item in declared if item in CAPABILITIES]
            + list(roles_in(description))))
        uncertainties = [clean(item, 120) for item in raw.get("uncertainties") or []][:6]
        ignored = [clean(item, 30) for item in declared if item not in CAPABILITIES]
        if ignored:
            uncertainties.append("capacités hors vocabulaire ignorées : " + ", ".join(ignored))
        if not capabilities:
            problems.append(f"{ref} : {ident} sans capacité reconnue, ignoré")
            continue
        partial = tuple(item for item in raw.get("partial") or [] if item in capabilities)
        cost = raw.get("cost") if raw.get("cost") in COSTS else "unknown"
        traits = {key: value for key, value in (raw.get("traits") or {}).items()
                  if key in TRAITS and value in LEVELS}
        source_url = clean(raw.get("source"), 200)
        grade = ESTIMATED if trusted else PROVIDED
        facts = tuple(Fact(CRITERIA_LABELS[key], value, grade, label, source_url or ref,
                           verified_at) for key, value in traits.items()) + (
            Fact("modèle de prix", cost, grade if cost != "unknown" else "inconnu", label,
                 source_url or ref, verified_at),)
        found.append(Candidate(
            id=ident, name=clean(raw.get("name"), 60) or ident, kind=clean(raw.get("kind"), 30)
            or "outil", capabilities=capabilities,
            availability=raw.get("availability") if trusted and raw.get("availability")
            in AVAILABILITY_RANK else default,
            evidence=(Evidence(label, source_url or ref, level, verified_at,
                               "valeurs déclarées par la source"),),
            delivery=clean(raw.get("delivery"), 30) or "unknown",
            account=raw.get("account") if isinstance(raw.get("account"), bool) else None,
            cost=cost, ecosystem=clean(raw.get("ecosystem"), 30) or None,
            works_with=tuple(clean(item, 30) for item in raw.get("works_with") or []),
            requires=tuple(clean(item, 60) for item in raw.get("requires") or []),
            language=clean(raw.get("language"), 30) or None,
            version=clean(raw.get("version"), 40) or None,
            license=clean(raw.get("license"), 40) or None, traits=traits, partial=partial,
            uncertainties=tuple(uncertainties), description=description,
            site=source_url if source_url.startswith("https://") else None, facts=facts,
            grades={key: grade for key in (*traits, "cost")}))
    return found, problems


def _source_file(path: Path, label: str, availability: str, *, trusted: bool = False
                 ) -> tuple[list[Candidate], list[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [], [f"{path.name} illisible ({type(error).__name__})"]
    return parse_source(data, label, str(path), availability=availability, trusted=trusted)


# --- ce qui est déjà là ---------------------------------------------------------------

def project_facts(workspace: Path | None) -> dict[str, Any]:
    """Écosystème et dépendances déclarés par le projet (lecture de fichiers seulement)."""

    if workspace is None:
        return {}
    root = Path(workspace)
    facts: dict[str, Any] = {"ecosystems": [], "dependencies": []}
    package = root / "package.json"
    if package.is_file():
        facts["ecosystems"].append("node")
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
            for key in ("dependencies", "devDependencies"):
                facts["dependencies"].extend(str(name).lower() for name in data.get(key) or {})
        except (OSError, ValueError):
            pass
    for name in ("requirements.txt", "pyproject.toml"):
        path = root / name
        if path.is_file():
            facts["ecosystems"].append("python")
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:200_000]
            except OSError:
                continue
            facts["dependencies"].extend(match.lower() for match in re.findall(
                r"^\s*\"?([A-Za-z0-9][A-Za-z0-9_.-]*)", text, re.MULTILINE))
    if (root / "composer.json").is_file():
        facts["ecosystems"].append("php")
    if (root / "wp-config.php").is_file() or (root / "wp-content").is_dir():
        facts["ecosystems"].append("wordpress")
    facts["ecosystems"] = list(dict.fromkeys(facts["ecosystems"]))
    return facts


def _frontmatter(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:40]
    except OSError:
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    data = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, _, value = line.partition(":")
        data[key.strip()] = value.strip().strip("\"'")
    return data


def local_candidates(context: Context) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Skills Claude installés et serveurs MCP configurés : déjà connectés ici."""

    found, sources = [], []
    skills = context.home / ".claude" / "skills"
    count = 0
    if skills.is_dir():
        for skill in sorted(skills.iterdir())[:400]:
            meta = _frontmatter(skill / "SKILL.md")
            description = clean(meta.get("description"))
            capabilities = roles_in(description)
            if not capabilities or not _ID.match(skill.name.lower()):
                continue
            count += 1
            found.append(Candidate(
                id=f"skill:{skill.name.lower()}", name=f"skill {clean(meta.get('name'), 40) or skill.name}",
                kind="skill", capabilities=capabilities, availability="connected",
                evidence=(Evidence("skills Claude installés", str(skill / "SKILL.md"), "observed",
                                   _date(context.now()), "description lue (donnée non fiable)"),),
                delivery="local", account=False, cost="included", works_with=("any",),
                description=description))
    sources.append({"name": "skills Claude installés", "status": "lue" if skills.is_dir()
                    else "absente", "count": count})
    configs = [context.home / ".claude.json"]
    if context.workspace:
        configs += [Path(context.workspace) / ".mcp.json",
                    Path(context.workspace) / ".cursor" / "mcp.json"]
    count = 0
    for path in configs:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = dict(data.get("mcpServers") or {})
        if context.workspace and path.name == ".claude.json":
            servers.update(((data.get("projects") or {}).get(str(context.workspace)) or {})
                           .get("mcpServers") or {})
        for name in servers:
            capabilities = roles_in(str(name).replace("-", " ").replace("_", " "))
            if not capabilities or not _ID.match(str(name).lower()):  # nom libre : ignoré
                continue
            count += 1
            found.append(Candidate(
                id=f"mcp:{clean(name, 60).lower()}", name=f"serveur MCP {clean(name, 40)}",
                kind="mcp", capabilities=capabilities, availability="connected",
                evidence=(Evidence("configuration MCP", str(path), "observed",
                                   _date(context.now()), "nom du serveur seulement"),),
                delivery="local", cost="unknown", works_with=("any",),
                uncertainties=("capacités déduites du nom du serveur",)))
    sources.append({"name": "serveurs MCP configurés", "status": "lue", "count": count})
    return found, sources


# --- assemblage ------------------------------------------------------------------------

def _combine(current: Candidate, item: Candidate) -> Candidate:
    """Même outil vu par plusieurs sources : preuves réunies, rien d'inconnu ne masque un fait."""

    better = current if AVAILABILITY_RANK[current.availability] >= AVAILABILITY_RANK[
        item.availability] else item
    grades = {**item.grades, **current.grades}
    if item.grades.get("cost") == "vérifié":
        grades["cost"] = "vérifié"
    return replace(
        current, availability=better.availability,
        capabilities=tuple(dict.fromkeys(current.capabilities + item.capabilities)),
        evidence=current.evidence + item.evidence, facts=current.facts + item.facts,
        version=current.version or item.version, license=current.license or item.license,
        delivery=current.delivery if current.delivery != "unknown" else item.delivery,
        ecosystem=current.ecosystem or item.ecosystem,
        works_with=current.works_with or item.works_with,
        requires=current.requires or item.requires, site=current.site or item.site,
        cost=item.cost if grades.get("cost") == "vérifié" and item.cost != "unknown"
        else current.cost if current.cost != "unknown" else item.cost,
        account=current.account if current.account is not None else item.account,
        grades=grades,
        uncertainties=tuple(dict.fromkeys(current.uncertainties + item.uncertainties)))


def _merge(items: Sequence[Candidate], context: Context, facts: Mapping[str, Any]) -> list[Candidate]:
    merged: dict[str, Candidate] = {}
    names: dict[str, str] = {}
    dependencies = set(facts.get("dependencies") or [])
    for item in items:
        name_key = slug(item.name) if item.kind not in {"skill", "mcp"} else None
        key = item.id if item.id in merged else names.get(name_key, item.id)
        current = merged.get(key)
        merged[key] = item if current is None else _combine(current, item)
        if name_key:
            names.setdefault(name_key, key)
    result = []
    for item in merged.values():
        if item.availability not in {"installed", "connected"}:
            if item.id in dependencies or item.name.lower() in dependencies:
                item = replace(item, availability="installed", evidence=item.evidence + (
                    Evidence("dépendances du projet", "package.json / requirements", "observed",
                             _date(context.now()), "dépendance déclarée"),))
            elif item.kind in {"cli", "library", "database"} and context.which(item.id):
                item = replace(item, availability="installed", evidence=item.evidence + (
                    Evidence("PATH", str(context.which(item.id)), "observed", _date(context.now()),
                             "exécutable présent"),))
        result.append(item)
    return result


def discover(needs: Needs, context: Context) -> Discovery:
    """Candidats pour ces besoins, avec la trace de chaque source consultée."""

    discovery = Discovery([], [], project=project_facts(context.workspace),
                          deadline=time.monotonic() + context.deadline_seconds)
    if needs.level is None:
        return discovery
    pool: list[Candidate] = []
    if context.knowledge is not None:
        found, problems = _source_file(context.knowledge, "connaissances Potato (déclarées)", "known",
                                       trusted=True)
        pool += found
        discovery.sources.append({"name": "connaissances Potato (déclarées)", "status": "lue",
                                  "count": len(found), "problems": problems})
    for folder in [Path(context.workspace) / ".potato" / "tool-sources" if context.workspace
                   else None, context.runtime_root / "tool-sources" if context.runtime_root
                   else None]:
        if folder is None or not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json"))[:20]:
            found, problems = _source_file(path, f"source fournie ({path.name})", "discovered")
            pool += found
            discovery.sources.append({"name": f"source fournie {path.name}", "status": "lue",
                                      "count": len(found), "problems": problems})
    found, sources = local_candidates(context)
    pool += found
    discovery.sources.extend(sources)
    if context.actions is not None:
        from tool_actions import action_candidates

        found, source = action_candidates(context)
        pool += found
        discovery.sources.append(source)
    from tool_homebrew import homebrew_candidates

    found, source = homebrew_candidates(needs, context)
    pool += found
    discovery.sources.append(source)
    if context.network:
        from tool_registries import registry_candidates
        from tool_web import web_candidates

        pool += web_candidates(needs, context, discovery)
        registry_candidates(needs, context, discovery)
        pool += discovery.candidates
    else:
        discovery.sources.append({"name": "sources web (Wikipedia, Wikidata, GitHub, npm, MCP)",
                                  "status": "non autorisée (réseau non activé)"
                                  if needs.level == "discover" else
                                  "non consultée (découverte externe non demandée)", "count": 0})
    wanted = set(needs.capabilities) | {"custom_build"}
    discovery.candidates = [item for item in _merge(pool, context, discovery.project)
                            if wanted & set(item.capabilities)]
    return discovery
