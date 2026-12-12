"""Écrans de `/setup` : diagnostic, proposition, résultats réels, état de préparation.

Le texte dit toujours d'où vient une information (observée, déclarée, déduite,
inconnue) et ne présente jamais une recette comme vérifiée avant son exécution.
"""

from __future__ import annotations

from typing import Any

import project_setup as setup
import project_setup_run as setup_run

ORIGIN = {"declared": "déclaré", "inferred": "déduit", "explicit": "saisi par toi",
          "existing": "déjà dans la configuration", "unknown": "inconnu"}
USAGE = {"read": "Lecture (/how, /why, /review, /architecture, /sketch)",
         "write": "Écriture (/feature, /bug-fix, /refactoring, /mission, /swarm)",
         "recipes": "Recettes de vérification",
         "publish": "Publication GitHub (/publish, /pr, /merge)"}
STATE = {"ready": "prête", "blocked": "BLOQUÉE", "passed": "validées", "failed": "EN ÉCHEC",
         "environment": "NON EXÉCUTABLES", "unverified": "non vérifiées", "absent": "absentes",
         "stale": "validées (commit antérieur)", "unknown": "inconnu",
         "unavailable": "indisponible", "not_run": "non exécutées"}
RESULT = {"passed": "RÉUSSIE", "failed": "ÉCHEC", "environment": "NON EXÉCUTÉE (environnement)"}


def _command(words: list[str]) -> str:
    import shlex

    return " ".join(shlex.quote(word) for word in words)


def diagnosis_lines(diagnosis: dict[str, Any]) -> list[str]:
    git_state, config = diagnosis["git"], diagnosis["config"]
    lines = [f"PRÉPARATION DU PROJET — {diagnosis['root']}",
             "Diagnostic sans exécution : aucun modèle, aucun script du dépôt, aucune "
             "installation, aucun réseau."]
    if not git_state["is_repo"]:
        lines.append("Dépôt : pas de dépôt Git (observé).")
    else:
        lines.append(f"Dépôt : Git, branche {git_state['branch'] or '(détachée)'}, révision "
                     f"{(git_state['head'] or 'aucun commit')[:12]} (observé).")
        tracked, untracked = git_state["tracked_changes"], git_state["untracked"]
        lines.append("Changements locaux : " + (
            "aucun." if not tracked and not untracked else
            f"{len(tracked)} suivi(s) {_some(tracked)}, {len(untracked)} non suivi(s) "
            f"{_some(untracked)}."))
    if diagnosis["languages"]:
        lines.append("Langages : " + " ; ".join(
            f"{item['name']} [{ORIGIN[item['origin']]} : {', '.join(item['evidence'][:3])}]"
            for item in diagnosis["languages"]) + ".")
    else:
        lines.append("Langages : inconnus (aucun marqueur Python ou Node lisible).")
    if (diagnosis.get("package") or {}).get("__invalid__"):
        lines.append(f"package.json illisible ({diagnosis['package']['__invalid__']}) : aucun "
                     "script n'en est tiré.")
    for item in diagnosis["declared_tests"]:
        state = (" — valeur par défaut de npm, pas un vrai test" if item["placeholder"] else
                 " — non proposée d'office : choisis-la avec /setup --command \"make test\""
                 if item.get("manual_only") else "")
        lines.append(f"Test déclaré par le projet : {item['source']} « {item['command']} » "
                     f"(déclaré, jamais exécuté par Polvito){state}.")
        for name, text in item["hooks"].items():
            lines.append(f"  script associé {name} : « {text} » (s'exécuterait aussi)")
    if diagnosis["unsupported"]:
        lines.append("Non pris en charge automatiquement : " + ", ".join(diagnosis["unsupported"])
                     + " — donne la commande de test avec /setup --command \"…\".")
    if diagnosis["readme_hints"]:
        lines.append("Indices du README (non vérifiés, jamais retenus d'office) : "
                     + " ; ".join(f"« {hint} »" for hint in diagnosis["readme_hints"]) + ".")
    lines.append("Configuration Polvito : " + config_text(config) + ".")
    tools = [f"{tool['name']} {'→ ' + tool['path'] if tool['path'] else 'introuvable'}"
             + ("" if tool["visible"] or not tool["path"] else " (sous /Users : lisible "
                "dans le confinement seulement si approuvé)") for tool in diagnosis["tools"].values()]
    if tools:
        lines.append("Outils (PATH, sans exécution) : " + " ; ".join(tools) + ".")
    return lines


def _some(paths: list[str]) -> str:
    if not paths:
        return ""
    more = f" +{len(paths) - 3}" if len(paths) > 3 else ""
    return "(" + ", ".join(paths[:3]) + more + ")"


def config_text(config: dict[str, Any]) -> str:
    if config["status"] == "absent":
        return (f"{setup.CONFIG_PATH} absent"
                + (" (présent au commit, supprimé localement)"
                   if config.get("at_head") == "deleted_locally" else ""))
    head = {"same": "identique au commit", "absent": "jamais commité",
            "differs": "différent de la version commitée"}.get(config["at_head"],
                                                              config["at_head"])
    if config["status"] == "invalid":
        return f"{setup.CONFIG_PATH} INVALIDE ({config['error']}) — {head}"
    recipes = config["raw"]["recipes"]
    return (f"{setup.CONFIG_PATH} valide syntaxiquement, {len(recipes)} recette(s) "
            f"({', '.join(item['id'] for item in recipes)}) — {head}")


