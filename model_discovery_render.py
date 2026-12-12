"""Affichage de l'inventaire et des notices de découverte, neutralisé pour le terminal."""

from __future__ import annotations

from typing import Any, Mapping

from codex_model_cache import CODEX_SOURCE
from final_report_render import terminal_safe

# ── Affichage (toujours neutralisé pour le terminal) ───────────────────────

STATE_LABELS = {
    "fresh": "à jour",
    "stale": "périmé — état inconnu",
    "missing": "absent — état inconnu",
    "unreadable": "illisible — état inconnu",
    "undated": "non daté — état inconnu",
    "empty": "vide — état inconnu",
    "superseded": "plus ancien que la dernière liste valide — ignoré",
}


def _source_label(source_id: str) -> str:
    if source_id == CODEX_SOURCE:
        return "cache Codex de Polvito"
    if source_id == f"{CODEX_SOURCE}:qual":
        return "cache Codex de qualification (dossier dédié ~/.codex-potato-qual)"
    if source_id.startswith(CODEX_SOURCE + ":"):
        return f"cache Codex alternatif ({source_id.split(':', 1)[1]})"
    return source_id


def _safe_lines(lines: list[str]) -> list[str]:
    return [terminal_safe(line) for line in lines]


def _hint_line(entry: Mapping[str, Any], hint: Mapping[str, Any]) -> str:
    parts = []
    if hint["retirement_at"]:
        parts.append(f"retrait annoncé le {hint['retirement_at']}")
    if hint["replacement_model"]:
        parts.append(f"remplaçant indiqué : {hint['replacement_model']}")
    owner = f" (profil {', '.join(entry['profile_ids'])} inchangé)" if entry["profile_ids"] else ""
    when = hint["source_fetched_at"] or hint["observed_at"]
    return (f"{entry['model']} : {', '.join(parts)}{owner} — source : "
            f"{_source_label(hint['source'])}, liste du {when}")


def render_inventory(payload: Mapping[str, Any]) -> list[str]:
    lines = ["INVENTAIRE DES MODÈLES (hors ligne)"]
    if not payload["sources"]:
        lines.append("  Aucune découverte enregistrée : lance `potato models discover`.")
    for source_id, source in payload["sources"].items():
        attempt, valid = source["last_attempt"], source["last_valid"]
        lines.append(f"  Source {_source_label(source_id)} ({source['location']}) — "
                     f"chemin d'accès {source['access_path']}")
        line = (f"    Dernière lecture le {attempt['observed_at']} : "
                f"{STATE_LABELS.get(attempt['state'], attempt['state'])}")
        if attempt["state"] != "fresh" and attempt["detail"]:
            line += f" ({attempt['detail']} ; aucune entrée modifiée, aucun retrait déduit)"
        lines.append(line)
        if valid is None:
            lines.append("    Dernière liste valide : aucune.")
        else:
            lines.append(f"    Dernière liste valide : du {valid['fetched_at']}, lue le "
                         f"{valid['observed_at']}, {valid['model_count']} modèle(s)")
            if valid["ignored_count"] or valid["duplicate_count"]:
                lines.append(f"      {valid['ignored_count']} entrée(s) ignorée(s), "
                             f"{valid['duplicate_count']} doublon(s) fusionné(s).")
    configured = [item for item in payload["entries"] if item["status"] == "configured"]
    # Admis par l'auto-qualification : sélectionnables par leur identifiant de
    # profil, sous réserve d'expiration ; distincts des entrées en quarantaine.
    admitted = [item for item in payload["entries"] if item["status"] == "quarantined"
                and item.get("qualification_state") == "admissible"]
    quarantined = [item for item in payload["entries"] if item["status"] == "quarantined"
                   and item.get("qualification_state") != "admissible"]
    if configured:
        lines.append("  Profils existants retrouvés (inchangés) :")
        for entry in configured:
            lines.append(f"    {', '.join(entry['profile_ids'])} — {entry['model']}"
                         f"{_listing_note(entry)}")
    if admitted:
        lines.append(f"  Admis par qualification ({len(admitted)}) — sélectionnables par "
                     "identifiant (`potato profiles`), jusqu'à expiration :")
        for entry in admitted:
            probe = entry["evidence"].get("probe") or {}
            confirmed = (probe.get("served_model_source") == "provider"
                         and probe.get("provider_confirmed_models"))
            lines.append(f"    {entry['candidate_id']}{_listing_note(entry)} — modèle demandé : "
                         f"{entry['model']} ; identité fournisseur "
                         + ("confirmée" if confirmed else "non confirmée"))
    if quarantined:
        lines.append(f"  En quarantaine ({len(quarantined)}) — annoncés, non sélectionnables :")
        for entry in quarantined:
            state = entry.get("qualification_state", "never_attempted")
            note = "" if state == "never_attempted" else f" — qualification : {state}"
            lines.append(f"    {entry['candidate_id']}{_listing_note(entry)}{note}")
    hinted = [(entry, hint) for entry in payload["entries"] for hint in entry["hints"]]
    if hinted:
        lines.append("  Indications du fournisseur (aucun profil n'est désactivé) :")
        for entry, hint in hinted:
            lines.append(f"    {_hint_line(entry, hint)}")
    lines += candidate_lines(payload)
    attempted = [entry for entry in payload["entries"]
                 if entry.get("qualification_state", "never_attempted") != "never_attempted"]
    if payload["entries"] and not attempted:
        lines.append("  Preuves : annonce seulement. Probe : aucun. Qualification : aucune.")
    for entry in attempted:
        qualification = entry["evidence"]["qualification"]
        capabilities = ", ".join(f"{name} {value['result']}"
                                 for name, value in qualification["capabilities"].items())
        lines.append(f"  Qualification {entry['candidate_id']} : {entry['qualification_state']}"
                     f" (campagne {qualification['campaign_id']}, {qualification['completed_at']})"
                     f" — {capabilities}")
    return _safe_lines(lines)


