"""Restitution des réponses conservées, même si une étape suivante est interrompue."""
import hashlib
import json
from pathlib import Path

from redaction import redact_sensitive


FINAL_ROLES = {"review_reconciler", "how_synthesizer", "causal_synthesizer"}
PRODUCER_ROLES = {"reviewer", "explorer", "investigator"}


def saved_reports(store, run_id):
    # Les octets doivent toujours correspondre à l'artefact admis par le moteur.
    reports = []
    for artifact in store.list_artifacts(run_id):
        role = artifact.metadata.get("multi_agent_role")
        if role not in FINAL_ROLES | PRODUCER_ROLES | {"final_verifier"}:
            continue
        raw = Path(artifact.location).read_bytes()
        if hashlib.sha256(raw).hexdigest() != artifact.metadata.get("sha256"):
            raise ValueError("L’empreinte d’un rapport conservé ne correspond plus à sa preuve.")
        payload = json.loads(raw)
        if payload.get("status") != "completed" or not isinstance(payload.get("result"), dict):
            continue
        reports.append({"artifact_id": artifact.id, "sha256": artifact.metadata["sha256"],
            "role": role, "profile": artifact.metadata.get("profile_id"),
            "model": artifact.metadata.get("model"), "result": payload["result"]})
    return reports


def partial_text(reports):
    # Aucun tri par majorité, aucune fusion ni nouvelle conclusion sans vérification.
    items = [report for report in reports if report["role"] in PRODUCER_ROLES]
    if not items:
        return ""
    lines = [f"Résultats partiels conservés : {len(items)} analyse(s). Vérification finale non réalisée ; ces constats restent à vérifier."]
    for report in items:
        lines.append("Analyse conservée — " + str(report["model"]))
        content = report["result"]
        findings = content.get("findings", content.get("facts", []))
        if not findings:
            lines.append("Aucun constat fourni dans cette analyse ; cela ne démontre pas l’absence de défauts.")
        for finding in findings:
            if isinstance(finding, str):
                lines.append(finding)
            elif isinstance(finding, dict) and isinstance(finding.get("claim"), str):
                lines.append(finding["claim"])
                evidence = finding.get("evidence", [])
                if isinstance(evidence, list):
                    lines.append("Sources citées : " + ", ".join(item for item in evidence if isinstance(item, str)))
        for key in ("unknowns", "hypotheses"):
            if isinstance(content.get(key), list):
                lines.extend(str(item) for item in content[key] if isinstance(item, str))
    return redact_sensitive("\n\n".join(lines))


def recovery_limits(*, used, maximum, synthesis_failed):
    remaining = max(0, maximum - used)
    needed = 2 if synthesis_failed else 1
    return {"used": used, "remaining": remaining, "required": needed,
            "can_retry_and_verify": remaining >= needed,
            "reason": (f"Budget : {used}/{maximum} appels consommés, {remaining} restant(s). "
                       f"Une nouvelle synthèse suivie d’une vérification indépendante exige {needed} appels. "
                       "Aucun appel supplémentaire n’est lancé sans autorisation.")}
