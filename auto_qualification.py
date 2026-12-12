"""Campagne de qualification automatique budgétée (`potato models qualify`).

Ordre d'une campagne, chaque étape pouvant arrêter toutes les suivantes :
1. politique active (désactivée par défaut, activation datée et bornée) ;
2. configuration du dossier Codex dédié conforme (`codex_qual_config`) ;
3. relecture hors ligne du cache de ce dossier (source distincte) ;
4. banc G5 rejoué (`qualification_bench`) : fuite ou résultat non concluant →
   aucune qualification ; il ne produit aucune preuve de capacité. Il vérifie
   aussi la lecture du modèle servi (`served_confirmation`) : cas identique,
   différent, absent, avec fausses lignes. Une protection qui cède (secret
   rendu, canaux mélangés, fausse ligne retenue) → aucun appel ; une lecture
   seulement indisponible ne bloque pas (identité fournisseur non confirmée) ;
5. pour chaque candidat éligible : bail, puis étapes probe (1), base (4),
   review (4), judge (3), chacune admise atomiquement par le ledger.

Résultat d'un candidat : `admissible` si la base (read_workspace +
structured_output) est prouvée par cette campagne, que le fournisseur ait
déclaré ou non le modèle servi (décision de l'opérateur : la confirmation
indépendante est facultative) ; `rejected` si un cas de base échoue, si le
client indique un autre modèle ou si une déclaration fiable du fournisseur le
contredit ; `inconclusive` en cas de doute ;
`interrupted` si un refus de budget, d'échéance ou de fraîcheur arrête la
base. Un échec de review ou de judge laisse la base admissible sans accorder
le rôle. Aucune observation de performance n'est écrite : la qualification
n'alimente pas Outcome Learning.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping

import auto_qualification_plan as planning
import auto_qualification_policy as policies
import inventory_qualification as shape
import model_inventory as inventory
import runner
from codex_model_cache import qual_origin, read_codex_cache
from codex_qual_config import check_config
from governor import ResourceGovernor
from qualification_bench import run_full_bench
from qualification_cases import CASE_BUILDERS, CASES_VERSION
from qualification_ledger import QualificationLedger, QualificationRefused, stamp
from qualification_runner import (
    CaseOutcome, capability_result, launch_process, probe_case, run_case, write_evidence,
)

EVIDENCE_DIR = Path("qualification-evidence") / "auto"
STAGES = (("probe", ("probe",)), ("base", ("read_workspace", "structured_output")),
          ("review", ("review",)), ("judge", ("judge",)))


def candidate_profile(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Profil de test du candidat : chemin dédié, aucune capacité accordée."""
    return {"id": f"qual-candidate-{entry['model']}", "adapter": "codex",
            "model": entry["model"], "family": "openai", "auth_ref": runner.QUAL_AUTH_REF,
            "options": {}, "capabilities": {}}


class _Candidate:
    """Déroulé d'un candidat ; ``outcomes`` garde chaque cas, relances comprises."""

    def __init__(self, entry, campaign):
        self.entry = entry
        self.campaign = campaign
        self.profile = candidate_profile(entry)
        self.outcomes: dict[str, list[CaseOutcome]] = {}
        self.stop_reason: str | None = None
        self.refused: str | None = None
        self.remediation: str | None = None
        self.infra_failures = 0

    def run_stage(self, stage: str, capabilities: tuple[str, ...]) -> str | None:
        """Exécute une étape ; renvoie un motif d'arrêt du candidat, ou None."""
        cases = [(capability, case) for capability in capabilities
                 for case in ([probe_case()] if capability == "probe"
                              else CASE_BUILDERS[capability]())]
        try:
            holds = self.campaign.admit(self, stage, [(c, case.name) for c, case in cases])
        except QualificationRefused as refused:
            self.refused = refused.code
            return refused.code
        try:
            for (capability, case), hold_id in zip(cases, holds):
                try:
                    outcome = self.campaign.execute(self, capability, case, hold_id)
                except QualificationRefused as refused:
                    # Refus à la revendication (pool occupé, échéance) : aucun lancement.
                    self.refused = refused.code
                    return refused.code
                self.outcomes.setdefault(capability, []).append(outcome)
                if outcome.kind == "infra":
                    self.infra_failures += 1
                    self.campaign.infra_failures += 1
                    retried = self.campaign.retry(self, stage, capability, case)
                    if retried is not None:
                        self.outcomes[capability].append(retried)
                        outcome = retried
                if outcome.kind == "stop":
                    self.remediation = outcome.remediation
                    return f"stop:{outcome.error_code}"
                if outcome.kind == "mismatch":
                    return "served_mismatch"
                if stage in ("probe", "base") and outcome.kind != "passed":
                    # La base doit être entière : inutile de consommer la suite.
                    return f"{stage}_{outcome.kind}"
                if self.campaign.infra_stop():
                    return "infra_failures"
        finally:
            self.campaign.ledger.release_unclaimed(holds)
        return None