def _listing_note(entry: Mapping[str, Any]) -> str:
    announced = entry["evidence"]["announced"]
    notes = []
    if announced["visibility"] == "hide":
        notes.append("masqué dans la liste")
    if not announced["listed_in_latest"]:
        notes.append("absent de la dernière liste valide (aucun retrait déduit)")
    return f" [{'; '.join(notes)}]" if notes else ""


def summary_lines(result: DiscoveryResult) -> list[str]:
    """Résumé court pour le démarrage d'une session ou d'un run."""
    lines = []
    sources = result.inventory["sources"]
    for observation in result.observations:
        state = sources.get(observation.source, {}).get("last_attempt", {}).get(
            "state", observation.state)
        if state != "fresh":
            lines.append(f"modèles (hors ligne) : {_source_label(observation.source)} "
                         f"{STATE_LABELS[state]}.")
    quarantined = sum(item["status"] == "quarantined" for item in result.inventory["entries"])
    fresh = any(sources.get(item.source, {}).get("last_attempt", {}).get("state") == "fresh"
                for item in result.observations)
    if fresh or quarantined:
        text = f"modèles (hors ligne) : {quarantined} en quarantaine, non sélectionnable(s)"
        if result.new_candidates:
            text += f", dont {len(result.new_candidates)} nouveau(x)"
        lines.append(text + " — `potato models inventory`.")
    for entry in result.inventory["entries"]:
        if entry["status"] != "configured":
            continue
        for hint in entry["hints"]:
            lines.append(f"indication : {_hint_line(entry, hint)}")
    return _safe_lines(lines)


def assess_candidates(payload: Mapping[str, Any],
                      providers: set[str] | None = None) -> list[dict[str, Any]]:
    """Modèles annoncés non configurés : mérite-t-il une évaluation, et que manque-t-il ?

    Uniquement des faits enregistrés (annonce du fournisseur, remplaçant qu'il indique,
    qualification passée par Potato) : aucune note, aucun prix, aucune adoption. Une
    recommandation d'adoption exige toujours une mesure comparative au banc."""

    entries = [item for item in payload.get("entries") or ()
               if providers is None or item.get("provider") in providers]
    configured = {item["model"] for item in entries if item.get("status") == "configured"}
    replacing = {hint["replacement_model"]: entry["model"] for entry in entries
                 for hint in entry.get("hints") or () if hint.get("replacement_model")}
    found: dict[str, dict[str, Any]] = {}
    for entry in entries:
        model = entry["model"]
        if model in configured or entry.get("status") == "configured":
            continue
        announced = (entry.get("evidence") or {}).get("announced") or {}
        item = found.setdefault(model, {"model": model, "provider": entry.get("provider"),
                                        "listed": False, "visible": False,
                                        "admitted": None, "replaces": replacing.get(model)})
        item["listed"] |= bool(announced.get("listed_in_latest")
                               and announced.get("supported_in_api", True))
        item["visible"] |= announced.get("visibility") == "list"
        if entry.get("qualification_state") == "admissible":
            qualification = (entry.get("evidence") or {}).get("qualification") or {}
            item["admitted"] = {"at": qualification.get("completed_at"),
                                "capabilities": sorted(qualification.get("capabilities") or {})}
    for item in found.values():
        if not (item["listed"] and item["visible"]):
            item["verdict"] = "no"
        elif item["replaces"] or item["admitted"]:
            item["verdict"] = "priority"
        else:
            item["verdict"] = "on_request"
    order = {"priority": 0, "on_request": 1, "no": 2}
    return sorted(found.values(), key=lambda item: (order[item["verdict"]], item["model"]))


def candidate_lines(payload: Mapping[str, Any], providers: set[str] | None = None) -> list[str]:
    assessed = [item for item in assess_candidates(payload, providers)
                if item["verdict"] != "no"]
    if not assessed:
        return []
    lines = ["  Candidats à évaluer (recommandation sur faits enregistrés, jamais une adoption) :"]
    for item in assessed:
        reasons = []
        if item["replaces"]:
            reasons.append(f"remplaçant indiqué par le fournisseur pour {item['replaces']}")
        if item["admitted"]:
            reasons.append(f"qualifié par Polvito en {', '.join(item['admitted']['capabilities'])}"
                           f" ({item['admitted']['at'] or 'date ?'})")
        reasons.append("annoncé dans la dernière liste")
        label = "à évaluer en priorité" if item["verdict"] == "priority" else "évaluable sur demande"
        lines.append(f"    {item['model']} — {label} : {' ; '.join(reasons)}.")
    lines.append("    Pour chacun, manque avant toute recommandation d'adoption : qualification "
                 "d'écriture, puis mesure au banc (mêmes cas) contre le modèle actuel du "
                 "fournisseur ; performances inconnues d'ici là. Évaluer demande ton accord "
                 "et un budget ; adopter reste ton choix (potato team).")
    return lines

