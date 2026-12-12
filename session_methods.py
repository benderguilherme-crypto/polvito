"""Méthodes lançables depuis `potato session` : noms, commandes réelles, aperçu sans modèle.

Chaque méthode correspond à une commande `potato` existante (même sélection de
modèles, mêmes contrôles, mêmes budgets). L'aperçu rejoue la décision
déterministe de SuperMode que la commande prendra : il dit, sans appel de
modèle, quelle méthodologie s'appliquera, si elle écrit, et refuse ce qui
partirait vers un moteur absent ou une demande ambiguë.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Method:
    key: str            # nom dans la session (/how, /mission…)
    command: str        # commande `potato` réellement lancée
    summary: str        # une ligne pour /help et la confirmation
    mission: bool = False


METHODS = {
    "how": Method("how", "how", "comprendre comment fonctionne le code (lecture seule)"),
    "why": Method("why", "why", "cause ou raison : histoire Git épinglée, puis analyse "
                  "(lecture seule)"),
    "architecture": Method("architecture", "architecture",
                           "proposer une architecture (lecture seule)"),
    "review": Method("review", "review", "relire un changement (lecture seule)"),
    "arena": Method("arena", "arena", "comparer des APPROCHES : propositions jugées, puis "
                    "un seul rédacteur si la demande est une modification ; --implementations "
                    "N : comparer N IMPLÉMENTATIONS écrites et vérifiées, une retenue"),
    # Parcours architecture, lecture seule, options comparables (voir session_planning).
    "sketch": Method("sketch", "architecture", "LECTURE SEULE : 2 ou 3 options "
                     "d'architecture comparables, compromis, risques, recommandation"),
    # Contrôle d'un plan avant de l'engager (voir session_planning, plan_review).
    "validate-plan": Method("validate-plan", "validate-plan", "vérifier un plan avant de "
                            "l'engager (plan Polvito : contrôle préalable réel, sans modèle ; "
                            "plan libre : + un examen par modèle)"),
    "feature": Method("feature", "feature", "ajouter une fonctionnalité (écriture vérifiée)"),
    "bug-fix": Method("bug-fix", "bug-fix", "corriger un bug (écriture vérifiée)"),
    "refactoring": Method("refactoring", "refactoring", "restructurer du code (écriture vérifiée)"),
    "mission": Method("mission", "run", "mener un objectif en plusieurs étapes (potato run)",
                      mission=True),
    # Préparation puis exécution par `potato swarm-write` (voir session_swarm).
    "swarm": Method("swarm", "swarm-write", "plusieurs rédacteurs en parallèle, chacun dans "
                    "son clone, résultat assemblé puis vérifié"),
    # Contrat (critères vérifiables, plafonds) préparé puis confirmé une fois pour
    # tous les cycles : `potato autonomous-run` (voir session_autonomous).
    "autonomous-run": Method("autonomous-run", "autonomous-run",
                             "objectif mené en cycles vérifiés dans des clones isolés, "
                             "jusqu'à preuve ou plafond"),
    # Plusieurs objectifs, une vue commune (voir session_orchestrate).
    "orchestrate": Method("orchestrate", "orchestrate",
                          "plusieurs objectifs (dépendances, décisions, budget commun)"),
    # Performance (`potato perf`, voir session_performance) : protocole de mesure figé.
    "benchmark": Method("benchmark", "perf", "MESURE SEULEMENT : référence ou variantes "
                        "existantes au protocole déclaré ; aucun modèle, rien d'écrit"),
    "perf-issue": Method("perf-issue", "perf", "LECTURE SEULE : diagnostic d'une lenteur "
                         "et travail borné proposé ; une commande proposée ne tourne "
                         "qu'après ton « oui »"),
    "hillclimb": Method("hillclimb", "perf", "PEUT ÉCRIRE (clones isolés) : variantes "
                        "mesurées au protocole figé ; seul un gain vérifié est livrable"),
}
# Méthodes qui ont leur propre chemin de préparation et de confirmation.
DEDICATED = {"swarm", "autonomous-run", "orchestrate", "benchmark", "perf-issue",
             "hillclimb", "sketch", "validate-plan"}
ALIASES = {"run": "mission", "fix": "bug-fix", "bugfix": "bug-fix", "refactor": "refactoring",
           "architect": "architecture", "interrogate": "review"}
BLOCKED_MODES = {
    "program_workflow_external_capability": "moteur absent",
    "catalogued/not_implemented_runtime": "non implémenté",
}
# Playbooks sans moteur dont l'usage passe par une commande GitHub de la session.
COVERED_BY = {"opening-a-pr": "usage couvert par /publish",
              "babysit": "usage couvert par /watch (surveillance continue : observer ; corriger "
                         "seulement avec un budget /fix-ci écrit dans le contrat)",
              "shipping": "usage couvert par /merge, une PR à la fois, dans l'ordre de /stack"}


def resolve(name: str) -> Method | None:
    return METHODS.get(ALIASES.get(name, name))


@dataclass(frozen=True)
class Preview:
    method: Method
    methodology: str | None
    writer: bool
    ready: bool
    lines: list[str] = field(default_factory=list)


def preview(method: Method, request: str) -> Preview:
    """Décision que la commande prendra pour cette demande ; aucun modèle, aucune écriture."""

    import potato
    from methodology import MethodologyCatalog
    from supermode import SuperMode

    catalog = MethodologyCatalog(potato.ROOT)
    if method.mission:
        decision = SuperMode(catalog).plan(request)
    else:
        explicit = potato.MODERN_METHOD_COMMANDS[method.command][0]
        decision = SuperMode(catalog).plan(request, explicit_methodology=explicit,
                                           selection_source="explicit")
    selected = decision.selected_methodology
    if decision.state != "ready" or not selected:
        candidates = sorted({str(item.get("methodology")) for item in
                             decision.as_dict().get("rejected_alternatives") or ()
                             if isinstance(item, dict) and item.get("methodology")})
        lines = ["Polvito ne sait pas quelle méthode appliquer à cette demande "
                 f"({decision.state}). Rien n'a été lancé."]
        if candidates:
            lines.append("Méthodes possibles : " + ", ".join(candidates) + ".")
        lines.append("Précise avec une commande explicite (/how, /why, /architecture, "
                     "/review, /arena, /feature, /bug-fix, /refactoring, /mission).")
        return Preview(method, selected, False, False, lines)
    entry = catalog.resolve(selected)
    if selected == "orchestrate" and method.key != "orchestrate":
        return Preview(method, selected, False, False, [
            "Cette demande relève de l'orchestration de plusieurs objectifs : prépare-les avec "
            "/orchestrate add …, puis /orchestrate start --budget N ; le contrat est affiché "
            "avant ton « oui ». Rien n'a été lancé."])
    if selected in {"perf-issue", "hillclimb"}:
        return Preview(method, selected, selected == "hillclimb", False, [
            "Cette demande relève de la performance : /benchmark mesure seulement, "
            "/perf-issue --budget N <symptôme> diagnostique en lecture seule, /hillclimb "
            "--budget N <objectif> essaie des améliorations mesurées. Chacun affiche son "
            "protocole et ses plafonds avant ton « oui ». Rien n'a été lancé."])
    if selected == "autonomous-run":
        return Preview(method, selected, True, False, [
            "Cette demande relève du mode autonome : il se lance avec /autonomous-run "
            "--budget N <objectif>, qui affiche ses critères de réussite, son périmètre et "
            "ses plafonds avant ton « oui ». Rien n'a été lancé."])
    if decision.runtime_status != "executable":
        return Preview(method, selected, entry.execution_role == "writer", False, [
            f"Cette demande relève de « {selected} », dont le moteur d'exécution manque "
            f"dans Polvito ({decision.runtime_status}). Rien n'a été lancé."])
    return Preview(method, selected, entry.execution_role == "writer", True)


def blocked_methods() -> list[str]:
    """Méthodologies du catalogue qui ne peuvent pas réellement s'exécuter."""

    import potato
    from methodology import MethodologyCatalog

    catalog = MethodologyCatalog(potato.ROOT)
    found = []
    for name in catalog.method_names():
        try:
            entry = catalog.resolve(name)
        except Exception:  # noqa: BLE001 — une entrée illisible n'est pas annoncée lançable
            continue
        if (entry.kind == "playbook" and entry.execution_mode in BLOCKED_MODES
                and name not in DEDICATED):
            covered = f" ; {COVERED_BY[name]}" if name in COVERED_BY else ""
            found.append(f"{name} ({BLOCKED_MODES[entry.execution_mode]}{covered})")
    return sorted(found)


