"""Lancer une méthode ou une mission depuis `potato session` : aperçu, confirmation, lancement.

Branché sur `PotatoSession`. Rien n'est exécuté ici : la commande `potato`
existante part dans un processus enfant (session_bridge). Chaque lancement
attend un « oui » à la demande affichée telle quelle ; les contrôles d'écriture
(commit propre, vérification déclarée, livraisons intégrées, base épinglée)
s'appliquent seulement quand la décision de Potato écrit.
"""

from __future__ import annotations

from typing import Any

import session_bridge as bridge
import session_context as context
import session_methods as methods
from session_intent import Intent, classify
from session_store import contains_secret, find_launched_run


class LaunchFlow:
    # --- demandes ----------------------------------------------------------------------

    def _method_command(self, key: str, text: str) -> None:
        """`/how …`, `/mission [--budget N] …` : même chemin qu'une demande reconnue."""

        method = methods.resolve(key)
        if method.key == "swarm":
            self._swarm_command(text)  # deux confirmations propres (session_swarm)
            return
        if method.key == "autonomous-run":
            self._autonomous_command(text)  # contrat puis un « oui » (session_autonomous)
            return
        if method.key == "orchestrate":
            self._orchestrate_command(text)  # brouillon, contrat, un « oui » (session_orchestrate)
            return
        if method.key in {"benchmark", "perf-issue", "hillclimb"}:
            self._performance_command(method.key, text)  # protocole affiché (session_performance)
            return
        if method.key == "arena" and text.split()[:1] in (["--implementations"], ["--show"],
                                                          ["--launch"]):
            self._competing_command(text)  # N solutions écrites et vérifiées (session_competing)
            return
        if method.key in {"sketch", "validate-plan"}:
            self._planning_command(method.key, text)  # lecture seule (session_planning)
            return
        budget = None
        if method.mission:
            text, budget, problem = methods.parse_mission_arguments(text)
            if problem:
                self.say(problem + " Rien n'a été lancé.")
                return
        if not text.strip():
            usage = "/mission [--budget N] <objectif>" if method.mission else f"/{method.key} <demande>"
            self.say(f"Usage : {usage}. Rien n'a été lancé.")
            return
        point = classify(text).point
        self._action(Intent("action", method.key, text, point=point), budget=budget)

    def _action(self, intent: Intent, budget: int | None = None) -> None:
        if contains_secret(intent.text):
            self.say("Ton message semble contenir un secret : je ne l'envoie à aucun modèle. "
                     "Reformule sans la valeur sensible.")
            return
        message = intent.text
        if intent.point:
            points = self.session.points
            if not 1 <= intent.point <= len(points):
                self._ask(f"Ma dernière réponse n'a pas de point {intent.point}. "
                          "Que faut-il changer exactement ?", {"kind": "reformulate"})
                return
            message = f"{message} — point {intent.point} : « {points[intent.point - 1]} »"
        elif self._maybe_offer_interview(message, intent.name, budget):
            return  # nouveau projet peu détaillé : approfondir reste facultatif
        self._confirm(message, intent.name, budget=budget)

    # --- confirmation ------------------------------------------------------------------

    def _preview(self, method: methods.Method, request: str) -> methods.Preview | None:
        try:
            seen = methods.preview(method, request)
        except Exception as error:  # noqa: BLE001 — sans décision lisible, rien ne part
            self.reply([f"Décision de Polvito impossible à établir ({type(error).__name__} : "
                        f"{error}). Rien n'a été lancé."], "blocked", numbered=False)
            return None
        if not seen.ready:
            self.reply(seen.lines, "blocked", numbered=False)
            return None
        return seen

    def _confirm(self, message: str, key: str, lead: str = "",
                 budget: int | None = None) -> None:
        """Aucun lancement sans un « oui » explicite à une demande affichée telle quelle."""

        method = methods.resolve(key)
        if method is None:
            self.say(f"Méthode inconnue ({key}). /help liste les méthodes lançables.")
            return
        if method.key == "swarm":  # jamais par la confirmation générique
            self.say("Écriture parallèle : /swarm --write --budget N <objectif>.")
            return
        if method.key == "autonomous-run":
            self.say("Mode autonome : /autonomous-run --budget N <objectif>.")
            return
        if method.key == "orchestrate":
            self.say("Orchestration : /orchestrate add … puis /orchestrate start --budget N.")
            return
        if method.key in {"benchmark", "perf-issue", "hillclimb"}:
            self.say(methods.METHODS[method.key].summary + " : "
                     + {"benchmark": "/benchmark [--compare REF]",
                        "perf-issue": "/perf-issue --budget N <symptôme>",
                        "hillclimb": "/hillclimb --budget N <objectif>"}[method.key] + ".")
            return
        if method.mission and self._budget_refuses("Une mission"):
            return
        # Création d'un produit : outils comparés et proposés, joints à la demande montrée.
        message = self._with_tool_choice(message, method)
        parent = self.session.last_run_id
        # Montrée et confirmée telle qu'elle partira : demande, puis contexte repris du
        # run précédent. Recalculée au lancement : la moindre différence est refusée.
        request = self._compose(message, parent, method)
        seen = self._preview(method, request)
        if seen is None:
            return
        if seen.writer:
            if not self._ready_to_write(seen.methodology):
                return
            effect = ("La mission peut écrire dans un clone isolé ; l'intégration au dépôt "
                      "reste ta décision." if method.mission else
                      "Le résultat vérifié te sera montré (fichiers, diff, tests, relecture) ; "
                      "rien n'est écrit dans le dépôt avant ton « oui » d'application."
                      if getattr(self, "hold_delivery", False) else
                      "Il pourra modifier le dépôt s'il est vérifié et approuvé.")
            effect += self._prohibitions_text(request)
        else:
            changed = bridge.read_blockers(self.workspace)
            if changed:
                shown = ", ".join(changed[:6]) + (" …" if len(changed) > 6 else "")
                self.reply([f"{lead}Analyse impossible pour l'instant : des fichiers suivis "
                            f"sont modifiés sans commit ({shown}), et Polvito n'analyse qu'un "
                            "dépôt propre. Si c'est la dernière livraison, dis « commite la "
                            "livraison » (/commit, avec ton « oui »), puis redis ta demande. "
                            "Rien n'a été lancé."], "blocked", numbered=False)
                return
            effect = " ".join(bridge.readonly_notice(self.workspace))
        if self.session.call_budget:
            # Coût sous le plafond de l'utilisateur, dit avant toute question (pré-vol :
            # aucun appel) ; s'il ne tient pas, rien n'est demandé ni lancé.
            cost = self._budget_gate(method.command, request,
                                     expected_base=self.checked_base if seen.writer else None)
            if cost is None:
                return
            effect = f"{effect} {cost}".strip()
        link = f", suite du run {parent[:8]}" if parent else ""
        if not seen.writer and not method.mission and getattr(self, "_consulting", False) \
                and self._take_read_allowance() is not None:
            # Lecture autorisée d'avance par l'utilisateur : annoncée, décomptée, sans
            # question. Une écriture ou une mission ne passe jamais par ici.
            left = (self.session.read_allowance or {}).get("remaining", 0)
            self.say(f"{lead}Lecture lancée sur ton autorisation d'avance (reste {left}) : "
                     f"{methods.describe(seen, budget)}{link} : « {request} ». {effect}")
            self.store.add_turn(self.session.id, "potato", "decision",
                                f"lecture autorisée d'avance (reste {left}) : {request}")
            before = self.session.last_run_id
            self._launch(message, method.key, writer=False, budget=budget, confirmed=request)
            self.session = self.store.get(self.session.id)
            if self.session.last_run_id == before:
                self._refund_read_allowance()  # rien n'a tourné : la lecture est rendue
                self.say("Aucune analyse n'a tourné : l'autorisation de lecture est rendue "
                         f"(reste {(self.session.read_allowance or {}).get('remaining', 0)}).")
            return
        pending = {"kind": "confirm_action", "message": message, "request": request,
                   "methodology": method.key, "writer": seen.writer, "budget": budget}
        if getattr(self, "_pending_decision", None) is not None:
            pending["decision"] = self._pending_decision  # l'option retenue que ce « oui » vise
        if getattr(self, "_inferred_choice", None) is not None:
            pending["choice"] = dict(self._inferred_choice)  # enregistrée par ce « oui » seul
        self._ask(f"{lead}Je lance {methods.describe(seen, budget)}{link} : « {request} ». "
                  f"{effect} Je lance ? (oui/non)", pending)

    def _prohibitions_text(self, request: str) -> str:
        """Interdictions de la demande telles que Potato les appliquera (sans modèle)."""

        from mission_constraints import protected_by_mission

        if not self.checked_base:
            return ""
        found = protected_by_mission(request, self.workspace, self.checked_base)
        parts = [f"« {item.clause} » protège {', '.join(item.paths[:4])}"
                 + (" …" if len(item.paths) > 4 else "") for item in found.prohibitions]
        parts += [f"« {item} » ne désigne aucun fichier connu : l'écriture sera refusée"
                  for item in found.unresolved]
        parts += [f"« {item['clause']} » : fonctionnalité à conserver, contrôlée par la "
                  "relecture indépendante (aucun fichier verrouillé)"
                  for item in found.obligations if item.get("proof") == "conformity_review"]
        return (" Interdictions appliquées : " + " ; ".join(parts) + ".") if parts else ""

    # --- lancement ---------------------------------------------------------------------

    def _launch(self, message: str, key: str, *, writer: bool | None = None,
                budget: int | None = None, exact: bool = False,
                diagnostics: list | None = None, confirmed: str | None = None) -> None:
        """``exact`` : la demande confirmée part telle quelle, sans contexte ajouté ;
        ``diagnostics`` : données CI non fiables, jointes à part (ci_diagnostics) ;
        ``confirmed`` : demande complète montrée avec la question, seule autorisée."""
        method = methods.resolve(key)
        if method is None or method.key in methods.DEDICATED:  # lancements propres
            self.say(f"Méthode non lançable ici ({key}) : rien n'a été lancé.")
            return
        if not self.session.pool:
            try:
                pool, source = self.pool_resolver()
            except Exception as error:  # noqa: BLE001 — refus du choix : rien n'est lancé
                self.say(f"Choix des modèles refusé : {error}. Rien n'a été lancé. "
                         "Utilise /pool <profils> (voir `potato profiles`).")
                return
            self.store.set_pool(self.session.id, pool, source)
            self.store.add_turn(self.session.id, "potato", "decision",
                                f"modèles autorisés : {', '.join(pool)}")
            self.session = self.store.get(self.session.id)
        parent = self.session.last_run_id
        request = message if exact else self._compose(message, parent, method)
        if confirmed is not None and request != confirmed:
            self.reply(["Le contexte repris du run précédent a changé depuis ta "
                        "confirmation. Rien n'a été lancé : redis-moi ta demande pour voir "
                        "la nouvelle version complète."], "blocked", numbered=False)
            return
        seen = self._preview(method, request)  # redécidé : rien ne part sur une décision périmée
        if seen is None:
            return
        if writer is not None and seen.writer != writer:
            self.reply(["La décision de Polvito a changé depuis ta confirmation (lecture ↔ "
                        "écriture). Rien n'a été lancé : redis-moi ta demande."],
                       "blocked", numbered=False)
            return
        if seen.writer:
            if not self._ready_to_write(seen.methodology):  # recontrôlé juste avant de démarrer
                return
        else:
            self.checked_base = None  # une lecture ne s'épingle sur aucune base
        capped = self._budget_launch()  # plafond restant et run connu d'avance
        if capped is None:
            return
        if capped:
            budget = capped["budget"] if budget is None else min(budget, capped["budget"])
            self.say(f"Plafond transmis au governor : {budget} appel(s) au plus pour ce run, "
                     "contrôles de connexion compris.")
        # Choix visible avant le lancement ; /pool le corrige pour les prochains runs.
        self.say("Profils retenus : " + self._pool_text(self.session.pool))
        self._supervise(
            method, message, request, parent, writer=seen.writer, budgeted=True,
            start=lambda: self.launcher(
                request=request, methodology=method.key,
                models=",".join(self.session.pool), base_commit=self.checked_base,
                **({"budget": budget} if budget is not None else {}),
                **({"run_id": capped["run_id"]} if capped else {}),
                **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                # Préférences actives figées au lancement : le run les garde à la reprise.
                **self._frozen_preferences(method)))

    def _supervise(self, method: Any, message: str, request: str, parent: str | None, *,
                   writer: bool, start: Any, budgeted: bool = False) -> str | None:
        """Lancement suivi : trace écrite avant, Ctrl+C = pause, run relié, /commit proposé.

        ``budgeted`` : le lancement transmet le plafond de l'utilisateur ; sous plafond,
        tout autre lancement (mode dédié) est refusé ici, avant de partir."""

        if not budgeted and self._budget_refuses(f"Ce mode (/{method.key})"):
            return None

        launch_id = self.store.record_launch(
            self.session.id, parent_run_id=parent, user_message=message, request=request,
            methodology=method.key,
        )
        launched = self.store.connection.execute(
            "SELECT launched_at FROM potato_session_runs WHERE launch_id = ?", (launch_id,)
        ).fetchone()[0]
        known = self._known_runs()
        outcome = "finished"
        # Ctrl+C pendant le run : pause demandée sur le run (ou la mission) lancé.
        self.interrupt = bridge.pause_hook(
            self.runtime_root, lambda: self._find_launched(method.key, request, launched, known),
            self.say, self.pauser)
        try:
            start()
        except KeyboardInterrupt:
            outcome = "interrupted"
            self.say("\nRun interrompu. Tape /resume pour le reprendre, /status pour l'état.")
        except SystemExit as stop:
            outcome = f"stopped:{stop.code}"
        except Exception as error:  # noqa: BLE001 — refus de routage ou de modèle : la session continue
            outcome = "refused"
            detail = getattr(error, "detail", None) or str(error)
            self.say(f"Run non lancé : {detail}")
        finally:
            self.interrupt = None
            target = self._find_launched(method.key, request, launched, known)
            if target and self.store.bind_run(launch_id, target):
                self.store.set_last_run(self.session.id, target)
                self.store.set_points(self.session.id, [])  # les points visaient l'ancien run
            else:
                target = None
            self.store.set_outcome(launch_id, outcome)
            self.session = self.store.get(self.session.id)
        state = self._run_state(target) if target else None
        kind = "mission" if method.mission else method.key
        summary = (f"{'mission' if method.mission else 'run'} {target[:8]} ({kind}) : "
                   f"{bridge.state_label(state)}"
                   if target else f"aucun run relié à ce lancement ({outcome}) — voir /runs")
        self.store.add_turn(self.session.id, "potato", "action", summary, target)
        self.say(f"[session] {summary}. Retour à la conversation.")
        if state in {"paused", bridge.MISSION_PREFIX + "paused"}:
            self.say("[session] En pause : rien n'a été livré ni annulé. /status pour la note "
                     "de reprise, /resume pour continuer sans rejouer les tâches terminées.")
        if target and state in {"finished", "blocked"} and not writer and not method.mission:
            # La réponse du moteur, telle que gelée ; refusée, elle reste lisible, marquée
            # NON APPROUVÉE avec les motifs du vérificateur (réel, 28 oct.).
            self._show_read_answer(target)
        if target and state == "finished" and writer and not method.mission:
            if getattr(self, "hold_delivery", False):
                self._propose_apply(target)  # examen, puis « oui » propre à l'application
            else:
                self._propose_commit(run_id=target, automatic=True)
        if target and state == "blocked" and writer and not method.mission:
            self._ask_clarification(target)
        return target

    # --- clarification avant approbation ---------------------------------------------

    def _ask_clarification(self, run_id: str) -> bool:
        """Question du run (posée par sa relecture indépendante), en langage naturel ;
        rien n'est approuvé ni appliqué avant la réponse. Faux s'il n'y en a pas."""

        import clarification
        from store import SQLiteStore

        with SQLiteStore(self.database) as store:
            current = clarification.state(store.list_events(run_id))
        waiting = [item for item in current["questions"]
                   if item["question_id"] not in current["answers"]]
        if current["status"] != "awaiting" or not waiting:
            return False
        self._ask("\n".join([
            "Avant d'appliquer quoi que ce soit, j'ai besoin d'une précision que ta demande "
            "laisse ouverte :", *clarification.question_lines(waiting[:1]),
            "Réponds par le numéro ou en quelques mots ; « oui » garde le choix actuel. "
            "Le travail déjà relu est conservé."]),
            {"kind": "clarification_answer", "run_id": run_id})
        return True

    def _clarification_answer(self, pending: dict[str, Any], message: str) -> bool:
        """La réponse est enregistrée dans le run, puis le travail reprend où il était."""

        import clarification
        from session_intent import is_no, is_yes
        from store import SQLiteStore

        run_id = pending["run_id"]
        with SQLiteStore(self.database) as store:
            current = clarification.state(store.list_events(run_id))
            waiting = [item for item in current["questions"]
                       if item["question_id"] not in current["answers"]]
            if not waiting:
                return False
            if is_no(message) and len(message.split()) <= 2:
                # « non » seul ne choisit rien : la question reste posée.
                self.store.set_pending(self.session.id, pending)
                self.say("Dis-moi plutôt quelle option tu veux (numéro ou quelques mots).")
                return True
            text = waiting[0]["current_choice"] if is_yes(message) else message
            result = clarification.record_answer(store, run_id, text)
        self.reply(clarification.answer_lines(result), "decision", numbered=False)
        if result["status"] != "recorded":
            return True
        if not result["complete"]:
            self.store.set_pending(self.session.id, pending)
            return True
        self._run_control("resume", run_id)
        if self._run_state(run_id) == "finished":
            self._propose_commit(run_id=run_id, automatic=True)
        else:
            self._ask_clarification(run_id)
        return True

    def _frozen_preferences(self, method: Any) -> dict[str, Any]:
        """Préférences à joindre à un lancement (mission comprise : figées dans son plan)."""

        snapshot = self.preference_snapshot()
        return {"preferences": snapshot} if snapshot else {}

    def _find_launched(self, key: str, request: str, since: str, known: set[str]) -> str | None:
        if methods.resolve(key).mission:
            return bridge.find_launched_mission(self.database, workspace=str(self.workspace),
                                                objective=request, since=since, known=known)
        return find_launched_run(self.database, workspace=str(self.workspace),
                                 request=request, since=since, known=known)

    # --- contrôles d'écriture ----------------------------------------------------------

    def _lineage_run_ids(self) -> list[str]:
        """Runs de la session, du plus récent au plus ancien ; une mission = ses étapes,
        une orchestration = ses runs enfants (leurs livraisons se commitent ici)."""

        targets = [self.session.last_run_id,
                   *[item.run_id for item in self.store.runs(self.session.id)][::-1]]
        expanded: list[str] = []
        for target in targets:
            if not target:
                continue
            if bridge.is_mission(self.database, target):
                expanded.extend(bridge.mission_stage_runs(self.database, target))
            else:
                from orchestration import child_runs

                expanded.extend([*child_runs(self.database, target), target])
        return list(dict.fromkeys(expanded))

    def _ready_to_write(self, methodology: str) -> bool:
        """Un run d'écriture part d'un commit propre et d'une vérification déclarée."""

        problems, self.checked_base = bridge.readiness(
            self.workspace, methodology, database=self.database,
            run_ids=self._lineage_run_ids(), after_run=bool(self.session.last_run_id))
        if problems:  # affiché et gardé au transcript : la reprise le retrouve
            self.reply(problems, "blocked", numbered=False)
        return not problems

    def _compose(self, message: str, parent: str | None, method: Any = None) -> str:
        # Une mission garde son objectif tel quel : SuperMode le relit pour choisir
        # sa méthode, et un contexte ajouté pourrait changer cette décision.
        if method is not None and method.mission:
            return message
        facts = self._facts(parent) if parent else None
        return context.child_request(message, parent, facts)

    def _known_runs(self) -> set[str]:
        return bridge.known_runs(self.database) | bridge.known_missions(self.database)

    def _launch_with_potato(self, *, request: str, methodology: str, models: str,
                            base_commit: str | None = None, budget: int | None = None,
                            diagnostics: list | None = None,
                            sources: dict | None = None,
                            preferences: dict | None = None,
                            run_id: str | None = None) -> int:
        return bridge.launch(self.workspace, self.runtime_root, request=request,
                             methodology=methodology, models=models, base_commit=base_commit,
                             budget=budget, diagnostics=diagnostics, sources=sources,
                             preferences=preferences, run_id=run_id,
                             on_interrupt=self.interrupt,
                             hold_delivery=getattr(self, "hold_delivery", False))
