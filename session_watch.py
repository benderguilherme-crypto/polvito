"""/watch et /stack dans `potato session` : surveiller une PR, lire une pile de PR.

/watch affiche un contrat (PR, commit épinglé, durée, actions autorisées) et ne
démarre qu'après « oui ». La surveillance tourne ensuite en arrière-plan
(`potato watch run`) ou ici avec `--ici` ; son état vit dans `runtime.db`. Elle
n'observe que : une correction n'est lancée que si le contrat porte un budget
/fix-ci, par le parcours /fix-ci lui-même ; publier et fusionner restent à
/publish et /merge.

/stack lit les PR ouvertes et leur ordre ; `/stack verify <N>` enregistre un
verdict tiré des preuves de Potato (vérifications réussies sur le commit exact et
commits tous livrés vérifiés), `/stack approve <N>` le verdict de l'opérateur.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pr_stack
import pr_watch
import session_forge as forge
import session_forge_merge as merges
from github_forge import CI_LABELS, SUCCESS, ForgeError
from session_intent import is_no, is_yes

KINDS = {"confirm_watch", "confirm_stack_approve"}
WATCH_USAGE = ("Usage : /watch <numéro de PR> [--duree 2h] [--intervalle 60] [--fix-ci <budget>]"
               " [--ici] · /watch (état) · /watch stop <id|PR> · /watch reprendre <id> [--ici]"
               " · /watch corriger <id>")
STACK_USAGE = "Usage : /stack · /stack verify <PR> · /stack approve <PR>"
ROOT = Path(__file__).resolve().parent


def spawn_runner(runtime_root: Path, watch_id: str) -> None:
    """Exécutant détaché : survit à la fermeture de la session."""

    logs = runtime_root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / f"watch-{watch_id[:8]}.log", "ab") as log:
        subprocess.Popen([sys.executable, str(ROOT / "potato.py"), "watch", "run", watch_id,
                          "--runtime-root", str(runtime_root)],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)


class WatchFlow:
    watch_spawner = staticmethod(spawn_runner)  # remplaçable en test
    watch_clock = staticmethod(pr_watch.utc_now)
    watch_sleep = None  # None : time.sleep

    def _repo(self) -> tuple[str, str]:
        return forge.github_remote(self.workspace)

    # --- /watch ------------------------------------------------------------------------

    def _watch_command(self, text: str) -> None:
        try:
            words = shlex.split(text)
        except ValueError:
            words = ["?"]
        try:
            if not words:
                watches = pr_watch.listing(self.database, self.workspace)
                lines = [line for watch in watches[-5:] for line in pr_watch.status_lines(
                    watch, clock=self.watch_clock)] or ["Aucune surveillance de PR. " + WATCH_USAGE]
                self.reply(lines, "forge", numbered=False)
            elif words[0] == "stop" and len(words) == 2:
                self._watch_stop(words[1])
            elif words[0] == "reprendre" and len(words) in {2, 3}:
                watch = self._find_watch(words[1])
                if watch["state"] != pr_watch.ACTIVE:
                    raise pr_watch.WatchRefused(pr_watch.status_lines(watch))
                self._watch_start(watch, here="--ici" in words[2:])
            elif words[0] == "corriger" and len(words) == 2:
                self._watch_fix(self._find_watch(words[1]))
            elif words[0].lstrip("#").isdigit():
                self._watch_prepare(int(words[0].lstrip("#")), words[1:])
            else:
                self.say(WATCH_USAGE)
        except (pr_watch.WatchRefused, forge.ForgeRefused) as refused:
            self.reply(refused.lines, "blocked", numbered=False)

    def _find_watch(self, key: str) -> dict[str, Any]:
        watches = pr_watch.listing(self.database, self.workspace)
        found = [item for item in watches if item["id"].startswith(key)
                 or (key.lstrip("#").isdigit() and item["number"] == int(key.lstrip("#"))
                     and item["state"] == pr_watch.ACTIVE)]
        if len(found) != 1:
            raise pr_watch.WatchRefused([f"Surveillance « {key} » introuvable ou ambiguë."])
        return found[0]

    def _watch_prepare(self, number: int, options: list[str]) -> None:
        duration, interval, budget, here = pr_watch.DEFAULT_DURATION, None, None, False
        while options:
            word = options.pop(0)
            if word in {"--duree", "--durée"} and options:
                duration = pr_watch.parse_duration(options.pop(0))
            elif word == "--intervalle" and options and options[0].isdigit():
                interval = int(options.pop(0))
            elif word == "--fix-ci" and options and options[0].isdigit():
                budget = int(options.pop(0))
                if not 1 <= budget <= merges.MAX_FIX_BUDGET:
                    raise pr_watch.WatchRefused([f"Budget /fix-ci entre 1 et "
                                                 f"{merges.MAX_FIX_BUDGET}."])
            elif word == "--ici":
                here = True
            else:
                raise pr_watch.WatchRefused([WATCH_USAGE])
        _, repo = self._repo()
        contract = pr_watch.plan_watch(
            self.forge_factory(repo), workspace=self.workspace, repo=repo, number=number,
            duration=duration, interval=interval or pr_watch.DEFAULT_INTERVAL,
            fix_budget=budget, published_number=self._published_number(repo))
        lines = pr_watch.describe(contract)
        frontier = self._frontier_note(repo, number)
        self._ask("\n".join([*frontier, *lines]),
                  {"kind": "confirm_watch", "contract": contract, "here": here,
                   "duration": contract["duration_seconds"]})

    def _published_number(self, repo: str) -> int | None:
        published = forge.latest(self.database, self.workspace, "publish", *merges.OPEN_STATES)
        return (published or {}).get("pr_number") if (published or {}).get("repo") == repo \
            else None

    def _frontier_note(self, repo: str, number: int) -> list[str]:
        try:
            chains = pr_stack.read(self.forge_factory(repo))
        except (ForgeError, AttributeError):
            return []
        for chain in chains:
            numbers = [pull["number"] for pull in chain]
            if number in numbers and numbers[0] != number:
                return [f"Note : la PR #{number} est au-dessus de la frontière #{numbers[0]} de "
                        "sa pile ; la frontière passe d'abord."]
        return []

    def _watch_answer(self, pending: dict[str, Any], message: str) -> bool:
        if pending["kind"] == "confirm_stack_approve":
            return self._stack_approve_answer(pending, message)
        if is_no(message):
            self.say("D'accord : aucune surveillance lancée.")
            return True
        if not is_yes(message):
            return False
        old = pending["contract"]
        try:
            from datetime import timedelta

            # Recalculé après le « oui » : un autre commit ou un autre état l'invalide.
            fresh = pr_watch.plan_watch(
                self.forge_factory(old["repo"]), workspace=self.workspace, repo=old["repo"],
                number=old["number"], duration=timedelta(seconds=old["duration_seconds"]),
                interval=old["interval"], fix_budget=old["fix_budget"],
                published_number=self._published_number(old["repo"]))
            if fresh != old:
                raise pr_watch.WatchRefused(["La confirmation de surveillance est périmée (la PR "
                                             "a changé). Redemande /watch."])
            watch, created = pr_watch.create(self.database, fresh, clock=self.watch_clock)
        except (pr_watch.WatchRefused, forge.ForgeRefused) as refused:
            self.reply(refused.lines, "blocked", numbered=False)
            return True
        if not created:
            self.say(f"Cette PR est déjà surveillée sur ce commit (id {watch['id'][:8]}) : "
                     "aucune seconde surveillance.")
        self._watch_start(watch, here=pending.get("here", False))
        return True

    def _watch_start(self, watch: dict[str, Any], *, here: bool) -> None:
        if not here:
            self.watch_spawner(self.runtime_root, watch["id"])
            self.say(f"Surveillance {watch['id'][:8]} lancée en arrière-plan sur la PR "
                     f"#{watch['number']}. /watch pour l'état ; elle survit à la fermeture.")
            return
        sleep = self.watch_sleep or __import__("time").sleep
        try:
            reason = pr_watch.run(self.database, watch["id"], self.forge_factory(watch["repo"]),
                                  clock=self.watch_clock, sleep=sleep,
                                  on_tick=lambda r, summary: self.say(f"  · {summary}"))
        except KeyboardInterrupt:
            self.say("Surveillance détachée (toujours active) : /watch reprendre "
                     f"{watch['id'][:8]}.")
            return
        if reason is None:
            self.say("Un autre exécutant tient déjà cette surveillance : aucun doublon.")
            return
        current = pr_watch.get(self.database, watch["id"])
        self.reply(pr_watch.status_lines(current, clock=self.watch_clock), "forge",
                   numbered=False)
        if reason == "red" and pr_watch.FIX in current["contract"]["actions"]:
            self._watch_fix(current)

    def _watch_stop(self, key: str) -> None:
        watch = self._find_watch(key)
        if pr_watch.stop(self.database, watch["id"], "cancelled", "demandé par l'utilisateur",
                         clock=self.watch_clock):
            self.say(f"Surveillance {watch['id'][:8]} annulée ; l'exécutant s'arrête à sa "
                     "prochaine lecture.")
        else:
            self.say(f"Surveillance {watch['id'][:8]} déjà arrêtée.")

    def _watch_fix(self, watch: dict[str, Any]) -> None:
        """Correction autorisée par le contrat : le parcours /fix-ci, une seule fois."""

        contract = watch["contract"]
        if pr_watch.FIX not in contract["actions"]:
            raise pr_watch.WatchRefused(["Ce contrat n'autorise pas de correction : /fix-ci "
                                         "<budget> la propose avec sa propre confirmation."])
        if watch["stop_reason"] != "red":
            raise pr_watch.WatchRefused(["Aucun échec CI constaté par cette surveillance : "
                                         "rien à corriger."])
        if any(item["kind"] == "fix_launched" for item in pr_watch.events(self.database,
                                                                            watch["id"])):
            raise pr_watch.WatchRefused(["La correction de cette surveillance a déjà été "
                                         "lancée : pas de second essai."])
        plan = merges.plan_fix(self.database, self.workspace, self.forge_factory,
                               contract["fix_budget"])
        if (plan["number"], plan["sha"]) != (watch["number"], watch["head_sha"]):
            raise pr_watch.WatchRefused(["La PR ou son commit ne sont plus ceux du contrat : "
                                         "correction refusée."])
        before = self.session.last_run_id
        self._launch(plan["instruction"], "bug-fix", writer=True, budget=plan["budget"],
                     exact=True, diagnostics=plan["diagnostics"])
        run_id = self.session.last_run_id
        if run_id and run_id != before:
            merges.record_fix(self.database, plan, merges._published(self.database,
                                                                      self.workspace))
            from contextlib import closing

            with closing(pr_watch._connect(self.database)) as connection:
                pr_watch._event(connection, watch["id"], self.watch_clock(), "fix_launched",
                                {"run_id": run_id, "budget": plan["budget"]})
            self.say("Correction lancée sous le contrat de surveillance. /commit puis /publish "
                     "restent à toi ; /watch à nouveau sur le nouveau commit.")
        else:
            self.say("Aucun run de correction n'a démarré : aucun tour n'est compté.")

    # --- /stack ------------------------------------------------------------------------

    def _stack_command(self, text: str) -> None:
        words = text.split()
        try:
            remote, repo = self._repo()
            hub = self.forge_factory(repo)
            if not words:
                chains = pr_stack.evaluate(self.database, repo, pr_stack.read(hub))
                self.reply(pr_stack.render(repo, chains), "forge", numbered=False)
            elif words[0] in {"verify", "approve"} and len(words) == 2 \
                    and words[1].lstrip("#").isdigit():
                self._stack_verdict(words[0], int(words[1].lstrip("#")), remote, repo, hub)
            else:
                self.say(STACK_USAGE)
        except (pr_stack.StackRefused, forge.ForgeRefused) as refused:
            self.reply(refused.lines, "blocked", numbered=False)
        except ForgeError as error:
            self.reply([f"Lecture GitHub impossible : {error}"], "blocked", numbered=False)

    def _stack_approve_answer(self, pending: dict[str, Any], message: str) -> bool:
        if is_no(message):
            self.say("D'accord : aucun verdict enregistré.")
            return True
        if not is_yes(message):
            return False
        try:
            hub = self.forge_factory(pending["repo"])
            pull = next((item for item in hub.open_pulls()
                         if item["number"] == pending["number"]), None)
            pull = pr_stack.live(hub, pull) if pull else None
            patch = pr_stack.patch_id(self.workspace, pending["remote"], pull) if pull else None
            if pull is None or (pull["head_sha"], pull["base_sha"], patch) != (
                    pending["head_sha"], pending["base_sha"], pending["patch"]):
                self.reply(["La PR a changé (ou n'est plus ouverte) depuis la question : aucun "
                            "verdict enregistré. Redemande /stack approve."], "blocked",
                           numbered=False)
                return True
            pr_stack.record_verdict(self.database, pending["repo"], pull, patch, pr_stack.PASS,
                                    "opérateur", ["attesté par l'opérateur (« oui »)"])
        except (pr_stack.StackRefused, forge.ForgeRefused) as refused:
            self.reply(refused.lines, "blocked", numbered=False)
            return True
        except ForgeError as error:
            self.reply([f"Lecture GitHub impossible : {error}"], "blocked", numbered=False)
            return True
        self.reply([f"Verdict PASS enregistré pour la PR #{pending['number']} (opérateur) : "
                    f"tête {pull['head_sha'][:12]}, patch-id {patch[:12]}. Il sera périmé dès "
                    "que la tête ou la base change."], "forge", numbered=False)
        return True

    def _stack_verdict(self, mode: str, number: int, remote: str, repo: str, hub: Any) -> None:
        pull = next((item for item in hub.open_pulls() if item["number"] == number), None)
        if pull is None:
            raise pr_stack.StackRefused([f"PR #{number} introuvable parmi les PR ouvertes."])
        pull = pr_stack.live(hub, pull)
        patch = pr_stack.patch_id(self.workspace, remote, pull)
        if mode == "approve":
            # Attestation humaine : jamais sans une question à laquelle l'utilisateur
            # répond (par le canal, il faut son code de confirmation).
            self._ask(f"Attester toi-même la PR #{number} (tête {pull['head_sha'][:12]}, base "
                      f"{pull['base_sha'][:12]}, patch-id {patch[:12]}) comme vérifiée ? Ce "
                      "verdict lève la garde de pile de /merge pour ce patch. (oui/non)",
                      {"kind": "confirm_stack_approve", "number": number, "repo": repo,
                       "remote": remote, "head_sha": pull["head_sha"],
                       "base_sha": pull["base_sha"], "patch": patch})
            return
        else:
            ci = dict(hub.comments_checks({"head_sha": pull["head_sha"]}))
            reasons = []
            if ci.get("sha") != pull["head_sha"] or ci.get("state") != SUCCESS:
                reasons.append(f"vérifications {CI_LABELS.get(ci.get('state'), 'inconnues')} "
                               f"sur {pull['head_sha'][:12]}")
            base = forge._git(self.workspace, "merge-base", pull["base_sha"], pull["head_sha"])
            _, uncovered = forge.covered_commits(self.database, self.workspace, base,
                                                 pull["head_sha"])
            reasons += uncovered
            verdict = pr_stack.FAIL if reasons else pr_stack.PASS
            source = "preuves Potato"
            reasons = reasons or ["vérifications réussies et commits tous livrés vérifiés"]
        pr_stack.record_verdict(self.database, repo, pull, patch, verdict, source, reasons)
        self.reply([f"Verdict {verdict} enregistré pour la PR #{number} ({source}) : tête "
                    f"{pull['head_sha'][:12]}, base {pull['base_sha'][:12]}, patch-id "
                    f"{patch[:12]}.", *[f"  {item}" for item in reasons],
                    "Il sera périmé dès que la tête ou la base de la PR change."],
                   "forge", numbered=False)