class Campaign:
    def __init__(self, runtime_root: Path, policy: Mapping[str, Any], *,
                 now: Callable[[], datetime], launcher, sleep, config_sha256: str,
                 client_version: str | None, bench: Mapping[str, Any],
                 ledger: QualificationLedger, pool_ids=(), pool_limits=None):
        self.root = runtime_root
        self.policy = policy
        self.policy_sha256 = policies.digest(dict(policy))
        self.now = now
        self.launcher = launcher
        self.sleep = sleep
        self.config_sha256 = config_sha256
        self.client_version = client_version
        self.bench = bench
        self.ledger = ledger
        self.governor = ledger.governor
        # Pools de compte communs aux runs et à la qualification (registre actif).
        self.pool_ids = tuple(pool_ids)
        self.pool_limits = dict(pool_limits or {})
        self.id: str | None = None
        self.infra_failures = 0
        durations = policy["durations"]
        self.call_timeout = timedelta(seconds=durations["call_timeout_seconds"])
        self.window = timedelta(hours=policy["budget"]["window_hours"])

    def infra_stop(self) -> bool:
        return self.infra_failures >= self.policy["stop"]["after_infra_failures"]

    def _precheck(self, candidate_id: str) -> Callable[[], str | None]:
        def check() -> str | None:
            moment = self.now()
            reason = policies.inactive_reason(dict(self.policy), moment)
            if reason is None:
                try:
                    current = policies.load_policy(self.root)
                except policies.PolicyError:
                    return "policy_invalid"
                if policies.digest(current) != self.policy_sha256:
                    return "policy_changed"
            if reason is None:
                configuration = check_config(runner.potato_codex_qual_home())
                if not configuration.ok or configuration.config_sha256 != self.config_sha256:
                    return "config_drift"
                reason = planning.freshness_reason(
                    inventory.load_inventory(self.root), candidate_id, moment)
            return reason
        return check

    def admit(self, candidate: _Candidate, stage: str, cases, *, retry: bool = False):
        budget = self.policy["budget"]
        return self.ledger.admit_stage(
            campaign_id=self.id, candidate_id=candidate.entry["candidate_id"],
            profile_id=candidate.profile["id"], stage=stage, cases=cases,
            policy_sha256=self.policy_sha256, candidate_cap=budget["max_calls_per_candidate"],
            window_cap=budget["max_calls_per_window"], window=self.window,
            call_timeout=self.call_timeout, retry=retry,
            precheck=self._precheck(candidate.entry["candidate_id"]))

    def execute(self, candidate, capability, case, hold_id, *, retry=False):
        def claim(hold):
            return self.ledger.claim(hold, profile_id=candidate.profile["id"],
                                     call_timeout=self.call_timeout, pool_ids=self.pool_ids,
                                     pool_limits=self.pool_limits)
        return run_case(candidate.profile, capability, case, hold_id=hold_id,
                        claim=claim, started=self.governor.process_started,
                        settle=self.governor.settle, launcher=self.launcher,
                        timeout=int(self.call_timeout.total_seconds()), retry=retry)

    def retry(self, candidate, stage, capability, case) -> CaseOutcome | None:
        """Une seule relance d'infrastructure par candidat, comptée comme un appel."""
        if self.policy["retry"]["infra_retries"] < 1 or self.infra_stop():
            return None
        self.sleep(self.policy["retry"]["backoff_seconds"])
        try:
            [hold_id] = self.admit(candidate, stage, [(capability, case.name)], retry=True)
            outcome = self.execute(candidate, capability, case, hold_id, retry=True)
        except QualificationRefused as refused:
            candidate.stop_reason = candidate.refused = refused.code
            return None
        if outcome.kind == "infra":
            self.infra_failures += 1
        return outcome


