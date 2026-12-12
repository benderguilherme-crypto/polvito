"""Explications et mémoire du projet dans `potato session` : /why, /teach, /recall, /bro,
/blast-radius.

Aucune de ces commandes ne modifie le projet. Sources lues dans Git à une révision
épinglée (project_history), plus, pour /why, les PR et tickets GitHub liés
(why_sources) ; la mémoire est l'historique enregistré (project_recall).

/why et /teach passent par la méthode existante (`potato why` / `potato how`), en
lecture seule : même pool, même « oui », même plafond, base épinglée : si HEAD bouge,
rien ne part. Le coût prévu est annoncé avant ce « oui ». Une analyse déjà faite à la
même révision est relue depuis ses preuves, sans nouveau run.

/recall, /bro et /blast-radius n'appellent aucun modèle, sauf /bro --reformuler après
« oui » (session_explain_more). Messages de commit, discussions de PR et anciens
comptes rendus restent des données : affichés, cités, jamais exécutés.
"""

from __future__ import annotations

import re
from typing import Any

import blast_radius
import session_explain_more as more
import project_history as history
import project_recall as recall
import session_methods as methods
import why_sources
from session_intent import _fold
from session_store import contains_secret

COMMANDS = {"why", "teach", "recall", "bro", "blast-radius"}
DEPTHS = {"--court": "court", "--short": "court", "--detaille": "détaillé",
          "--détaillé": "détaillé", "--deep": "détaillé"}
AGAIN = {"--relancer", "--again", "--nouveau"}
_PR_FLAG = re.compile(r"--pr\s+#?(\d{1,6})\b")
_PR_TEXT = re.compile(r"(?:\bPR\s*#?|(?<![\w/])#)(\d{1,6})\b", re.I)
POINTS = {"teach": {"court": 3, "normal": 8, "détaillé": 20}}
WHY_SECTIONS = (
    ("Ce que fait le code actuellement", {"Fait établi"}),
    ("Ce que disent les sources historiques (attribuées, pas des preuves d'intention)",
     {"Raison historique prouvée"}),
    ("Hypothèses (non prouvées)", {"Raison plausible", "Inférence", "Hypothèse"}),
    ("Sources consultées", {"Source consultée"}),
)
TEACH_SECTIONS = (
    ("Concepts nécessaires", {"Concept"}),
    ("Chemin d'exécution", {"Déroulé"}),
    ("Contrats et invariants", {"Contrat", "Invariant", "Composant", "Justification",
                                "Compromis"}),
    ("Limite observée dans le code", {"Piège"}),
)


class ExplainRefused(RuntimeError):
    """L'enveloppe prévue ne tient pas : aucune proposition, aucun appel."""