def proposal_lines(proposal: dict[str, Any]) -> list[str]:
    status = proposal["status"]
    if status == "needs_input":
        return ["PROPOSITION : aucune commande de test n'est détectable avec certitude.",
                "Donne-la explicitement : /setup --command \"<commande>\" (exécutée sans "
                "shell, depuis la racine du dépôt). Rien n'a été exécuté ni écrit."]
    lines = ["PROPOSITION DE VÉRIFICATION (rien n'est encore exécuté ni écrit)"]
    for index, item in enumerate(proposal["recipes"], 1):
        lines.append(f"{index}. {item['id']} : {_command(item['command'])}  "
                     f"[{ORIGIN[item['origin']]} — {item['source']}]")
        for extra in item.get("runs_also") or []:
            lines.append(f"     exécute aussi le code du dépôt : {extra}")
    head = (proposal["head"] or "?")[:12]
    lines += [f"Répertoire : racine du dépôt, dans une copie jetable du commit {head}.",
              "Runtime : confinement de verify.py (Seatbelt), réseau coupé, HOME temporaire, "
              "environnement minimal ; une réservation au governor par commande locale.",
              f"Délai : {proposal['timeout_seconds']} s par recette."]
    if proposal["vm_recipes"]:
        lines.append("Recettes en VM non exécutables par /setup (elles le seront par un run) : "
                     + ", ".join(proposal["vm_recipes"]) + ".")
    lines += ["Prérequis :"] + [f"  - {item}" for item in proposal["prerequisites"]]
    if proposal["content"] is None:
        lines.append(f"Fichier : {setup.CONFIG_PATH} conservé tel quel (rien à écrire).")
    else:
        verb = {"create": "serait créé", "replace_invalid": "serait REMPLACÉ (invalide)",
                "extend_existing": "serait complété"}[status]
        lines.append(f"Fichier : {setup.CONFIG_PATH} {verb} — seul chemin touché ; "
                     "différence proposée :")
        lines += [f"  {line}" for line in proposal["diff"]]
    lines += ["Limites :"] + [f"  - {item}" for item in proposal["limits"]]
    lines.append(f"Empreinte de la proposition : {proposal['signature']}")
    return lines


def result_lines(record: dict[str, Any]) -> list[str]:
    lines = [f"RÉSULTAT RÉEL (commit {str(record['head'])[:12]}, {record['at']})"]
    for entry in record["results"]:
        took = (f", {entry['elapsed_seconds']:.1f} s" if isinstance(
            entry.get("elapsed_seconds"), (int, float)) else "")
        code = f", code {entry['exit_code']}" if entry.get("exit_code") is not None else ""
        reason = f" — {entry['reason']}" if entry.get("reason") else ""
        lines.append(f"- {entry['id']} : {RESULT[entry['status']]}{code}{took}{reason}")
        if entry.get("explanation"):
            lines.append(f"    cause probable : {entry['explanation']}")
        if entry["status"] != "passed" and entry.get("output_tail"):
            tail = [line for line in entry["output_tail"].splitlines() if line.strip()][-6:]
            lines += [f"    | {line[:160]}" for line in tail]
    for identifier in record.get("not_run_vm") or []:
        lines.append(f"- {identifier} : non exécutée par /setup (VM)")
    return lines


def readiness_lines(items: list[dict[str, Any]], *, next_action: bool = True) -> list[str]:
    lines = ["ÉTAT DE PRÉPARATION (par usage ; aucun « prêt » global)"]
    for item in items:
        lines.append(f"- {USAGE[item['usage']]} : {STATE.get(item['state'], item['state'])}"
                     + (f" — {item['detail']}" if item.get("detail") else ""))
        if item.get("action"):
            lines.append(f"    action : {item['action']}")
    if not next_action:
        return lines
    blocked = next((item for item in items if item["usage"] == "write"
                    and item["state"] == "blocked"), None)
    recipes = next((item for item in items if item["usage"] == "recipes"), {})
    if blocked:
        lines.append(f"Prochaine action : {blocked.get('action') or 'voir ci-dessus'}.")
    elif recipes.get("action"):
        lines.append(f"Prochaine action : {recipes['action']}.")
    else:
        lines.append("Prochaine action : décris ton premier travail (ex. « ajoute … », "
                     "« corrige … ») ; il sera affiché et lancé seulement après ton « oui ».")
    return lines


def commit_lines() -> list[str]:
    return (["Les runs lisent la configuration COMMITÉE : avant le premier run d'écriture, "
             "commite ce seul fichier (Polvito ne le commite pas à ta place) :"]
            + [f"  {line}" for line in setup_run.commit_procedure()]
            + ["Ce commit de préparation est distinct d'un commit de livraison (/commit)."])