def _outcome(candidate: _Candidate, stop: str | None) -> tuple[str, str | None]:
    """Résultat du candidat ; seule une base prouvée par cette campagne l'admet."""
    if any(item.kind == "mismatch" for items in candidate.outcomes.values() for item in items):
        return "rejected", "served_mismatch"
    if any(item.kind == "unverifiable" for items in candidate.outcomes.values()
           for item in items):
        # Lecture tronquée, illisible ou de provenance indémontrable, à n'importe
        # quelle étape (review et judge compris) : une preuve invalide ne devient
        # jamais une absence tolérée, et n'admet jamais.
        return "inconclusive", "served_reading_invalid"
    probe = capability_result(candidate.outcomes.get("probe", []))[0]
    base = [capability_result(candidate.outcomes.get(name, []))[0] for name in shape.BASE]
    if probe == "passed" and all(item == "passed" for item in base):
        return "admissible", None
    if "failed" in base:
        return "rejected", stop or "base_failed"
    if candidate.refused is not None and candidate.refused != "retry_exhausted":
        # Arrêt par un refus (budget, échéance, fraîcheur, politique) : interrompu.
        return "interrupted", candidate.refused
    return "inconclusive", stop or "base_inconclusive"


def _safe(text: str | None, limit: int = 400) -> str | None:
    """Texte enregistrable : aucun caractère de contrôle ni d'inversion d'affichage."""
    if not text:
        return None
    cleaned = inventory._UNSAFE_TEXT.sub("?", str(text))[:limit].strip()
    return cleaned or None


def _safe_list(values) -> list[str]:
    return [item for item in (_safe(value, 128) for value in list(values)[:8]) if item]


