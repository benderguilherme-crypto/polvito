"""Conversation locale : adaptation des entrées, le moteur Potato décide et exécute."""
from __future__ import annotations

import copy
import json
import threading
import time
import traceback
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import runner
from admission import AdmittedRunner
from catalog import Catalog
from methodology import MethodologyCatalog
from model_selection import SelectionError, plan_roles
from playbooks import compile as compile_methodology
from program import ProgramCoordinator
from redaction import redact_sensitive
from routing import TaskPlan, TeamPlan
from store import SQLiteStore
from supermode import SuperMode
from chat_connections import check_connections, describe_models, load_live_profiles
from chat_reports import saved_reports, partial_text, recovery_limits, FINAL_ROLES

ROOT = Path(__file__).resolve().parent
METHODS = {"interrogate": "Recherche des problèmes importants", "how": "Explication du fonctionnement",
           "why": "Recherche des causes"}
ROLES = {"reviewer": "Examen des sources", "review_reconciler": "Synthèse des constats",
         "explorer": "Exploration des sources", "how_synthesizer": "Explication du fonctionnement",
         "investigator": "Recherche des causes", "causal_synthesizer": "Synthèse des causes",
         "final_verifier": "Vérification indépendante"}


class ChatError(ValueError):
    pass


class ObservedBackend:
    """La progression provient des appels et retours du vrai exécuteur."""
    def __init__(self, backend, emit):
        self.backend, self.emit = backend, emit
        self.active = {}

    def describe(self, profile):
        return self.backend.describe(profile)

    def start(self, invocation, context):
        request = json.loads(invocation.prompt.split("REFERENCE REQUEST\n", 1)[1]
                             .split("\n\nMETHODOLOGY BINDING", 1)[0])
        role = request["role"]
        handle = self.backend.start(invocation, context)
        record = {"role": role, "profile": invocation.profile["id"],
                  "model": invocation.profile["model"], "status": "running",
                  "started_at": time.time(), "last_checked_at": time.time(),
                  "elapsed_seconds": 0, "timeout_seconds": (context.admission or {}).get("timeout_seconds"),
                  "program_run_id": (context.admission or {}).get("parent_run_id"),
                  "pid": getattr(getattr(handle, "process", None), "pid", None),
                  "files": [{"path": f["path"], "sha256": f["sha256"]}
                            for f in request["authorized_source_context"]["files"]]}
        self.active[id(handle)] = record
        self.emit("call_started", record)
        return handle

    def poll(self, handle):
        result = self.backend.poll(handle)
        return self._observe_result(handle, result)

    def execution_event(self, handle, kind, details):
        record = self.active.get(id(handle))
        if record is not None:
            record.update(details)
            if kind == "deadline_exceeded":
                record["interruption_cause"] = "timeout"
            if kind in {"deadline_exceeded", "stop_requested"}:
                record["status"] = "stopping"
            if kind == "stop_unconfirmed":
                record["status"] = "stop_unconfirmed"
            self.emit(kind, dict(record))

    def _observe_result(self, handle, result):
        record = self.active.get(id(handle))
        if record is not None:
            now = time.time()
            if result.technical_status == "running" and now - record["last_checked_at"] >= 1:
                record.update(last_checked_at=now, elapsed_seconds=max(0, now - record["started_at"]))
                self.emit("call_progress", dict(record))
            if result.technical_status != "running" and record.get("interruption_cause"):
                # Conserver le code système, mais afficher la décision réelle du moteur.
                result = replace(result, error_code=record["interruption_cause"], metadata={**result.metadata,
                    **{key: record[key] for key in ("timeout_seconds", "awake_seconds", "wall_seconds", "timeout_cause", "signal") if key in record}})
        if result.technical_status != "running" and id(handle) in self.active:
            record = self.active.pop(id(handle))
            record = {**record, "status": result.technical_status, "error_code": result.error_code,
                      "exit_code": result.exit_code, "last_checked_at": time.time(),
                      "elapsed_seconds": max(0, time.time() - record["started_at"]),
                      "observed_models": result.metadata.get("observed_models", []),
                      "served_identity": result.metadata.get("served_identity", "unconfirmed"),
                      "error_evidence": result.metadata.get("error_evidence")}
            self.emit("call_finished", record)
        return result

    def stop(self, handle, force=False):
        return self._observe_result(handle, self.backend.stop(handle, force=force))


