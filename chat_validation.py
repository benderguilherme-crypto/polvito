"""Validation locale du service conversationnel existant, sans fournisseur réel."""
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

from chat_demo import profiles
from chat_engine import Conversation
from chat_reports import saved_reports
from redaction import redact_sensitive
from scripts.reproduce_chat_interruption import InterruptedModels
from workspace import _CREDENTIAL_TOKEN, _PEM_BLOCK


def verified_archive(runtime, run_id):
    root = Path(runtime).resolve(strict=True)
    # Aucun changement d'état ni de preuve dans l'ancien run.
    with sqlite3.connect((root / "runtime.db").as_uri() + "?mode=ro", uri=True) as database:
        database.row_factory = sqlite3.Row
        run = database.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("Run archivé introuvable")
        rows = database.execute("SELECT a.*,t.state AS task_state,att.state AS attempt_state FROM artifacts a "
            "LEFT JOIN tasks t ON a.task_id=t.id LEFT JOIN attempts att ON a.attempt_id=att.id WHERE a.run_id=?", (run_id,)).fetchall()
        artifacts = []
        for row in rows:
            path = Path(row["location"]).resolve(strict=True)
            if not path.is_relative_to(root):
                raise ValueError("Rapport archivé hors de son périmètre")
            artifacts.append(SimpleNamespace(id=row["id"], location=str(path), metadata=json.loads(row["metadata_json"])))
        reports = saved_reports(SimpleNamespace(list_artifacts=lambda _: artifacts), run_id)
        for report in reports:
            row = next(row for row in rows if row["id"] == report["artifact_id"])
            if row["task_state"] != "completed" or row["attempt_state"] != "completed":
                raise ValueError("La provenance du rapport n'est pas une étape terminée")
            body = json.dumps(report["result"], ensure_ascii=False)
            if redact_sensitive(body) != body or _CREDENTIAL_TOKEN.search(body) or _PEM_BLOCK.search(body) or re.search(r"(?i)Bearer\s+[A-Za-z0-9._-]{16,}", body):
                raise ValueError("Rapport retenu : contenu sensible détecté")
            metadata = json.loads(row["metadata_json"])
            report["identity"] = metadata.get("served_identity", "unconfirmed")
        return reports


def archive_text(report):
    identity = "Identité confirmée par le fournisseur" if report["identity"] == "confirmed" else "Identité déclarée par le client"
    lines = [f"{report['model']} — réponse réelle archivée", identity + " ; empreinte du rapport vérifiée."]
    for finding in report["result"].get("findings", []):
        claim = finding.get("claim", "")
        if claim.startswith("No review of chat_ui/index.html could be performed."):
            # Restitution explicite de la réponse historique ; son original reste dans le journal.
            lines.extend([
                "Restitution française : le modèle déclare ne pas avoir pu analyser chat_ui/index.html, car ses tentatives de lecture n’ont fourni aucune sortie observable. Il ne formule aucun constat sur la qualité ou la sécurité du fichier.",
                "Éléments déclarés : lectures complètes et partielles sans résultat, contrôles de taille et d’empreinte non observables, affichage et liste des fichiers sans résultat ; historique Git indisponible dans le périmètre autorisé.",
                "Réserve du modèle : le fichier peut exister avec les métadonnées annoncées, mais son contenu n’a pas été observé. Le problème pourrait concerner la restitution des outils plutôt que le fichier ; cela ne valide aucun constat.",
                "Proposition non exécutée : obtenir une lecture fonctionnelle ou fournir le contenu directement. Le modèle déclare ne pas avoir contourné l’isolation.",
                "Limite : cette réponse ne corrobore pas l’analyse de GPT et ne signifie pas « aucun problème trouvé ». L’original anglais est conservé dans le journal technique séparé."])
        else:
            lines.append("Constat à vérifier :\n" + claim)
            lines.append("Sources citées :\n" + "\n".join(finding.get("evidence", [])))
            if finding.get("counterargument"):
                lines.append("Réserve :\n" + finding["counterargument"])
            if finding.get("resolution"):
                lines.append("Proposition du modèle, non appliquée :\n" + finding["resolution"])
    lines.append("Synthèse interrompue ; vérification finale indépendante non effectuée.")
    return "\n\n".join(lines)


def validation_conversation(workspace, runtime, archive_runtime=None, archive_run=None):
    backend = InterruptedModels()
    backend.delay = 0.8
    chat = Conversation(workspace, runtime, demo=True, profiles=profiles(3), backend=backend,
                        demo_scenario="interrupted_synthesis")
    chat.say("VALIDATION LOCALE — appels IA réels désactivés. Les réponses réelles archivées sont relues, sans être régénérées. La démonstration utilisera ensuite trois simulateurs et un fichier de panier temporaire.")
    if archive_runtime:
        recovered = verified_archive(archive_runtime, archive_run)
        chat.say(f"RÉPONSES RÉELLES CONSERVÉES — {len(recovered)} rapports\n\n"
                 "Provenance et empreintes vérifiées dans le run archivé ; aucun secret détecté dans le contenu affiché. "
                 "La synthèse n’a pas abouti et la vérification finale n’a pas été effectuée : ces réponses ne constituent pas un rapport final validé.")
        for report in recovered:
            chat.log("archive_imported", {"run_id": archive_run, **report})
            chat.say(archive_text(report))
    chat.say("DÉMONSTRATION D’INTERRUPTION — modèles simulés uniquement\n\n"
             "Deux réponses réussiront, puis la synthèse restera en attente jusqu’à sa limite de 12 secondes. "
             "Polvito interrompra le processus local et conservera les analyses. Maximum quatre appels simulés, sans reprise automatique. "
             "Les réponses réelles ci-dessus restent accessibles dans cette conversation.")
    return chat