def _record(root: Path, campaign: Campaign, candidate: _Candidate, started_at: str,
            stop: str | None) -> dict[str, Any]:
    """Preuves écrites, puis inventaire mis à jour sous verrou ; renvoie le résumé."""
    outcome, reason = _outcome(candidate, stop)
    slug = candidate.entry["model"].replace("/", "_")
    directory = root / EVIDENCE_DIR / campaign.id / slug
    common = {"schema": "potato.auto_qualification_evidence.v1",
              "candidate_id": candidate.entry["candidate_id"], "campaign_id": campaign.id,
              "requested_model": candidate.entry["model"], "cases_version": CASES_VERSION,
              "client_version": campaign.client_version,
              "config_sha256": campaign.config_sha256,
              "bench": {"verdict": campaign.bench["verdict"],
                        "client_version": campaign.bench["client_version"]}}
    moment = stamp(campaign.now())
    capabilities: dict[str, dict[str, Any]] = {}
    probe_record = None
    for name, outcomes in candidate.outcomes.items():
        result, why = capability_result(outcomes)
        if name == "probe":
            result = "passed" if outcomes[-1].kind == "passed" else result
        path, digest = write_evidence(directory, name, {
            **common, "capability": name, "result": result, "reason": why,
            "checked_at": moment, "cases": [item.as_dict() for item in outcomes]})
        relative = os.path.relpath(path, root)
        if name == "probe":
            last = outcomes[-1]
            probe_record = {"checked_at": moment, "campaign_id": campaign.id,
                            "requested_model": candidate.entry["model"],
                            "client_header_models": _safe_list(last.client_header_models),
                            "provider_confirmed_models": _safe_list(
                                last.provider_confirmed_models),
                            "served_model_source": last.served_model_source,
                            "ok": last.kind == "passed", "evidence_path": relative,
                            "evidence_sha256": digest}
        else:
            capabilities[name] = {"result": result, "checked_at": moment,
                                  "campaign_id": campaign.id, "evidence_path": relative,
                                  "evidence_sha256": digest,
                                  "reason": _safe(why)}
    calls = campaign.ledger.usage(window=campaign.window, campaign_id=campaign.id)[
        "per_candidate"].get(candidate.entry["candidate_id"], 0)

    def change(current):
        for entry in current["entries"]:
            if entry["candidate_id"] != candidate.entry["candidate_id"]:
                continue
            previous = entry["evidence"]["qualification"]
            merged = (dict(previous["capabilities"]) if previous
                      else shape.untested_capabilities())
            merged.update(capabilities)  # jamais un résultat remis à « untested »
            attempts = (list(previous["attempts"]) if previous else [])
            attempts.append({"campaign_id": campaign.id, "started_at": started_at,
                             "ended_at": moment, "outcome": outcome,
                             "calls_charged": calls, "reason": _safe(reason)})
            entry["evidence"]["qualification"] = {
                "campaign_id": campaign.id, "completed_at": moment, "state": outcome,
                "client_version": campaign.client_version, "cases_version": CASES_VERSION,
                "config_sha256": campaign.config_sha256,
                "policy_sha256": campaign.policy_sha256, "capabilities": merged,
                "attempts": attempts[-shape.MAX_ATTEMPTS_KEPT:]}
            if probe_record is not None:
                entry["evidence"]["probe"] = probe_record
            entry["qualification_state"] = outcome
        return current

    inventory.update_inventory(root, change)
    return {"candidate_id": candidate.entry["candidate_id"], "outcome": outcome,
            "reason": reason, "calls_charged": calls, "remediation": candidate.remediation,
            "requested_model": candidate.entry["model"],
            "served_identity": ("contradicted" if reason == "served_mismatch" else
                                served_identity(candidate.outcomes.get("probe", []))),
            "capabilities": {name: value["result"] for name, value in capabilities.items()}}


def served_identity(outcomes) -> str:
    """« provider_confirmed » seulement si le dernier probe a RÉUSSI avec la
    déclaration du fournisseur ; sinon « unconfirmed » (jamais déduit du modèle
    demandé). Un refus served_mismatch est « contradicted » (voir _record)."""
    last = outcomes[-1] if outcomes else None
    return ("provider_confirmed" if last is not None and last.kind == "passed"
            and last.served_model_source == "provider" else "unconfirmed")


def identity_text(model: str, identity: str) -> str:
    return f"modèle demandé : {model} ; " + {
        "provider_confirmed": "identité fournisseur confirmée",
        "contradicted": "identité fournisseur contredite (served_mismatch)",
    }.get(identity, "identité fournisseur non confirmée")


def _account_pools(profiles: Mapping[str, Mapping[str, Any]]):
    """Pool de compte Codex et ses limites de référence, comme pour les runs.

    La campagne garde en plus sa propre concurrence de 1 appel en vol (budget
    de campagne ouvert par le ledger), indépendante de la limite du compte.
    """
    from registry import lift_router_json, load_registry, with_reference_pools

    pool_id = "codex:account"
    try:
        pools = with_reference_pools(lift_router_json({"profiles": dict(profiles)}),
                                     load_registry(Path(__file__).resolve().parent)
                                     ).pools if profiles else {}
    except (KeyError, TypeError, ValueError):
        pools = {}
    limits = dict(pools[pool_id].limits) if pool_id in pools else {}
    return (pool_id,), ({pool_id: limits} if limits else {})


