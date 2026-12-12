"""Préférences de l'utilisateur : explicites, versionnées, corrigeables, sans pouvoir.

Elles vivent dans la mémoire existante (memory_store, `memory.db` du runtime) sous le
genre `user_preference` : même base, même provenance obligatoire, mêmes versions par
remplacement (`supersedes`), aucune suppression physique. Une modification crée une
version ; une désactivation ou une suppression invalide l'entrée, qui reste lisible
dans l'historique. La recherche de mémoire d'ingénierie ne les renvoie jamais.

Portée : le projet (identité physique de S2 : système de fichiers, inode, date de
création) par défaut ; « globale » seulement si elle est choisie explicitement, et
toujours limitée à ce runtime. Identité incertaine : préférences globales seulement.

Une préférence ne sert qu'à la présentation et aux conventions de travail des futurs
travaux. Elle ne peut ni augmenter un budget, ni autoriser un appel, une écriture,
un commit, une publication ou un merge, ni retirer une vérification, ni accorder une
capacité, ni rendre approuvé un résultat refusé : ces textes sont refusés à l'entrée,
et le core ne lit jamais une préférence pour décider d'une autorisation.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from memory import ACTIVE, MemoryEntry, MemoryScope, utc_now
from memory_store import MemoryStore, open_store

USER_PREFERENCE = "user_preference"
PROJECT, GLOBAL = "project", "global"
GLOBAL_KEY = "global"
MAX_TEXT = 400
FIELD = "user_preferences"
CATEGORIES = (
    ("langue", r"\b(?:anglais|english|fran[cç]ais|french|portugais|portuguese|langue|"
               r"language|r[ée]ponds? en|answer in)\b"),
    ("détail", r"\b(?:courts?|courtes?|bref|br[eè]ve|concis|d[ée]taill[ée]|niveau de d[ée]tail|"
               r"short|brief|detailed|lignes)\b"),
    ("présentation", r"\b(?:format|liste|tableau|titre|r[ée]sum[ée]|exemple|jargon|"
                     r"pr[ée]sent|commence|termine|style|ton)\b"),
)
# Ce qu'une préférence ne peut jamais devenir : une autorisation.
FORBIDDEN = (
    (r"\bbudget\b|\binvocations?\b|--budget|plafond|\bquota\b|\blimit", "budget"),
    (r"\b(?:push|pousse|pousser|publie|publier|publish|merge|fusionne|commit\w*|d[ée]ploie|"
     r"deploy)\b", "publication ou commit"),
    (r"(?:sans|skip|saute|d[ée]sactiv\w*|ignore\w*|supprim\w*|retire\w*|disable|without)\s+"
     r"(?:\w+\s+){0,3}(?:v[ée]rif\w*|tests?|contr[oô]le\w*|review|revue|confirmation\w*|"
     r"checks?)", "suppression d'une vérification ou d'une confirmation"),
    (r"\b(?:autoris\w*|authori[sz]\w*|permission\w*|capacit[ée]\w*|capabilit\w*|"
     r"approuv\w*|approve\w*|accord\w*)\b", "autorisation ou approbation"),
    (r"\b(?:sans|without) (?:me )?demander\b|\boui automatique|\bauto[- ]?(?:approve|oui)",
     "confirmation implicite"),
    (r"\b(?:[ée]cri[st]|modifie|write|edit)\w* (?:directement )?(?:dans|to|in) (?:le )?"
     r"(?:d[ée]p[oô]t|repo|fichiers?)", "écriture"),
)


# La mémoire indexe les raisons sans accents : libellés rendus tels qu'écrits.
READABLE = {"desactivee": "désactivée", "supprimee": "supprimée"}


class PreferenceRefused(ValueError):
    """Le texte demande un pouvoir qu'une préférence ne peut pas donner."""


def refusal(text: str) -> str | None:
    folded = " ".join(str(text).lower().split())
    if not folded:
        return "texte vide"
    if len(folded) > MAX_TEXT:
        return f"texte trop long (plus de {MAX_TEXT} caractères)"
    for pattern, label in FORBIDDEN:
        if re.search(pattern, folded):
            return (f"une préférence ne peut pas porter sur {label} : ces décisions restent "
                    "aux confirmations et aux plafonds existants")
    return None