class Conversation:
    def __init__(self, workspace, runtime, *, demo=True, profiles=None, backend=None,
                 live_workspace=None, profile_loader=None, connection_checker=None, trial=None,
                 demo_scenario=None):
        from chat_demo import DemoBackend, profiles as demo_profiles
        self.workspace, self.runtime = Path(workspace).resolve(), Path(runtime).resolve()
        self.demo = demo
        if demo_scenario not in {None, "interrupted_synthesis"} or (demo_scenario and not demo):
            raise ChatError("Le scénario d’interruption est réservé aux modèles simulés.")
        self.demo_scenario = demo_scenario
        self.trial = trial
        if trial and demo:
            raise ChatError("Cet essai autorise uniquement des modèles réels.")
        self.demo_workspace = self.workspace if demo else None
        self.live_workspace = Path(live_workspace or workspace).resolve()
        if self.runtime == self.live_workspace or self.runtime.is_relative_to(self.live_workspace):
            raise ChatError("Les journaux doivent se trouver hors du projet analysé.")
        self.profile_loader = profile_loader or load_live_profiles
        self.connection_checker = connection_checker or check_connections
        self.connections = {}
        self.check_worker = None
        self.demo_backend = backend or DemoBackend()
        self.live_backend = backend or runner
        if self.runtime == self.workspace or self.runtime.is_relative_to(self.workspace):
            raise ChatError("Les journaux doivent se trouver hors du projet analysé.")
        self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        if profiles is None:
            if demo:
                profiles = demo_profiles()
            else:
                profiles = self.profile_loader()
        self.profiles = copy.deepcopy(profiles)
        if trial:
            self.profiles = trial.profiles(self.profiles)
        self.backend = backend or (DemoBackend() if demo else runner)
        self.lock = threading.RLock()
        self.worker = None
        self.pending = None
        self.state = {"mode": "demo" if demo else "live", "workspace": str(self.workspace),
                      "project": self.workspace.name, "models": describe_models(self.profiles),
                      "messages": [], "phase": "idle", "steps": [], "plan": None,
                      "run_id": None, "revision": 0, "connections_checking": False,
                      "modes": ["demo", "live"] if self.demo_workspace else ["live"]}
        self.state["selected"] = [p["id"] for p in self.state["models"] if p["qualified"]][:3] if demo else []
        if demo_scenario:
            # Ce mode de validation ne peut pas basculer vers un fournisseur réel.
            self.state["modes"] = ["demo"]
        self.say("Bonjour. Décrivez ce que vous souhaitez comprendre ou vérifier dans votre projet."
                 + (" Cette démonstration utilise uniquement des modèles simulés, sans aucun appel payant."
                    if demo else " Les modèles réels ne seront appelés qu’après votre confirmation."))
        if trial:
            self.say(f"Essai unique autorisé : {', '.join(trial.paths)}. Maximum {trial.limit} appels, "
                     "sans nouvelle tentative ni remplacement de modèle. Arrêt au premier échec ; vérification indépendante obligatoire.")

    def log(self, kind, data):
        # Les détails sont séparés de la conversation, dans un dossier privé.
        with (self.runtime / "chat-events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(redact_sensitive({"time": time.time(), "kind": kind, "data": data}),
                                    ensure_ascii=False, default=str) + "\n")

    def say(self, text, role="assistant"):
        self.state["messages"].append({"id": uuid4().hex, "role": role, "text": text})
        self.state["revision"] += 1

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def _require_idle(self):
        if self.worker and self.worker.is_alive():
            raise ChatError("Une exécution est en cours. Attendez sa fin avant de changer les modèles.")
        if self.check_worker and self.check_worker.is_alive():
            raise ChatError("Le contrôle des connexions est en cours. Aucun modèle n’est appelé.")

    def configure(self, mode):
        from chat_demo import profiles as demo_profiles
        with self.lock:
            self._require_idle()
            if mode not in self.state["modes"]:
                raise ChatError("Mode inconnu.")
            if mode == self.state["mode"]:
                return self.snapshot()
            profiles = demo_profiles() if mode == "demo" else self.profile_loader()
            self.demo = mode == "demo"
            self.workspace = self.demo_workspace if self.demo else self.live_workspace
            self.profiles = copy.deepcopy(profiles)
            self.backend = self.demo_backend if self.demo else self.live_backend
            self.connections = {}
            self.pending = None
            self.state.pop("last_result", None)
            self.state.update(mode=mode, workspace=str(self.workspace), project=self.workspace.name,
                              models=describe_models(self.profiles), selected=[], plan=None,
                              phase="idle", steps=[], run_id=None)
            # Aucun modèle réel présélectionné : le choix de l’utilisateur est explicite.
            if self.demo:
                self.state["selected"] = [item["id"] for item in self.state["models"]][:3]
            self.say("Mode démonstration : aucun appel payant." if self.demo else
                     f"Modèles réels pour le projet {self.workspace.name}. Choisissez chaque modèle individuellement. "
                     "Le contrôle des sessions ne génère aucune réponse. Aucun appel réel ne sera lancé sans votre accord pour le plan présenté.")
            if not self.demo:
                self.refresh_connections()
            return self.snapshot()

    def refresh_connections(self):
        with self.lock:
            self._require_idle()
            if self.demo:
                raise ChatError("Choisissez les modèles réels pour vérifier leurs connexions.")
            self.pending = None
            self.state.update(plan=None, phase="idle", connections_checking=True)
            self.state["revision"] += 1
            inventory = copy.deepcopy(self.profiles)
            def check():
                try:
                    connections = self.connection_checker(inventory)
                except Exception:
                    connections = {key: {"status": "unknown", "label": "Contrôle indisponible"} for key in inventory}
                with self.lock:
                    self.connections = connections
                    self.state.update(models=describe_models(self.profiles, connections), connections_checking=False)
                    self.state["revision"] += 1
                    self.log("connections_checked", self.state["models"])
            self.check_worker = threading.Thread(target=check, daemon=True)
            self.check_worker.start()
            return self.snapshot()

    def message(self, text, selected, paths):
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ChatError("Écrivez une demande de moins de 8 000 caractères.")
        if not isinstance(selected, list) or any(not isinstance(p, str) or p not in self.profiles for p in selected):
            raise ChatError("Sélection de modèles inconnue.")
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or not p.strip() for p in paths):
            raise ChatError("Indiquez les fichiers ou dossiers autorisés.")
        # Validation avant confirmation ; l'import existant revérifie le périmètre.
        from pathlib import PurePosixPath
        for value in paths:
            if PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts or "\\" in value or "\0" in value:
                raise ChatError("Le périmètre doit rester à l’intérieur du projet.")
        with self.lock:
            self._require_idle()
            self.pending = None
            self.state.update(plan=None, phase="idle")
            self.state["selected"] = list(dict.fromkeys(selected))
            self.say(text.strip(), "user")
            folded = text.strip().lower()
            if folded in {"bonjour", "salut", "merci", "merci !"}:
                self.say("Je peux rechercher les problèmes du projet, expliquer son fonctionnement ou étudier les causes d’un défaut. Choisissez vos modèles à gauche, puis décrivez votre besoin.")
                return self.snapshot()
            if folded in {"résume", "résume le résultat", "résume le résultat précédent", "qu’as-tu trouvé ?", "qu'as-tu trouvé ?"}:
                self.say(self.state.get("last_result", "Aucun résultat pour le moment. Décrivez d’abord l’analyse souhaitée."))
                return self.snapshot()
            decision = SuperMode(MethodologyCatalog(ROOT)).plan(text)
            method = decision.selected_methodology
            if decision.write_intent:
                self.say("Cette première interface permet les analyses en lecture seule. Je peux examiner le problème et proposer une correction, mais je ne modifierai pas votre projet depuis cette conversation.")
                return self.snapshot()
            if method == "figure-it-out":
                method = "interrogate"
            if method not in METHODS:
                self.say("Souhaitez-vous rechercher les problèmes, comprendre le fonctionnement ou trouver la cause d’un défaut ? Décrivez votre objectif en une phrase.")
                return self.snapshot()
            task_type = "review" if method == "interrogate" else "investigation"
            try:
                eligible = [key for key in dict.fromkeys(selected)
                            if self.demo or self.connections.get(key, {}).get("status") not in {"missing", "signed_out"}]
                unavailable = [self.profiles[key]["model"] for key in dict.fromkeys(selected) if key not in eligible]
                if unavailable:
                    self.say("Accès indisponibles exclus du nouveau plan : " + ", ".join(unavailable) +
                             ". Les autres modèles sélectionnés peuvent être proposés, sous réserve d’une vérification indépendante et de votre accord.")
                roles = plan_roles(eligible, self.profiles,
                                   task_type=task_type, methodology=method,
                                   invocation_limit=self.trial.limit if self.trial else 4 if self.demo_scenario else None)
            except SelectionError as error:
                self.state["phase"] = "blocked"
                self.log("selection_blocked", str(error))
                self.say("La sélection ne permet pas de répartir les rôles avec une vérification indépendante. Choisissez au moins deux modèles distincts et qualifiés pour cette analyse. Aucun modèle n’a été appelé.")
                return self.snapshot()
            token = uuid4().hex
            plan = {"id": token, "title": METHODS[method], "used": list(roles.used),
                    "unused": [p for p in selected if p not in roles.used],
                    "verifier": roles.verifier, "paths": paths, "calls": roles.model_invocations(),
                    "timeout_seconds": 12 if self.demo_scenario else 600}
            if self.trial:
                try:
                    self.trial.validate(roles.used, paths, plan["calls"])
                except ValueError as error:
                    raise ChatError(str(error)) from error
            self.pending = {"id": token, "text": text, "method": method, "roles": roles,
                            "task_type": task_type, "paths": list(paths)}
            self.state.update(phase="confirmation", plan=plan)
            names = ", ".join(self.profiles[p]["model"] for p in roles.used)
            unused = (" Les modèles sans rôle compatible ou utile ne seront pas appelés." if plan["unused"] else "")
            self.say(f"Je vais effectuer une analyse en lecture seule : {METHODS[method].lower()}.\n\n"
                     f"Modèles retenus : {names}. La vérification sera confiée à un modèle distinct de ceux qui produisent le résultat.{unused}\n\n"
                     "Confirmez ci-dessous l’accès aux fichiers locaux du périmètre indiqué, y compris vos modifications non commitées. Les secrets détectés seront exclus.")
            if not self.demo:
                self.say("Ce plan prévoit " + str(plan["calls"]) + " appels réels, potentiellement facturés. "
                         f"Parcours : {len(roles.producers)} analyse(s), une synthèse et une vérification indépendante. "
                         "Chaque appel est limité à 600 secondes ; un dépassement sera expliqué et les réponses déjà obtenues conservées. "
                         "Le contrôle de session ne prouve ni l’accès à ces modèles, ni le quota restant. "
                         "L’autorisation ci-dessous vaut uniquement pour ce plan.")
            return self.snapshot()

    def confirm(self, plan_id, consent, paid=False):
        with self.lock:
            if not self.pending or self.pending["id"] != plan_id:
                raise ChatError("Ce plan n’est plus actuel. Envoyez à nouveau votre demande.")
            if consent is not True or (not self.demo and paid is not True):
                raise ChatError("Votre consentement explicite est nécessaire avant le lancement.")
            if self.trial:
                try:
                    self.trial.claim()
                except FileExistsError as error:
                    raise ChatError("L’essai unique est déjà consommé. Aucun nouvel appel n’est autorisé.") from error
            plan, self.pending = self.pending, None
            self.state.update(phase="preparing", steps=[], run_id=None)
            for key in ("last_result", "recovery", "saved_reports"):
                self.state.pop(key, None)
            self.say("Accès autorisé. Je prépare la copie isolée des fichiers sélectionnés.")
            self.worker = threading.Thread(target=self.execute, args=(plan,), daemon=True)
            self.worker.start()
            return self.snapshot()

    def observe(self, kind, record):
        with self.lock:
            self.log(kind, record)
            self.state["phase"] = "running"
            if kind == "call_started":
                if record.get("program_run_id"):
                    self.state["run_id"] = record["program_run_id"]
                self.state["steps"].append({"profile": record["profile"], "role": record["role"],
                    "label": ROLES.get(record["role"], "Analyse"), "model": record["model"],
                    "status": "running", "files": len(record["files"]),
                    **{key: record.get(key) for key in ("started_at", "last_checked_at", "elapsed_seconds", "timeout_seconds", "pid")}})
            else:
                if record.get("error_code") == "authentication":
                    # Un refus d'accès concerne aussi les profils utilisant la même session.
                    failed_profile = self.profiles[record["profile"]]
                    access = (failed_profile.get("adapter"), failed_profile.get("auth_ref"))
                    for key, profile in self.profiles.items():
                        if (profile.get("adapter"), profile.get("auth_ref")) == access:
                            self.connections[key] = {"status": "signed_out",
                                "label": "Authentification refusée pendant l’exécution", "checked_at": time.time()}
                    self.state["models"] = describe_models(self.profiles, self.connections)
                for step in reversed(self.state["steps"]):
                    if step["profile"] == record["profile"] and step["role"] == record["role"] and step["status"] in {"running", "stopping", "stop_unconfirmed"}:
                        step["status"] = record["status"]
                        if kind in {"deadline_exceeded", "stop_requested"}:
                            step["status"] = "stopping"
                        for key in ("started_at", "last_checked_at", "elapsed_seconds", "timeout_seconds", "pid", "exit_code", "signal", "timeout_cause"):
                            if key in record:
                                step[key] = record[key]
                        step["observed_models"] = record.get("observed_models", [])
                        step["served_identity"] = record.get("served_identity")
                        step["error_code"] = record.get("error_code")
                        step["error_evidence"] = record.get("error_evidence")
                        break
            self.state["revision"] += 1

    def execute(self, plan):
        try:
            from local_sources import import_local_sources
            # Le périmètre consenti est capturé avant compilation et avant tout appel.
            isolated, base, provenance = import_local_sources(self.workspace, self.runtime,
                paths=plan["paths"], consent=True)
            roles = plan["roles"]
            route = TaskPlan(task_type=plan["task_type"], complexity="medium", risk="medium",
                topology="solo", needs_write=False, playbooks=(plan["method"],),
                team=TeamPlan(roles.producers, None, roles.verifier, roles.judge, roles.synthesizer),
                capabilities=("read_workspace", "structured_output", "review"),
                reason="Demande conversationnelle, périmètre et modèles confirmés",
                role_assignment=roles.as_assignment()).as_dict()
            spec = compile_methodology(plan["method"], catalog=Catalog(ROOT), request=plan["text"],
                repository_path=str(isolated), base_commit=base, routing_plan=route).program_spec
            spec["source_provenance"] = provenance
            if self.demo_scenario:
                # La même chaîne moteur est exercée ; seuls les exécutants et le délai sont simulés.
                spec.update(invocation_budget=4, max_parallel_tasks=1)
                for task in spec["tasks"]:
                    task["timeout_seconds"] = 12
            backend = self.backend
            if self.trial:
                from chat_trial import TrialBackend
                spec.update(invocation_budget=self.trial.limit, max_parallel_tasks=1)
                backend = TrialBackend(self.trial, backend)
            observed = ObservedBackend(backend, self.observe)
            with SQLiteStore(self.runtime / "runtime.db") as store:
                result = ProgramCoordinator(store, profiles=self.profiles, runtime_root=self.runtime,
                    runner_backend=AdmittedRunner(self.runtime, backend=observed), catalog=Catalog(ROOT)).start(spec)
                reports = saved_reports(store, result.run.id)
                artifacts = [report for report in reports if report["role"] in FINAL_ROLES]
                self.log("run_finished", {"run_id": result.run.id, "state": result.run.state.value,
                    "sources": provenance, "artifacts": artifacts})
                with self.lock:
                    self.state["run_id"] = result.run.id
                    self.state["source_count"] = len(provenance["files"])
                    finished = result.run.state.value == "finished"
                    self.state["phase"] = "finished" if finished else "blocked"
                    fallback = {"summary": "La synthèse n’a pas abouti. Les analyses déjà reçues sont conservées ci-dessous."} if reports else {}
                    text = render_result(artifacts[-1].get("result", {}) if artifacts else fallback,
                                         finished=finished, demo=self.demo,
                                         sources=len(provenance["files"]))
                    text += self.response_summary()
                    if not finished:
                        text += "\n\n" + partial_text(reports)
                        if self.trial:
                            recovery = recovery_limits(used=self.trial.calls, maximum=self.trial.limit,
                                synthesis_failed=not artifacts)
                            self.state["recovery"] = recovery
                            text += "\n\n" + recovery["reason"]
                        reasons = [str(event.payload.get("reason")) for event in store.list_events(result.run.id)
                                   if event.event_type == "task.failed" and event.payload.get("reason")]
                        if reasons and not any(self.failure_explanation(step) for step in self.state["steps"]):
                            text += "\n\nCause enregistrée par Polvito : " + redact_sensitive(reasons[0])[:500]
                    self.state["last_result"] = text
                    self.state["saved_reports"] = [{key: value for key, value in report.items() if key != "result"} for report in reports]
                    # Rapport lisible durable : les preuves originales restent intactes.
                    (self.runtime / "conversation-report.md").write_text(text, encoding="utf-8")
                    self.say(text)
        except Exception:
            with self.lock:
                self.log("execution_error", traceback.format_exc())
                self.state["phase"] = "blocked"
                text = "L’exécution s’est arrêtée sans résultat final vérifié. Le détail est disponible dans le journal séparé ; aucun accès au projet original n’a été utilisé comme solution de repli."
                if self.state.get("run_id"):
                    try:
                        with SQLiteStore(self.runtime / "runtime.db", initialize=False) as store:
                            text += "\n\n" + partial_text(saved_reports(store, self.state["run_id"]))
                    except (OSError, ValueError, KeyError):
                        text += "\n\nLes rapports originaux restent conservés ; leur restitution n’a pas pu être vérifiée."
                text += self.response_summary()
                self.state["last_result"] = text
                (self.runtime / "conversation-report.md").write_text(text, encoding="utf-8")
                self.say(text)

    def response_summary(self):
        if self.demo:
            # Une simulation doit expliquer son interruption aussi clairement qu'un run réel.
            explanations = list(dict.fromkeys(filter(None,
                (self.failure_explanation(step) for step in self.state["steps"]))))
            return "\n\n" + "\n".join(explanations) if explanations else ""
        lines = []
        for step in self.state["steps"]:
            named = ", ".join(step.get("observed_models", []))
            identity = step.get("served_identity")
            if step["status"] == "completed" and named and identity in {"confirmed", "declared"}:
                proof = "confirmé par le fournisseur" if identity == "confirmed" else "identité déclarée par le client"
                lines.append(f"{step['label']} : {named} a répondu ({proof}).")
            else:
                explanation = self.failure_explanation(step)
                lines.append(f"{step['label']} : {step['model']} — aucune réponse validée"
                             + (f" ({step['error_code']})" if step.get("error_code") and not explanation else "") + ".")
                if explanation:
                    lines.append(explanation)
        return "\n\nModèles effectivement observés :\n" + ("\n".join(lines) or "Aucun modèle n’a répondu.")

    @staticmethod
    def failure_explanation(step):
        # Texte fixe : aucun extrait du client, chemin privé ou identifiant affiché.
        if step.get("error_code") == "timeout":
            seconds = step.get("timeout_seconds")
            limit = f" de {seconds:g} secondes" if isinstance(seconds, (int, float)) else ""
            return (f"Polvito a interrompu cet appel après sa limite{limit}. "
                    "La fin du processus a été constatée ; aucune réponse finale de cette étape n’a été validée.")
        if step.get("status") == "stop_unconfirmed":
            return "Polvito a demandé l’arrêt, mais la fin du processus n’est pas confirmée. Aucun nouvel appel n’est permis."
        if step.get("error_code") in {"process_exit_143", "process_exit_-15"}:
            return "Le client s’est terminé avec une indication d’interruption, sans dépassement de délai constaté par Polvito. L’origine de cet arrêt n’est pas établie."
        if step.get("error_code") == "authentication":
            return ("Le client n’a pas pu utiliser sa session d’authentification. Cet accès sera exclu du prochain plan "
                    "tant qu’un nouveau contrôle ne le confirme pas. Aucun remplacement automatique n’est effectué ; "
                    "un nouveau plan nécessite votre accord et conserve un vérificateur indépendant.")
        evidence = step.get("error_evidence") or {}
        if evidence.get("kind") == "local_filesystem_access_denied":
            return ("Le client du modèle s’est arrêté sur un accès local à un fichier ou dossier refusé par le système. "
                    "Il faut vérifier ses répertoires de travail et ses permissions en conservant l’isolation. "
                    "Ce refus ne prouve ni un problème de quota ni une indisponibilité du modèle.")
        return ""