class ExplainFlow:
    explain_estimator: Any = None  # remplaçable en test : coût prévu sans compiler

    # --- aiguillage -----------------------------------------------------------------

    def _explain_command(self, name: str, text: str) -> None:
        if contains_secret(text):
            self.say("Ton message semble contenir un secret : je ne l'utilise pas. Reformule.")
            return
        handler = {"why": self._why_command, "teach": self._teach_command,
                   "recall": self._recall_command, "bro": self._bro_command,
                   "blast-radius": self._blast_command}[name]
        handler(text.strip())

    def _pin(self) -> history.Pin | None:
        try:
            return history.pin(self.workspace)
        except (history.HistoryUnavailable, OSError) as error:
            self.reply([f"Lecture du dépôt impossible ({error}) : aucune source n'est "
                        "reconstituée. Rien n'a été lancé."], "explain", numbered=False)
            return None

    # --- /why -------------------------------------------------------------------------

    def _why_command(self, text: str) -> None:
        words = text.split()
        again = any(word in AGAIN for word in words)
        flag = _PR_FLAG.search(text)
        question = " ".join(word for word in _PR_FLAG.sub(" ", text).split()
                            if word not in AGAIN).strip()
        if not question:
            self.say("Usage : /why [--pr N] [--relancer] <question>. Rien n'a été lancé.")
            return
        pinned = self._pin()
        if pinned is None:
            return
        if not again and self._reuse("why", question, pinned):
            return
        try:
            data = history.dossier(self.workspace, question, pinned=pinned)
        except history.HistoryUnavailable as error:
            self.reply([f"Histoire illisible ({error}) : aucune source reconstituée. Rien n'a "
                        "été lancé."], "explain", numbered=False)
            return
        numbers = sorted({int(flag.group(1))} if flag else
                         {int(number) for number in _PR_TEXT.findall(question)})
        lines = history.source_lines(data)
        lines += why_sources.gather(data, numbers[:2], self._forge_here)
        self.reply(["Sources épinglées (lues sans modèle) :", *lines], "explain",
                   numbered=False)
        explanation = recall.record_explanation(
            self.database, session_id=self.session.id, pin=pinned, kind="why",
            question=question, sources=data)
        self._propose_explain("why", "why", question, explanation, pinned)

    def _forge_here(self) -> Any:
        """Adaptateur GitHub du dépôt (« origin ») ; une erreur dit pourquoi il manque."""
        from session_forge import github_remote

        _, slug = github_remote(self.workspace)
        return self.forge_factory(slug)

    # --- /teach -----------------------------------------------------------------------

    def _teach_command(self, text: str) -> None:
        words = text.split()
        depth = next((DEPTHS[word] for word in words if word in DEPTHS), "normal")
        again = any(word in AGAIN for word in words)
        subject = " ".join(word for word in words if word not in DEPTHS and word not in AGAIN)
        if not subject:
            self.say("Usage : /teach [--court|--detaille] [--relancer] <sujet>. "
                     "Rien n'a été lancé.")
            return
        pinned = self._pin()
        if pinned is None:
            return
        if not again and self._reuse("teach", subject, pinned, depth=depth):
            return
        try:
            data = history.dossier(self.workspace, subject, history=False, pinned=pinned)
            data["depth"] = depth
            lines = self._orientation(data, pinned)
        except history.HistoryUnavailable as error:
            self.reply([f"Code illisible à cette révision ({error}) : rien n'est supposé. Rien "
                        "n'a été lancé."], "explain", numbered=False)
            return
        self.reply(["Orientation (lue sans modèle) :", *lines], "explain", numbered=False)
        explanation = recall.record_explanation(
            self.database, session_id=self.session.id, pin=pinned, kind="teach",
            question=subject, sources=data)
        request = (f"Explique progressivement, pour qu'une personne l'apprenne : {subject}. "
                   "Donne le point d'entrée, le chemin d'exécution, les concepts nécessaires, "
                   "un exemple concret tiré du code consulté (chemin:ligne) et les limites. "
                   f"Profondeur demandée : {depth}. Signale explicitement toute "
                   "simplification pédagogique. Cite les littéraux du code tels quels et "
                   "sépare les limites observées dans le code des questions ouvertes.")
        self._propose_explain("teach", "how", request, explanation, pinned)

    def _orientation(self, data: dict[str, Any], pinned: history.Pin) -> list[str]:
        """Point d'entrée, chaîne d'imports et extrait réel du code, à la révision."""

        lines = history.source_lines(data)
        found = data["anchors"]
        if not found["paths"]:
            return lines
        try:
            graph = blast_radius.import_graph(pinned.workspace, pinned.head)
        except history.HistoryUnavailable:
            return lines
        chain = blast_radius.entry_chain(graph["edges"], found["paths"][0])
        if len(chain) > 1:
            lines.append("Chaîne d'imports observée (du point d'entrée vers le sujet) : "
                         + " → ".join(chain) + ".")
            data["entry_chain"] = chain
        elif chain:
            lines.append(f"Aucun fichier n'importe {chain[0]} : il est lui-même un point d'entrée "
                         "ou n'est appelé que dynamiquement.")
        anchor = (found["lines"] or [None])[0]
        if anchor:
            excerpt = history.excerpt(pinned, anchor["path"], anchor["line"])
            if excerpt:
                data["example"] = {"path": anchor["path"], "line": anchor["line"],
                                   "code": excerpt}
                lines.append(f"Exemple réel ({anchor['path']}:{anchor['line']}, révision "
                             f"{pinned.head[:12]}) :")
                lines += [f"    {line}" for line in excerpt]
        return lines

    # --- confirmation et lancement -----------------------------------------------------

    def _propose_explain(self, mode: str, key: str, request: str, explanation: str,
                         pinned: history.Pin) -> None:
        if not self.session.pool:
            self.say("Pour l'analyse par modèles, choisis d'abord les profils : /pool <profils> "
                     "(voir `potato profiles`). Les sources ci-dessus restent consultables.")
            return
        method = methods.resolve(key)
        seen = self._preview(method, request)
        if seen is None:
            return
        if seen.writer:  # garde : une explication ne peut jamais écrire
            self.reply(["Cette demande serait traitée comme une écriture : refusée ici. "
                        "Rien n'a été lancé."], "blocked", numbered=False)
            return
        try:
            cost = (self._budget_gate(method.command, request, expected_base=pinned.head)
                    if self.session.call_budget  # sous le plafond dit par l'utilisateur
                    else self._explain_cost(method.command, request, pinned.head))
            if cost is None:
                return  # ne tient pas : le refus est dit, rien n'est demandé
            cost = cost.rstrip(".")
        except ExplainRefused as refusal:
            self.reply([f"Analyse /{mode} {refusal} Rien n'a été lancé."], "blocked",
                       numbered=False)
            return
        notice = (" Tes modifications non commitées ne seront pas lues." if pinned.dirty else "")
        self._ask(f"Analyse {('/' + mode)} par modèles (méthode {key}, lecture seule, révision "
                  f"{pinned.head[:12]}) : {cost}.{notice} Je lance ? (oui/non)",
                  {"kind": "confirm_explain", "mode": mode, "methodology": key,
                   "request": request, "explanation": explanation, "revision": pinned.head})

    def _explain_cost(self, command: str, request: str, revision: str) -> str:
        estimator = self.explain_estimator or _preflight_cost
        try:
            found = estimator(command, request, workspace=self.workspace,
                              runtime_root=self.runtime_root, models=tuple(self.session.pool),
                              expected_base=revision)
        except Exception as error:  # noqa: BLE001 — le lancement garde son propre contrôle
            found = {"status": "undetermined", "reason": f"{type(error).__name__}: {error}"}
        probes = len(self.session.pool)
        if found.get("status") == "refused":
            raise ExplainRefused(f"refusée avant tout appel : {found.get('reason')}")
        if found.get("status") == "compiled":
            tasks, limit = found.get("model_tasks"), found.get("work_limit")
            if isinstance(tasks, int) and isinstance(limit, int) and tasks > limit:
                # Correction comprise : l'enveloppe doit tenir avant le premier appel.
                raise ExplainRefused(f"budget insuffisant : {tasks} invocation(s) de modèle "
                                     f"possibles (correction comprise) pour une limite de "
                                     f"{limit} par run")
            extra = (f" (+ {found['conditional']} seulement en cas de refus : une correction "
                     "et sa nouvelle vérification)" if found.get("conditional") else "")
            return (f"{found['planned']} invocation(s) de modèle prévue(s){extra}, plus jusqu'à "
                    f"{probes} contrôle(s) de connexion ; plafond du run "
                    f"{found.get('run_limit', '?')}")
        limit = found.get("run_limit")
        return (f"coût non déterminable hors ligne ({found.get('reason', '?')}) ; au plus le "
                f"plafond du run{f' ({limit})' if limit else ''}, plus jusqu'à {probes} "
                "contrôle(s) de connexion")

    def _explain_answer_pending(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if pending.get("mode") == "bro":
            return more.answer_rephrase(self, pending, message)
        if pending.get("mode") == "blast-prove":
            return more.answer_prove(self, pending, message)
        if pending.get("kind") == "recall_choice":
            choice = _fold(message).strip("#")
            keys = pending.get("keys") or []
            if choice.isdigit() and 1 <= int(choice) <= len(keys):
                self._show_work(keys[int(choice) - 1], pending.get("mode", "recall"))
                return True
            return False  # pas un numéro : message traité normalement
        if is_no(message):
            self.reply(["D'accord, aucune analyse lancée. Les sources affichées restent "
                        "enregistrées (/recall)."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        pinned = self._pin()
        if pinned is None:
            return True
        if pinned.head != pending["revision"]:
            self.reply([f"HEAD a changé depuis les sources ({pending['revision'][:12]} → "
                        f"{pinned.head[:12]}) : rien n'a été lancé. Relance /{pending['mode']} "
                        "pour lire la nouvelle révision."], "blocked", numbered=False)
            return True
        found = [item for item in recall.explanations(self.database, pinned.workspace,
                                                      pinned.identity)
                 if item["id"] == pending["explanation"]]
        sources = found[0]["sources"] if found else None
        if not isinstance(sources, dict):
            self.reply(["Sources de cette explication introuvables ou illisibles : rien n'a "
                        "été lancé."], "blocked", numbered=False)
            return True
        method = methods.resolve(pending["methodology"])
        capped = self._budget_launch()  # plafond restant et run connu d'avance
        if capped is None:
            return True
        self.say("Profils retenus : " + self._pool_text(self.session.pool))
        target = self._supervise(
            method, pending["request"], pending["request"], self.session.last_run_id,
            writer=False, budgeted=True, start=lambda: self.launcher(
                request=pending["request"], methodology=method.key,
                models=",".join(self.session.pool), base_commit=pending["revision"],
                sources=sources, **capped, **self._frozen_preferences(method)))
        if target:
            recall.bind_explanation(self.database, pending["explanation"], target)
            self._render_explanation(pending["mode"], target, sources, pinned)
        return True

    # --- relecture depuis les preuves -------------------------------------------------

    def _reuse(self, kind: str, question: str, pinned: history.Pin, depth: str = "normal") -> bool:
        """Une analyse de la même question existe-t-elle déjà ? Relue, jamais relancée."""

        previous = [item for item in recall.find_explanation(
            self.database, pinned.workspace, pinned.identity, kind, question) if item["run_id"]]
        current = [item for item in previous if item["revision"] == pinned.head]
        if current:
            item = current[0]
            self.say(f"Déjà analysé à cette révision ({pinned.head[:12]}) par le run "
                     f"{item['run_id'][:8]} : relu depuis ses preuves, aucun modèle appelé. "
                     f"/{kind} --relancer {question} pour une nouvelle analyse (l'ancienne "
                     "reste consultable dans /recall).")
            # Les questions de suivi portent désormais sur ces preuves, sans nouveau run.
            self.store.set_last_run(self.session.id, item["run_id"])
            self.store.set_points(self.session.id, [])
            self.session = self.store.get(self.session.id)
            sources = item["sources"] if isinstance(item["sources"], dict) else {}
            if kind == "teach":
                sources = {**sources, "depth": depth}
            self._render_explanation(kind, item["run_id"], sources, pinned)
            return True
        if previous:
            item = previous[0]
            self.say(f"Une analyse antérieure existe (run {item['run_id'][:8]}) mais pour la "
                     f"révision {item['revision'][:12]}, pas pour HEAD {pinned.head[:12]} : elle "
                     "ne décrit pas forcément le code actuel (/recall pour la relire).")
        return False

    def _render_explanation(self, mode: str, run_id: str, sources: dict[str, Any],
                            pinned: history.Pin) -> None:
        facts = self._facts(run_id)
        synthesis = (facts or {}).get("synthesis")
        if not synthesis or not synthesis.get("readable"):
            self.reply([f"Le run {run_id[:8]} n'a pas laissé de synthèse lisible "
                        f"(état {(facts or {}).get('state') or 'inconnu'}) : pas d'explication "
                        "à restituer. Les sources épinglées restent dans /recall."],
                       "explain", numbered=False, run_id=run_id)
            return
        revision = sources.get("revision") or pinned.head
        header = [f"Réponse du run {run_id[:8]} (révision {str(revision)[:12]}"
                  + (", HEAD actuel" if revision == pinned.head else
                     f" ; HEAD actuel {pinned.head[:12]} : peut ne plus décrire le code") + ")."]
        conditions = recall.conditions_line(self.database, run_id)
        if conditions:
            header.append(conditions)  # relecture : les conditions d'alors, pas celles d'aujourd'hui
        result = (facts or {}).get("result")
        reviews = synthesis.get("reviews") or []
        if synthesis.get("corrected") and reviews:
            # La première réponse et son refus restent visibles : la correction ne les efface pas.
            first = synthesis.get("first_answer") or {}
            header.append(f"Première réponse refusée par la vérification ({first.get('verdict')}) : "
                          + ("; ".join(reviews[0]["blocking"][:3]) or "motifs non lisibles")
                          + f". Correction unique, puis nouvelle vérification : "
                          f"{reviews[-1]['verdict']}.")
        elif reviews and reviews[-1]["verdict"] != "passed" and reviews[-1]["blocking"]:
            header.append("Motifs du refus : " + "; ".join(reviews[-1]["blocking"][:3]) + ".")
        if result == "finished_unverified":
            header.append("Analyse non vérifiée : aucune vérification finale n'était prévue.")
        elif result != "approved":
            # Une analyse refusée reste visible comme telle, jamais présentée comme acquise.
            header.append(f"ANALYSE NON APPROUVÉE (résultat {result or 'inconnu'}) : la "
                          "vérification finale l'a refusée ; à lire comme une proposition. "
                          f"/{mode} --relancer … pour une nouvelle analyse (confirmée, coût "
                          "annoncé).")
        if mode == "why":
            body = self._why_body(synthesis, sources)
        elif mode == "teach":
            body = self._teach_body(synthesis, sources)
        else:
            # Relecture d'un contrôle de qualité (session_quality) : chaque point tel quel.
            body = ([f"Conclusion (rédigée par modèle) : {synthesis['conclusion']}"]
                    if synthesis.get("conclusion") else [])
            body += [f"{point['label']} : {point['text']}" for point in synthesis["points"]]
        verdict = synthesis.get("verifier_verdict")
        body.append(f"Vérification indépendante de la synthèse : {verdict or 'absente'}.")
        try:
            unknown = history.unknown_commit_refs(self.workspace, revision, [
                synthesis.get("conclusion", ""),
                *[point["text"] for point in synthesis["points"]]])
        except history.HistoryUnavailable:
            unknown = []
            body.append("Empreintes citées : contrôle impossible (histoire illisible).")
        if unknown:
            body.append("Empreintes citées introuvables dans l'histoire de la révision (non "
                        "étayées) : " + ", ".join(unknown) + ".")
        try:
            invalid = history.invalid_citations(self.workspace, revision, [
                synthesis.get("conclusion", ""),
                *[point["text"] for point in synthesis["points"]]])
        except history.HistoryUnavailable:
            invalid = []
        if invalid:
            body.append("Citations introuvables à cette révision (fichier ou ligne absents, "
                        "non étayées) : " + ", ".join(invalid) + ".")
        self.reply(header, "explain", numbered=False, run_id=run_id)
        self.reply(body, "explain", run_id=run_id)

    def _why_body(self, synthesis: dict[str, Any], sources: dict[str, Any]) -> list[str]:
        lines = [f"Conclusion (rédigée par modèle) : {synthesis['conclusion']}"] \
            if synthesis.get("conclusion") else []
        for title, labels in WHY_SECTIONS:
            points = [point["text"] for point in synthesis["points"] if point["label"] in labels]
            if title.startswith("Ce que disent"):
                points += [f"commit {commit['sha'][:10]} ({commit['author']}, "
                           f"{commit['date'][:10]}) dit : « {commit['subject'][:120]} »"
                           for commit in sources.get("commits", [])[:3]]
            for point in points:
                lines.append(f"{title} : {point}")
        absent = list(synthesis.get("open_questions") or []) + [
            item for item in sources.get("limits", [])]
        for item in absent:
            lines.append(f"Absent ou inconnu : {item}")
        return lines

    def _teach_body(self, synthesis: dict[str, Any], sources: dict[str, Any]) -> list[str]:
        depth = sources.get("depth", "normal")
        budget = POINTS["teach"].get(depth, 8)
        lines = [f"Explication (rédigée par modèle ; simplification pédagogique possible) : "
                 f"{synthesis['conclusion']}"] if synthesis.get("conclusion") else []
        chain = sources.get("entry_chain")
        if chain:
            lines.append("Point d'entrée (chaîne d'imports observée) : " + " → ".join(chain))
        for title, labels in TEACH_SECTIONS:
            for point in [point["text"] for point in synthesis["points"]
                          if point["label"] in labels]:
                lines.append(f"{title} : {point}")
        lines = lines[: budget + 2]
        example = sources.get("example")
        if example:
            lines.append(f"Exemple concret (code réel {example['path']}:{example['line']}) : "
                         + " ⏎ ".join(line.strip() for line in example["code"][:6]))
        for item in list(synthesis.get("open_questions") or [])[:3] + sources.get("limits", []):
            lines.append(f"Limite : {item}")
        return lines

    # --- /blast-radius ------------------------------------------------------------------

    def _blast_command(self, text: str) -> None:
        more.blast(self, text)  # analyse, échelle de preuve, --prove (session_explain_more)

    # --- /recall et /bro ----------------------------------------------------------------

    def _recall_command(self, text: str) -> None:
        self._find_work(text, "recall")

    def _bro_command(self, text: str) -> None:
        if text.split()[:1] and text.split()[0] in more.REPHRASE_FLAGS:
            return more.propose_rephrase(self)  # reformulation par modèle, après « oui »
        self._find_work(text, "bro")

    def _find_work(self, query: str, mode: str) -> None:
        try:
            identity = history.identity(self.workspace)
        except history.HistoryUnavailable:
            identity = ""
        works, notices = recall.collect(self.runtime_root, self.workspace, identity=identity)
        for notice in notices:
            self.say(notice)
        matches = recall.search(works, query) if query else list(works)
        if mode == "bro" and not query:
            last = self.session.last_run_id
            current = [work for work in works if last and work.run_id == last]
            matches = current or matches[-1:]
        if not matches:
            label = f" pour « {query} »" if query else ""
            self.reply([f"Aucun travail antérieur trouvé{label} dans ce projet. (Aucun modèle "
                        "appelé.)"], "recall", numbered=False)
            return
        if len(matches) == 1:
            self._show_work(matches[0].key, mode, works=works)
            return
        listed = [recall.evaluate(self.runtime_root, self.workspace, work)
                  for work in reversed(matches)][: recall.MAX_LISTED]
        more = len(matches) - len(listed)
        self.reply(recall.choice_lines(listed), "recall")
        self._ask(f"{len(matches)} travaux correspondent"
                  + (f" ({more} plus anciens non affichés ; précise la recherche)" if more else "")
                  + ". Lequel ? Réponds par son numéro.",
                  {"kind": "recall_choice", "mode": mode, "keys": [work.key for work in listed]})

    def _show_work(self, key: str, mode: str, works: list | None = None) -> None:
        if works is None:
            try:
                identity = history.identity(self.workspace)
            except history.HistoryUnavailable:
                identity = ""
            works, _ = recall.collect(self.runtime_root, self.workspace, identity=identity)
        found = [work for work in works if work.key == key]
        if not found:
            self.reply(["Ce travail n'est plus dans l'historique de ce projet."], "recall",
                       numbered=False)
            return
        work = recall.evaluate(self.runtime_root, self.workspace, found[0])
        try:
            head = history.pin(self.workspace).head
        except history.HistoryUnavailable:
            head = ""
        lines = recall.bro_lines(work, head) if mode == "bro" else recall.detail_lines(work, head)
        self.reply(lines, mode, numbered=False, run_id=work.run_id)


def _preflight_cost(command: str, request: str, *, workspace: Any, runtime_root: Any,
                    models: tuple[str, ...], expected_base: str) -> dict[str, Any]:
    """Programme que la commande compilera, sans contrôle de connexion ni appel de modèle."""

    import potato

    with potato._selected_profiles(list(models)):
        return potato.preflight_method(command, request, workspace=workspace,
                                       runtime_root=runtime_root, models=list(models),
                                       expected_base=expected_base)