def run_campaign(runtime_root: str | Path, profiles: Mapping[str, Mapping[str, Any]], *,
                 dry_run: bool = False, now: Callable[[], datetime] | None = None,
                 launcher=launch_process, bench: Callable[[], Any] = run_full_bench,
                 sleep: Callable[[float], None] = time.sleep,
                 governor: ResourceGovernor | None = None, only_new: bool = False,
                 on_open: Callable[[str, list[str]], None] | None = None) -> dict[str, Any]:
    """``only_new`` (déclenchement automatique) : seuls les candidats jamais
    tentés. ``on_open`` : appelé une fois la campagne ouverte dans le ledger,
    avec son identifiant et les candidats qu'elle va tenter."""
    clock = now or (lambda: datetime.now(UTC))
    root = Path(runtime_root)
    report: dict[str, Any] = {"dry_run": dry_run, "refused": None, "campaign_id": None,
                              "candidates": [], "skipped": [], "bench": None, "config": None}
    try:
        policy = policies.load_policy(root)
    except policies.PolicyError as error:
        report["refused"] = f"policy_invalid ({error})"
        return report
    report["policy"] = {"enabled": policy["enabled"], "expires_at": policy["expires_at"]}
    reason = policies.inactive_reason(policy, clock())
    if reason is not None:
        report["refused"] = reason
        return report
    configuration = check_config(runner.potato_codex_qual_home())
    report["config"] = configuration.as_dict()
    if not configuration.ok:
        report["refused"] = "isolation_config"
        return report
    observation = read_codex_cache(origin=qual_origin(), now=clock())
    import model_discovery

    discovered = model_discovery.discover(root, profiles, now=clock(), persist=not dry_run,
                                          observations=(observation,))
    current = discovered.inventory
    eligible, skipped = planning.plan(current, policy, clock(),
                                      config_sha256=configuration.config_sha256)
    if only_new:
        new = planning.never_attempted(current, eligible)
        skipped += [(item, "already_attempted") for item in eligible if item not in new]
        eligible = new
    report["skipped"] = [{"candidate_id": item, "reason": why} for item, why in skipped]
    report["eligible"] = list(eligible)
    if dry_run or not eligible:
        if not eligible:
            report["refused"] = planning.source_reason(current, clock()) or "no_candidate"
        return report
    result = bench()
    report["bench"] = result.as_dict()
    if result.verdict != "passed":
        report["refused"] = f"isolation_bench_{result.verdict}"
        return report
    if result.served_confirmation == "unsafe":
        # Une protection de la lecture a cédé (secret rendu, canaux mélangés,
        # fausse ligne retenue) : rien n'est appelé.
        report["refused"] = "served_reading_unsafe"
        return report
    # Lecture seulement indisponible : la campagne continue, l'identité
    # fournisseur restera « non confirmée » ; les refus de modèle demeurent.
    source_version = (planning.qual_source(current)["last_valid"] or {}).get("client_version")
    if result.client_version is None or result.client_version != source_version:
        report["refused"] = "client_version_mismatch"
        return report
    ledger = QualificationLedger(governor or ResourceGovernor(root), now=clock)
    budget, durations = policy["budget"], policy["durations"]
    try:
        campaign_id = ledger.open_campaign(
            policy_sha256=policies.digest(policy),
            duration=timedelta(minutes=durations["campaign_minutes"]),
            calls_cap=budget["max_calls_per_campaign"])
    except QualificationRefused as refused:
        report["refused"] = refused.code
        return report
    pool_ids, pool_limits = _account_pools(profiles)
    campaign = Campaign(root, policy, now=clock, launcher=launcher, sleep=sleep,
                        config_sha256=configuration.config_sha256,
                        client_version=result.client_version, bench=result.as_dict(),
                        ledger=ledger, pool_ids=pool_ids, pool_limits=pool_limits)
    campaign.id = report["campaign_id"] = campaign_id
    failures = 0
    entries = {entry["candidate_id"]: entry for entry in current["entries"]}
    try:
        if on_open is not None:
            on_open(campaign_id, list(eligible[:budget["max_candidates_per_campaign"]]))
        for candidate_id in eligible[:budget["max_candidates_per_campaign"]]:
            try:
                ledger.acquire_lease(campaign_id, candidate_id,
                                     duration=timedelta(minutes=durations["candidate_minutes"]),
                                     calls_cap=budget["max_calls_per_candidate"])
            except QualificationRefused as refused:
                report["skipped"].append({"candidate_id": candidate_id, "reason": refused.code})
                continue
            started_at = stamp(clock())
            candidate = _Candidate(entries[candidate_id], campaign)
            stop = None
            for stage, capabilities in STAGES:
                wanted = tuple(name for name in capabilities
                               if name == "probe" or name in policy["capabilities"])
                if not wanted:
                    continue
                stop = candidate.run_stage(stage, wanted) or candidate.stop_reason
                if stop is not None:
                    break
            summary = _record(root, campaign, candidate, started_at, stop)
            ledger.close_lease(campaign_id, candidate_id, summary["outcome"])
            report["candidates"].append(summary)
            if summary["remediation"]:
                report["remediation"] = summary["remediation"]
            if summary["outcome"] in ("rejected", "inconclusive"):
                failures += 1
            if (failures >= policy["stop"]["after_candidate_failures"]
                    or campaign.infra_stop() or (stop or "").startswith("stop:")):
                report["stopped"] = stop or "candidate_failures"
                break
    finally:
        ledger.close_campaign(campaign_id, report.get("stopped") or "completed")
    report["usage"] = ledger.usage(window=campaign.window, campaign_id=campaign_id)
    return report


