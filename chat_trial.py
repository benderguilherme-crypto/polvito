"""Autorisation ponctuelle : un essai, un périmètre et un plafond sans reprise."""
import copy
import json
import threading
from dataclasses import replace
from pathlib import Path

import runner
from store import SQLiteStore


class TrialPolicy:
    def __init__(self, data, runtime):
        self.models = tuple(data["models"])
        self.paths = tuple(data["paths"])
        self.limit = data["max_calls"]
        if type(self.limit) is not int or not 1 <= self.limit <= 4:
            raise ValueError("Le plafond de cet essai doit être compris entre un et quatre appels.")
        self.runtime = Path(runtime)
        self.lock = threading.Lock()
        self.calls = 0
        self.failed = False
        self.tasks = set()

    def profiles(self, profiles):
        result = {key: copy.deepcopy(profiles[key]) for key in self.models}
        for profile in result.values():
            options = profile.setdefault("options", {})
            options["quota"] = {**options.get("quota", {}), "max_retries": 0, "backoff_seconds": 0}
            options["single_trial_call"] = True
        return result

    def validate(self, models, paths, calls):
        # Le plan affiché peut exclure un accès indisponible, jamais ajouter un modèle.
        # L'indépendance reste contrôlée par le planificateur avant cette validation.
        if len(set(models)) < 2 or not set(models).issubset(self.models) or tuple(paths) != self.paths or calls > self.limit:
            raise ValueError("Ce plan dépasse l’autorisation de l’essai : modèles, fichier ou nombre d’appels.")

    def claim(self):
        # L’accord reste consommé même après un échec ou une tentative de redémarrage.
        with (self.runtime / "trial-consumed.json").open("x", encoding="utf-8") as stream:
            json.dump({"models": self.models, "paths": self.paths, "max_calls": self.limit}, stream)


class TrialBackend:
    def __init__(self, policy, backend=runner):
        self.policy, self.backend = policy, backend

    def describe(self, profile):
        return self.backend.describe(profile)

    def start(self, invocation, context):
        policy = self.policy
        with policy.lock:
            if policy.failed or policy.calls >= policy.limit:
                raise RuntimeError("Essai arrêté : aucun appel supplémentaire autorisé.")
            if invocation.profile["id"] not in policy.models or not context.isolated_sources:
                raise RuntimeError("Essai refusé : modèle ou isolation hors autorisation.")
            admission = context.admission or {}
            task = admission.get("task_id")
            if not task or task in policy.tasks:
                raise RuntimeError("Nouvelle tentative interdite pour cette tâche.")
            # Avec une seule tâche simultanée, toute erreur de protocole déjà jugée
            # par Potato ferme aussi la porte aux appels suivants.
            with SQLiteStore(admission["store_path"], initialize=False) as store:
                if any(event.event_type in {"task.failed", "run.blocked"}
                       for event in store.list_events(admission["run_id"])):
                    policy.failed = True
                    raise RuntimeError("Essai arrêté après l’échec d’une étape.")
            policy.tasks.add(task)
            policy.calls += 1
            with (policy.runtime / "trial-calls.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"number": policy.calls, "task": task,
                                         "profile": invocation.profile["id"],
                                         "model": invocation.profile["model"]}) + "\n")
            try:
                return self.backend.start(replace(invocation, ephemeral=True), context)
            except Exception:
                policy.failed = True
                raise

    def poll(self, handle):
        result = self.backend.poll(handle)
        if result.technical_status == "running":
            return result
        if result.technical_status == "completed" and result.metadata.get("served_identity") not in {"declared", "confirmed"}:
            result = replace(result, technical_status="failed", error_code="model_identity_unverified")
        if result.technical_status != "completed":
            self.policy.failed = True
        return result

    def stop(self, handle, force=False):
        self.policy.failed = True
        return self.backend.stop(handle, force=force)