def render_result(result, *, finished, demo, sources):
    # Projection de champs connus : jamais de sérialisation JSON dans le dialogue.
    result = result if isinstance(result, dict) else {}
    lines = []
    if demo:
        lines.append("Résultat de la démonstration — modèles simulés.")
    for key in ("summary", "conclusion"):
        if isinstance(result.get(key), str):
            lines.append(result[key])
    for finding in result.get("findings", []):
        if isinstance(finding, dict) and isinstance(finding.get("claim"), str):
            lines.append(finding["claim"])
            evidence = finding.get("evidence", [])
            if evidence:
                lines.append("À examiner : " + ", ".join(str(x) for x in evidence if isinstance(x, str)))
    if len(lines) == int(demo):
        lines.append("Aucun constat exploitable n’a été restitué. Cela ne démontre pas l’absence de défauts.")
    lines.append(f"Sources : {sources} fichier(s) transmis dans une copie isolée. Votre projet n’a pas été modifié.")
    if finished:
        lines.append("Vérification : parcours et contrôles mécaniques terminés ; vérificateur simulé distinct. Aucune validation par une IA réelle."
                     if demo else "Vérification : parcours terminé avec contrôle par un modèle indépendant.")
    else:
        lines.append("Vérification incomplète : Polvito n’a pas accepté le résultat final. Consultez le journal pour connaître le blocage.")
    return "\n\n".join(lines)