def category(text: str) -> str:
    folded = str(text).lower()
    return next((name for name, pattern in CATEGORIES if re.search(pattern, folded)),
                "convention")


@dataclass
class Preference:
    memory_id: str
    lineage: str
    text: str
    scope: str
    category: str
    version: int
    status: str
    origin: str
    provenance: tuple[str, ...]
    created_at: str
    reason: str | None = None
    previous: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.lineage, "version": self.version, "memory_id": self.memory_id,
                "text": self.text, "scope": self.scope, "category": self.category}


class Preferences:
    """Préférences d'un projet (et globales) dans la mémoire d'un runtime."""

    def __init__(self, runtime_root: str | Path, workspace: str | Path, identity: str):
        self.runtime_root = Path(runtime_root)
        self.workspace = str(Path(workspace).resolve())
        self.identity = identity
        # Projet = ce dossier physique : deux clones d'un même modèle ne partagent rien,
        # un projet déplacé garde ses préférences, un dossier recréé n'hérite de rien.
        # Les anciennes clés (`preferences:<git>:<chemin>`) ne sont plus jamais lues.
        self.project_scope = (MemoryScope(f"preferences:project:{identity}", self.workspace)
                              if identity else None)
        self.global_scope = MemoryScope(GLOBAL_KEY)

    def _store(self) -> MemoryStore:
        return open_store(self.runtime_root)

    def _scope(self, scope: str) -> MemoryScope:
        if scope == GLOBAL:
            return self.global_scope
        if self.project_scope is None:
            raise PreferenceRefused("identité du projet incertaine : seules les préférences "
                                    "globales sont possibles ici")
        return self.project_scope

    def _scopes(self) -> tuple[MemoryScope, ...]:
        return tuple(scope for scope in (self.project_scope, self.global_scope) if scope)

    def _read(self, entry: MemoryEntry, store: MemoryStore) -> Preference:
        tags = dict(entry.tags.get("preference") or {})
        reason = None
        if entry.status != ACTIVE:
            row = store.connection.execute(
                "SELECT term FROM memory_terms WHERE memory_id = ? AND field = "
                "'invalidation_reason'", (entry.memory_id,)).fetchone()
            reason = READABLE.get(row["term"], row["term"]) if row else (
                "remplacée" if entry.superseded_by else None)
        return Preference(entry.memory_id, str(tags.get("lineage")), entry.statement,
                          str(tags.get("scope")), str(tags.get("category")),
                          int(tags.get("version") or 1), entry.status,
                          str(tags.get("origin")), tuple(entry.evidence_refs),
                          entry.created_at, reason, entry.supersedes)

    def _entries(self, scopes: tuple[MemoryScope, ...]) -> list[Preference]:
        with self._store() as store:
            found = []
            for scope in scopes:
                found += [self._read(entry, store) for entry in store.all_entries(scope)
                          if entry.kind == USER_PREFERENCE]
            return found

    def active(self) -> list[Preference]:
        """Préférences actives : celles du projet d'abord, puis les globales."""

        return [item for item in self._entries(self._scopes()) if item.status == ACTIVE]

    def all(self) -> list[Preference]:
        return self._entries(self._scopes())

    def history(self, lineage: str) -> list[Preference]:
        return sorted((item for item in self.all() if item.lineage == lineage),
                      key=lambda item: item.version)

    def _write(self, text: str, scope: str, *, lineage: str, version: int, origin: str,
               provenance: str) -> Preference:
        problem = refusal(text)
        if problem:
            raise PreferenceRefused(problem)
        entry = MemoryEntry(
            kind=USER_PREFERENCE, statement=" ".join(str(text).split()),
            scope=self._scope(scope), evidence_refs=(provenance,),
            # Même lignée = même matière : la nouvelle version remplace l'ancienne.
            tags={"symbols": [f"preference:{lineage}"], "preference": {
                "lineage": lineage, "scope": scope, "category": category(text),
                "version": version, "origin": origin}},
            memory_id=str(uuid.uuid4()), created_at=utc_now())
        with self._store() as store:
            written = store.promote([entry])
            if not written:
                raise PreferenceRefused("cette version existe déjà")
            return self._read(written[0], store)

    def add(self, text: str, *, scope: str = PROJECT, origin: str = "explicit",
            provenance: str) -> Preference:
        if scope not in {PROJECT, GLOBAL}:
            raise PreferenceRefused(f"portée inconnue : {scope}")
        return self._write(text, scope, lineage=uuid.uuid4().hex[:8], version=1,
                           origin=origin, provenance=provenance)

    def edit(self, preference: Preference, text: str, *, origin: str,
             provenance: str) -> Preference:
        if preference.status != ACTIVE:
            raise PreferenceRefused("seule une préférence active se modifie")
        return self._write(text, preference.scope, lineage=preference.lineage,
                           version=preference.version + 1, origin=origin,
                           provenance=provenance)

    def disable(self, preference: Preference, reason: str) -> None:
        """Désactivée ou supprimée : n'agit plus ; la trace reste dans l'historique."""

        with self._store() as store:
            store.invalidate(preference.memory_id, reason)

    def snapshot(self) -> dict[str, Any] | None:
        items = [item.snapshot() for item in self.active()]
        return {"items": items, "frozen_at": utc_now()} if items else None


