"""Catalogue Homebrew local (hors ligne) : outils et applications dont la description ÉTABLIT
un rôle demandé (tool_needs.roles_in), avec licence et version vérifiées par Homebrew."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping

from tool_discovery import _ID, Candidate, Context, Evidence, Fact, _date, clean
from tool_needs import Needs, roles_in

PER_CAPABILITY = 4


# --- Homebrew : catalogue local, hors ligne -------------------------------------------

def _homebrew_payload(path: Path | None) -> tuple[dict[str, Any] | None, str]:
    if path is None:
        return None, "désactivée"
    files = sorted(path.glob("*.jws.json.payload")) if path.is_dir() else [path]
    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except OSError:
            continue
        for chunk in reversed(text.split("\n", 1)):
            try:
                data = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(data, dict) and "formulae" in data:
                return data, str(file)
    return None, "absente"


def homebrew_candidates(needs: Needs, context: Context) -> tuple[list[Candidate], dict[str, Any]]:
    started = time.perf_counter()
    data, ref = _homebrew_payload(context.homebrew)
    if data is None:
        return [], {"name": "Homebrew (catalogue local)", "status": ref, "count": 0}
    verified_at = _date((data.get("metadata") or {}).get("generated_at"))
    among = [item for item in needs.capabilities]
    per_capability: dict[str, list[Candidate]] = {}
    for family, entries in (("formula", data.get("formulae") or {}),
                            ("cask", data.get("casks") or {})):
        for name, entry in entries.items():
            if not isinstance(entry, Mapping):
                continue
            description = clean(entry.get("desc"))
            capabilities = roles_in(description, among) if description else ()
            if not capabilities:
                continue
            ident = clean(name, 80).lower()
            if not _ID.match(ident):
                continue
            executables = [str(item) for item in entry.get("executables") or []][:1]
            located = next((context.which(item) for item in executables or [ident]
                            if context.which(item)), None)
            license_ = clean(entry.get("license"), 40) or None
            homepage = clean(entry.get("homepage"), 200)
            uncertainties = ["capacités lues dans la description (donnée non fiable)",
                             "qualité, sécurité et maintenance non évaluées"]
            if family == "cask":
                uncertainties.append("application : licence et prix non indiqués")
            candidate = Candidate(
                id=ident, name=clean(entry.get("names", [name])[0] if family == "cask"
                                     else name, 60),
                kind="application" if family == "cask" else "cli", capabilities=capabilities,
                availability="installed" if located else "discovered",
                evidence=(Evidence("Homebrew (catalogue local)", homepage or ref, "observed",
                                   verified_at, f"{family} {ident}"),)
                + ((Evidence("PATH", located, "observed", _date(context.now()),
                             "exécutable présent"),) if located else ()),
                delivery="local", account=False,
                # Une licence libre déclarée dit « sans prix d'usage » ; sinon : inconnu.
                cost="free" if family == "formula" and license_ else "unknown",
                works_with=("any",), version=clean(entry.get("stable_version")
                                                   or entry.get("version"), 40) or None,
                license=license_, uncertainties=tuple(uncertainties), description=description,
                grades={"cost": "vérifié"} if family == "formula" and license_ else {},
                facts=tuple(Fact(label, value, "vérifié", "Homebrew", homepage or ref, verified_at)
                            for label, value in (("licence", license_), ("version", clean(
                                entry.get("stable_version") or entry.get("version"), 40)))
                            if value))
            for capability in capabilities:
                per_capability.setdefault(capability, []).append(candidate)
    chosen: dict[str, Candidate] = {}
    for capability, items in per_capability.items():
        items.sort(key=lambda item: (item.availability != "installed", item.kind != "cli",
                                     len(item.capabilities) * -1, item.id))
        for item in items[:PER_CAPABILITY]:
            chosen[item.id] = item
    return list(chosen.values()), {"name": "Homebrew (catalogue local)", "status": "lue",
                                   "count": len(chosen), "verified_at": verified_at,
                                   "seconds": round(time.perf_counter() - started, 3)}
