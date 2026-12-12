"""/benchmark, /perf-issue, /hillclimb dans `potato session` (commande `potato perf`).

- /benchmark [--compare REF …] [--protocol ID] : MESURE SEULEMENT. Protocole et
  nombre de commandes affichés, un « oui », puis mesures confinées. Aucun modèle.
- /perf-issue --budget N <symptôme> : LECTURE SEULE. Un « oui » pour le contrôle de
  connexion et l'appel d'analyse ; une commande de mesure (déclarée ou proposée) n'est
  lancée qu'après un second « oui » qui l'a montrée.
- /hillclimb --budget N [--cycles C] [--minutes M] [--protocol ID] <objectif> : PEUT
  ÉCRIRE dans des clones isolés. Préparer, lancer tous les cycles, appliquer : trois
  « oui » distincts ; /commit, /publish et /merge gardent les leurs.
"""

from __future__ import annotations

import subprocess
import uuid
from typing import Any

import autonomous as auto
import session_bridge as bridge
import session_methods as methods
from session_store import contains_secret

CLIMB_OPTIONS = {"--budget": (1, None), "--cycles": (1, auto.MAX_CYCLES),
                 "--minutes": (1, auto.MAX_MINUTES)}
USAGE = {
    "benchmark": "Usage : /benchmark [--compare REF …] [--protocol ID] — mesure seulement, "
                 "rien n'est écrit.",
    "perf-issue": "Usage : /perf-issue --budget N <symptôme> — lecture seule.",
    "hillclimb": "Usage : /hillclimb --budget N [--cycles C] [--minutes M] [--protocol ID] "
                 "<objectif> — écrit seulement dans des clones isolés.",
}
KINDS = {"confirm_benchmark", "confirm_perf_issue", "confirm_perf_measure",
         "confirm_hillclimb_prepare", "confirm_hillclimb_run"}


def parse(text: str, numeric: dict[str, tuple[int, int | None]],
          textual: set[str]) -> tuple[dict[str, Any], str, str | None]:
    """(options, reste, erreur) ; options en tête. Une option textuelle répétable
    (--compare) s'accumule en liste."""

    words, values, index = text.split(), {}, 0
    while index < len(words) and words[index].startswith("--"):
        name = words[index]
        if name not in numeric and name not in textual:
            return values, "", f"option inconnue : {name}."
        if index + 1 >= len(words):
            return values, "", f"{name} attend une valeur."
        value = words[index + 1]
        key = name.removeprefix("--")
        if name in numeric:
            low, high = numeric[name]
            if not value.isdigit() or int(value) < low or (high and int(value) > high):
                return values, "", f"{name} attend un entier ({low} à {high or '…'})."
            values[key] = int(value)
        elif key == "compare":
            values.setdefault("compare", []).append(value)
        else:
            values[key] = value
        index += 2
    rest = text.split(None, index)[index] if index < len(words) else ""
    return values, rest.strip(), None