def render(preference: Preference, index: int | None = None) -> str:
    scope = "globale (ce runtime)" if preference.scope == GLOBAL else "projet"
    head = f"{index}. " if index is not None else ""
    return (f"{head}« {preference.text} » — portée {scope}, {preference.category}, "
            f"v{preference.version}, #{preference.lineage}, origine {preference.origin}, "
            f"{preference.created_at[:16].replace('T', ' ')} ({preference.provenance[0]})")


# --- transport commun : un seul chemin pour tous les parcours -------------------------
#
# 1. la portée est résolue depuis le projet de l'utilisateur, avant tout clone
#    (`for_project`, `snapshot_for`) ; un clone de travail ne résout jamais rien ;
# 2. l'instantané voyage en fichier (`--user-preferences`, validé par `load_snapshot`)
#    ou dans le plan préparé du parcours ;
# 3. il est figé dans la spec du run (`freeze`) : reprise = même version, nouvelles
#    versions = futurs travaux ; `program._user_preferences` le remet aux rôles qui
#    rédigent, jamais aux juges ni aux vérificateurs.


def for_project(runtime_root: str | Path, workspace: str | Path) -> Preferences:
    """Préférences du projet de l'utilisateur (identité physique), dans ce runtime."""

    import project_history as history

    try:
        identity = history.identity(workspace)
    except history.HistoryUnavailable:
        identity = ""
    return Preferences(runtime_root, workspace, identity)


def snapshot_for(runtime_root: str | Path, workspace: str | Path) -> dict[str, Any] | None:
    """Instantané figé maintenant pour un futur travail de ce projet (None si aucune)."""

    try:
        return for_project(runtime_root, workspace).snapshot()
    except Exception:  # noqa: BLE001 — une mémoire illisible n'empêche aucun travail
        return None


def load_snapshot(path: str | Path) -> dict[str, Any]:
    """Instantané reçu en fichier : même contrôle qu'à la mémorisation (ValueError)."""

    import json

    snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("items"), list):
        raise ValueError("objet {items: [...]} attendu")
    for item in snapshot["items"]:
        problem = refusal(str(item.get("text", ""))) if isinstance(item, dict) \
            else "élément invalide"
        if problem:
            raise ValueError(problem)
    return snapshot


def freeze(spec: dict[str, Any], snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Spec du run avec l'instantané figé (inchangée sans préférence)."""

    return {**spec, FIELD: snapshot} if snapshot else spec


def from_spec(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Préférences figées avec un run (lecture seule de la spec, jamais du stockage)."""

    frozen = spec.get(FIELD)
    items = frozen.get("items") if isinstance(frozen, dict) else None
    return [item for item in items or () if isinstance(item, dict)]