def help_text() -> str:
    lines = [
        "Préparer le projet : /setup [--command \"…\"] — ce qui est prêt, ce qui bloque, "
        "recettes proposées puis exécutées et enregistrées après ton « oui »",
        "Choisir des outils : /outils [--decouvrir] <besoin> — plateformes, outils et "
        "combinaisons comparés avec leurs preuves ; rien n'est installé ni connecté",
        "Utiliser des outils : /outils-executer <mission> — plan montré, un « oui », étapes "
        "locales confinées puis résultat vérifié ; une installation est demandée à part",
        "Parle normalement. Exemples :",
        "  analyse comment … fonctionne    lance /how (lecture seule, après ton « oui »)",
        "  cherche pourquoi …              lance /why",
        "  construis … / corrige …         lance un run d'écriture (vérifié, puis appliqué)",
        "  résume-moi ça                   répond depuis les preuves du dernier run, sans rien lancer",
        "  pourquoi … ?                    explique les décisions réellement enregistrées",
        "  corrige le point 2              nouveau run relié au précédent (point de ma dernière liste)",
        "  où en est-on ?                  état de la session et du dernier run",
        "  commite la livraison            commite la dernière livraison vérifiée (après ton « oui »)",
        "Lancer une méthode (toujours confirmée par un « oui ») :",
    ]
    for method in METHODS.values():
        usage = ("/mission [--budget N] <objectif>" if method.mission
                 else "/swarm --write --budget N <obj.>" if method.key == "swarm"
                 else "/autonomous-run --budget N <obj.>" if method.key == "autonomous-run"
                 else "/orchestrate add … ; start" if method.key == "orchestrate"
                 else "/benchmark [--compare REF]" if method.key == "benchmark"
                 else "/perf-issue --budget N <sympt.>" if method.key == "perf-issue"
                 else "/hillclimb --budget N <obj.>" if method.key == "hillclimb"
                 else "/sketch [--options 2|3] <problème>" if method.key == "sketch"
                 else "/validate-plan <plan|--budget N texte>" if method.key == "validate-plan"
                 else "/arena <demande>" if method.key == "arena"
                 else f"/{method.key} <demande>")
        lines.append(f"  {usage:<34}{method.summary}")
    lines.append("  /arena --implementations N --budget B <obj.>  N solutions écrites dans "
                 "des clones isolés, vérifiées, comparées sur leurs preuves ; une retenue")
    lines += ["Comparer, répartir, optimiser :",
              "  comparer des approches        /arena <demande> (propositions, un seul rédacteur)",
              "  comparer des implémentations  /arena --implementations N (N codes vérifiés)",
              "  répartir un travail           /swarm --write (parties différentes, assemblées)",
              "  optimiser une solution        /hillclimb (variantes mesurées au protocole)"]
    lines.append("  alias : /run = /mission, /fix = /bug-fix, /refactor = /refactoring")
    try:
        blocked = blocked_methods()
    except Exception:  # noqa: BLE001 — l'aide ne bloque jamais la session
        blocked = []
    if blocked:
        lines.append("Catalogue sans moteur (non lançables) : " + ", ".join(blocked))
    lines += ["Expliquer et retrouver (ne modifient jamais le projet) :",
              "  /why [--pr N] <question>          histoire Git épinglée, PR et tickets GitHub "
              "liés (données non fiables, carte des sources), puis analyse why par modèles "
              "après ton « oui » (coût annoncé)",
              "  /teach [--court|--detaille] <sujet>  point d'entrée, chaîne d'imports et "
              "exemple réel, puis explication how par modèles après ton « oui »",
              "  /blast-radius <modification> [--prove <commande>]  liens observés, "
              "conséquences probables, niveau de preuve ; --prove exécute la commande sur "
              "une copie de HEAD après « oui » (sans modèle)",
              "  /recall [recherche]               travaux antérieurs du projet : proposé, "
              "exécuté, vérifié, appliqué, commité (sans modèle)",
              "  /bro [sujet]                      résumé en sept lignes au plus (sans modèle)",
              "  /bro --reformuler                 redit le dernier message en langage simple "
              "(1 appel de modèle, après « oui »)",
              "Qualité du code (sans modèle d'abord ; modèles et écriture après « oui ») :",
              *("  " + text for text in _quality_help()),
              "Préférences (texte et portée confirmés par « oui », sans modèle) :",
              "  /preferences [add [--global] <texte> | edit <n> <texte> | disable <n> | "
              "delete <n> | history <n>]",
              "  disable / delete : la préférence n'agit plus sur les nouveaux travaux ; elle "
              "est invalidée, pas effacée, et reste lisible dans /preferences history",
              "  /correct <n>: <texte>              corrige une préférence (trace conservée)",
              "  /correct classes | controle <n> [--fautif <sha>] <commande> | regle <n> | "
              "ecrire <n>  erreurs répétées ; un contrôle n'est retenu que s'il échoue sur le "
              "commit fautif et réussit sur HEAD (exécution confinée après « oui »)",
              "  /reflect [accepter <n> | noter <n>]  préférences, contrôles possibles et "
              "consignes répétées, avec nature, base et sources ; écrit après « oui »",
              "  /automate-me [preparer <n> | skill [nom]]  parcours existants pour les "
              "travaux répétés ; brouillon de skill <nom>-mode écrit après « oui »",
              "Commandes :",
              "  /setup  /status  /runs  /report  /resume  /pause  /cancel  /commit [\"message\"]  "
              "/pool [profils]", "  /new  /help  /exit",
              "Pause pendant un run : Ctrl+C = pause demandée (la tâche en cours se termine, "
              "aucune nouvelle ne part) ; Ctrl+C encore = arrêt immédiat. /resume reprend "
              "sans rejouer les tâches terminées.",
              "Depuis un autre terminal : potato pause <run|mission> --runtime-root <dossier>.",
              "GitHub (après /commit) : /publish [branche-cible] pousse la branche et ouvre la "
              "PR ; /pr lit ses vérifications ; /fix-ci <budget> lance une correction bug-fix "
              "bornée ; /merge fusionne après une confirmation distincte.",
              "Surveillance et pile : /watch <PR> [--duree 2h] [--fix-ci <budget>] [--ici] "
              "surveille une PR sur son commit exact (arrière-plan, /watch stop) ; /stack "
              "affiche l'ordre des PR dépendantes, /stack verify|approve <PR> enregistre un "
              "verdict lié au patch-id ; /merge refuse une PR hors de l'ordre de la pile."]
    return "\n".join(lines)


def parse_mission_arguments(text: str) -> tuple[str, int | None, str | None]:
    """`[--budget N] <objectif>` : objectif, budget éventuel, erreur lisible."""

    words = text.split()
    budget = None
    if words[:1] == ["--budget"]:
        if len(words) < 2 or not words[1].isdigit() or int(words[1]) < 1:
            return "", None, "--budget attend un nombre entier d'invocations (≥ 1)."
        budget = int(words[1])
        text = text.split(None, 2)[2] if len(words) > 2 else ""
    return text.strip(), budget, None


def describe(preview_: Preview, budget: int | None) -> str:
    """« un run how », « un run arena (méthodologie feature) », « une mission (…) »."""

    if preview_.method.mission:
        total = budget or 10
        return (f"une mission (potato run, méthode retenue : {preview_.methodology}, budget "
                f"{total} invocations dont 2 réservées à la vérification)")
    if preview_.methodology and preview_.methodology != preview_.method.key:
        return f"un run {preview_.method.key} (méthodologie {preview_.methodology})"
    return f"un run {preview_.method.key}"


def _quality_help() -> list[str]:
    from session_quality import HELP

    return [HELP[name] for name in ("visual-parity", "no-comments", "bugbot", "unslop")]