class PerformanceFlow:
    performance_launcher = None  # remplaçable en test : (arguments, on_interrupt)

    def _perf(self, arguments: list[str], on_interrupt: Any = None) -> Any:
        if self.performance_launcher is not None:
            return self.performance_launcher(arguments, on_interrupt)
        return bridge.child(self.runtime_root, ["perf", *arguments], on_interrupt)

    def _head(self) -> str | None:
        found = subprocess.run(["git", "-C", str(self.workspace), "rev-parse", "HEAD"],
                               capture_output=True, text=True, check=False)
        return found.stdout.strip() if found.returncode == 0 else None

    def _performance_command(self, key: str, text: str) -> None:
        if self._budget_refuses(f"/{key}"):
            return
        if contains_secret(text):
            self.say("Ton message semble contenir un secret : je ne l'envoie nulle part. "
                     "Reformule sans la valeur sensible.")
            return
        {"benchmark": self._benchmark_command, "perf-issue": self._perf_issue_command,
         "hillclimb": self._hillclimb_command}[key](text)

    # --- /benchmark ---------------------------------------------------------------------

    def _benchmark_command(self, text: str) -> None:
        import performance_command as perf
        import performance_protocol as protocol_module

        options, rest, problem = parse(text, {}, {"--compare", "--protocol"})
        if problem or rest:
            self.say((problem or "") + " " + USAGE["benchmark"])
            return
        head = self._head()
        if head is None:
            self.say("Ce dossier n'est pas un dépôt Git : rien à mesurer.")
            return
        try:
            protocol, source = perf.resolve_protocol(
                self.workspace, head, perf._recipes(self.workspace, head),
                runtime_root=self.runtime_root, protocol_from=options.get("protocol"))
        except auto.AutonomousRefused as error:
            self.reply([f"{error.detail}. Rien n'a été mesuré."], "blocked", numbered=False)
            return
        compare = options.get("compare", [])
        runs = (1 + len(compare)) * (protocol["warmup"] + protocol["repetitions"])
        lines = ["MESURE SEULEMENT (/benchmark) : aucun modèle, rien n'est écrit.",
                 *protocol_module.lines(protocol, base_commit=head,
                                        workspace=str(self.workspace), source=source),
                 f"Variantes comparées : {', '.join(compare) or 'aucune (référence seule)'}",
                 f"Commandes : {runs} mesures confinées en alternance, plus les contrôles "
                 "fonctionnels de chaque version. Les modifications non commitées ne sont "
                 "pas mesurées."]
        self.reply(lines, "performance:contract", numbered=False)
        self._ask("Je lance ces mesures ? (oui/non)",
                  {"kind": "confirm_benchmark", "base": head, "compare": compare,
                   "protocol": options.get("protocol")})

    def _benchmark_run(self, pending: dict[str, Any]) -> None:
        import performance_command as perf
        from performance_view import benchmark_lines

        if self._head() != pending["base"]:
            self.reply(["HEAD a changé depuis l'affichage du protocole : rien n'a été mesuré. "
                        "Redemande /benchmark."], "blocked", numbered=False)
            return
        report_id = str(uuid.uuid4())
        try:
            self._perf(["benchmark", "--workspace", str(self.workspace), "--report-id",
                        report_id, "--expected-base", pending["base"], "--quiet-report",
                        *sum((["--compare", ref] for ref in pending["compare"]), []),
                        *(["--protocol-from", pending["protocol"]]
                          if pending.get("protocol") else [])])
        except SystemExit:
            pass  # l'issue est relue dans le rapport enregistré
        try:
            report = perf.load_report(self.runtime_root, report_id)
        except auto.AutonomousRefused:
            self.reply(["Mesure non faite (voir le message ci-dessus). Rien n'a été écrit."],
                       "blocked", numbered=False)
            return
        self.reply(benchmark_lines(report), "performance:benchmark", numbered=False)

    # --- /perf-issue --------------------------------------------------------------------

    def _perf_issue_command(self, text: str) -> None:
        options, symptom, problem = parse(text, {"--budget": (2, None)}, set())
        if problem or "budget" not in options or not symptom:
            self.say((problem or "") + " " + USAGE["perf-issue"])
            return
        if not self._ensure_pool():
            return
        self._ask(f"Diagnostic de performance (lecture seule) : « {symptom} ». 1 contrôle de "
                  "connexion puis 1 appel de modèle qui lit le code, comptés dans ton plafond "
                  f"de {options['budget']}. Rien n'est exécuté ni écrit. Je lance ? (oui/non)",
                  {"kind": "confirm_perf_issue", "symptom": symptom,
                   "budget": options["budget"]})

    def _perf_issue_run(self, pending: dict[str, Any]) -> None:
        import performance_command as perf
        from performance_view import issue_lines

        head = self._head()
        report_id = str(uuid.uuid4())
        self.say("Profils autorisés : " + self._pool_text(self.session.pool))
        try:
            self._perf(["issue", "prepare", pending["symptom"], "--workspace",
                        str(self.workspace), "--models", ",".join(self.session.pool),
                        "--budget", str(pending["budget"]), "--report-id", report_id,
                        *(["--expected-base", head] if head else []), "--quiet-report",
                        *bridge.preference_arguments(self.runtime_root,
                                                     self.preference_snapshot())])
        except SystemExit:
            pass
        try:
            report = perf.load_report(self.runtime_root, report_id)
        except auto.AutonomousRefused:
            self.reply(["Diagnostic non fait (voir le message ci-dessus)."], "blocked",
                       numbered=False)
            return
        self.reply(issue_lines(report), "performance:issue", numbered=False)
        protocol = report.get("protocol")
        if protocol:
            runs = protocol["warmup"] + protocol["repetitions"]
            self._ask(f"Je mesure la base avec cette commande ({runs} exécutions confinées, "
                      "plus les contrôles fonctionnels) ? Rien n'est écrit. (oui/non)",
                      {"kind": "confirm_perf_measure", "report_id": report_id})

    def _perf_measure(self, report_id: str) -> None:
        import performance_command as perf
        from performance_view import issue_lines

        try:
            self._perf(["issue", "measure", "--report-id", report_id, "--quiet-report"])
        except SystemExit:
            pass
        report = perf.load_report(self.runtime_root, report_id)
        self.reply(issue_lines(report), "performance:issue", numbered=False)
        import performance_protocol as protocol_module

        objective = (report.get("answer") or {}).get("proposed_objective") or "<objectif>"
        # Protocole déclaré : /hillclimb le relit lui-même ; proposé : il faut le citer.
        cited = ("" if report.get("protocol_source") == protocol_module.PROTOCOL_PATH
                 else f"--protocol {report_id} ")
        self.say(f"Pour essayer une amélioration bornée : /hillclimb --budget N {cited}"
                 f"{objective}")

    # --- /hillclimb ---------------------------------------------------------------------

    def _hillclimb_command(self, text: str) -> None:
        options, objective, problem = parse(text, CLIMB_OPTIONS, {"--protocol"})
        if problem or "budget" not in options or not objective:
            self.say((problem or "") + " " + USAGE["hillclimb"])
            return
        if not self._ensure_pool() or not self._ready_to_write("feature"):
            return
        self._ask(f"Amélioration mesurée : « {objective} ». D'abord je prépare le contrat : "
                  "protocole relu au commit de base (rien n'est exécuté) et 1 contrôle de "
                  f"connexion du rédacteur, compté dans ton plafond de {options['budget']}. "
                  f"Base {self.checked_base[:12]}. Je prépare ? (oui/non)",
                  {"kind": "confirm_hillclimb_prepare", "objective": objective,
                   "budget": options["budget"], "cycles": options.get("cycles", 2),
                   "minutes": options.get("minutes", auto.DEFAULT_MINUTES),
                   "protocol": options.get("protocol")})

    def _hillclimb_prepare(self, pending: dict[str, Any]) -> None:
        from performance_view import plan_lines

        if not self._ready_to_write("feature"):
            return
        plan_id = str(uuid.uuid4())
        try:
            self._perf(["hillclimb", "prepare", pending["objective"], "--workspace",
                        str(self.workspace), "--models", ",".join(self.session.pool),
                        "--budget", str(pending["budget"]), "--cycles",
                        str(pending["cycles"]), "--minutes", str(pending["minutes"]),
                        "--plan-id", plan_id, "--expected-base", self.checked_base, "--quiet",
                        *(["--protocol-from", pending["protocol"]]
                          if pending.get("protocol") else []),
                        *bridge.preference_arguments(self.runtime_root,
                                                     self.preference_snapshot())])
        except SystemExit:
            pass
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused:
            self.reply(["Préparation refusée (voir le message ci-dessus). Rien n'a été "
                        "écrit."], "blocked", numbered=False)
            return
        self.reply(plan_lines(plan, self.runtime_root), "performance:plan", numbered=False)
        if plan.state != auto.PREPARED:
            return
        self._ask(f"Je lance jusqu'à {plan.cycles} cycle(s) avec {plan.writer['profile']}, "
                  f"depuis {plan.base_commit[:12]}, sous ces plafonds et ce protocole ? Ce « oui "
                  "» vaut pour tous les cycles, dans des clones isolés ; l'application au "
                  "dépôt te sera demandée à part. (oui/non)",
                  {"kind": "confirm_hillclimb_run", "plan_id": plan_id})

    def _hillclimb_run(self, plan_id: str) -> None:
        try:
            plan = auto.load_plan(self.runtime_root, plan_id)
        except auto.AutonomousRefused as error:
            self.say(f"{error.detail}. Rien n'a été lancé.")
            return
        if plan.state != auto.PREPARED:
            self.say(f"Ce contrat est à l'état {plan.state} : rien n'a été lancé.")
            return
        if not self._ready_to_write("feature"):
            return
        if self.checked_base != plan.base_commit:
            self.reply([f"HEAD ({str(self.checked_base)[:12]}) n'est plus la base du contrat "
                        f"({plan.base_commit[:12]}). Rien n'a été lancé."], "blocked",
                       numbered=False)
            return
        target = self._supervise(
            methods.resolve("hillclimb"), plan.objective, plan.objective,
            self.session.last_run_id, writer=False,
            start=lambda: self._perf(["hillclimb", "run", "--plan-id", plan_id],
                                     self.interrupt))
        if target:
            # Gain confirmé et vérifié : l'application reste une décision à part.
            self._autonomous_followup(target)

    # --- réponses -----------------------------------------------------------------------

    def _performance_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est lancé ni écrit."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        kind = pending["kind"]
        if kind == "confirm_benchmark":
            self._benchmark_run(pending)
        elif kind == "confirm_perf_issue":
            self._perf_issue_run(pending)
        elif kind == "confirm_perf_measure":
            self._perf_measure(pending["report_id"])
        elif kind == "confirm_hillclimb_prepare":
            self._hillclimb_prepare(pending)
        else:
            self._hillclimb_run(pending["plan_id"])
        return True