def render_report(report: Mapping[str, Any]) -> list[str]:
    lines = ["QUALIFICATION AUTOMATIQUE" + (" (dry-run : aucun appel)" if report["dry_run"]
                                         else "")]
    if report.get("refused"):
        lines.append(f"  Refus : {report['refused']}")
    config = report.get("config")
    if config and not config["ok"]:
        lines.append(f"  Configuration du dossier Codex dédié : {config['reason']}")
    bench = report.get("bench")
    if bench:
        lines.append(f"  Banc G5 : {bench['verdict']} — {bench['reason']} "
                     f"(client {bench['client_version'] or '?'})")
        failing = {name: value for name, value in (bench.get("served_checks") or {}).items()
                   if value != "ok"}
        state = bench.get("served_confirmation")
        if state == "available" and not failing:
            lines.append("    Modèle servi : lecture de l'en-tête openai-model vérifiée "
                         "(identique, différent, absent ; fausses lignes ignorées)")
        else:
            lines.append("    Modèle servi : "
                         + ("lecture non sûre, campagne refusée" if state == "unsafe" else
                            "lecture indisponible sur ce client (identité fournisseur "
                            "non confirmée, campagne non bloquée)")
                         + "".join(f" — {name} : {value}" for name, value in failing.items()))
        if bench["blocked_external_attempts"]:
            lines.append("    Tentatives extérieures bloquées par le proxy témoin : "
                         + ", ".join(bench["blocked_external_attempts"])
                         + " (isolation réseau complète non prouvée)")
    for item in report.get("candidates", []):
        capabilities = ", ".join(f"{name} {value}" for name, value in item["capabilities"].items())
        lines.append(f"  {item['candidate_id']} : {item['outcome']}"
                     f"{' (' + item['reason'] + ')' if item['reason'] else ''} — "
                     f"{item['calls_charged']} appel(s) comptés — {capabilities or 'aucune'}")
        if item.get("requested_model"):
            lines.append("    " + identity_text(item["requested_model"],
                                               item.get("served_identity", "unconfirmed")))
    for item in report.get("skipped", []):
        lines.append(f"  écarté {item['candidate_id']} : {item['reason']}")
    if report.get("remediation"):
        lines.append(f"  Reconnexion du dossier dédié (par l'opérateur) : {report['remediation']}")
    usage = report.get("usage")
    if usage:
        lines.append(f"  Appels comptés : campagne {usage['campaign_used']}, "
                     f"fenêtre glissante {usage['window_used']}")
    return lines


def dumps(report: Mapping[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
