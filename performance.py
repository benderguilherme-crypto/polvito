"""Instantané de performance versionné, lu par la sélection.

Le module ne lit que des résultats réellement enregistrés et sépare trois
natures d'échec : une panne de fournisseur ou de runtime ne devient jamais
une mauvaise note du modèle. Il ne décide de rien : il expose des mesures.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


class SnapshotError(ValueError):
    """Une mesure ne respecte pas le contrat de l'instantané."""


MEASURED = "measured"
INSUFFICIENT = "insufficient_data"

# Dimensions lues dans l'instantané ; aucune n'est inventée ici.
TECHNICAL_DIMENSION = "technical"
TECHNICAL_KEY = "launch"
CONTROL_DIMENSION = "control"
OUTCOME_DIMENSION = "outcome"
FALSE_ACCEPT_KEY = "false_accept"
# Signaux RELATIFS : une victoire ou une défaite face à d'autres candidats
# (`arena_outcomes.ARENA_SIGNAL`). Perdre une comparaison ne dit pas qu'un
# modèle échoue à la tâche ; seules les recettes officielles le disent.
RELATIVE_SIGNALS = frozenset({"arena_comparison"})
# Dimensions qui portent une qualité VÉRIFIÉE (recettes officielles ou benchmark
# noté). `role/…` dit seulement qu'un lancement s'est terminé.
VERIFIED_QUALITY_DIMENSIONS = frozenset({"outcome", "benchmark_category"})


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


@dataclass(frozen=True)
class Evidence:
    """Une mesure retenue pour un profil, avec sa provenance."""

    dimension: str
    key: str
    successes: int
    task_failures: int
    infra_failures: int
    sample_count: int
    mean_duration_seconds: float | None
    status: str
    # Part de ces comptes venue de comparaisons relatives (Arena) : victoires,
    # puis victoires + défaites. Zéro pour toute autre dimension.
    relative_successes: int = 0
    relative_attempts: int = 0
    # Contexte dans lequel la durée moyenne a été mesurée (même dimension, même
    # jeu de cas, même environnement d'exécution) ; None = non contrôlé. Deux
    # durées ne se comparent que sous un même contexte connu.
    latency_context: str | None = None

    @property
    def absolute_trial(self) -> tuple[int, int]:
        """Réussites et essais ABSOLUS (recettes officielles), hors comparaisons."""
        return (self.successes - self.relative_successes,
                self.quality_attempts - self.relative_attempts)

    @property
    def quality_attempts(self) -> int:
        # Les pannes d'infrastructure et de runtime ne comptent jamais contre
        # la compétence du modèle : elles sortent du dénominateur.
        return self.successes + self.task_failures

    @property
    def quality(self) -> float | None:
        return self.successes / self.quality_attempts if self.quality_attempts else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension, "key": self.key, "status": self.status,
            "successes": self.successes, "task_failures": self.task_failures,
            "infra_failures": self.infra_failures, "sample_count": self.sample_count,
            "quality": None if self.quality is None else round(self.quality, 6),
            "mean_duration_seconds": self.mean_duration_seconds,
            "latency_context": self.latency_context,
        }


def _canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def _relative_counts(entry: Mapping[str, Any]) -> tuple[int, int]:
    """Victoires et comparaisons relatives d'un outcome, lues dans sa provenance.

    `by_signal` est écrit par la compilation ; un ancien instantané sans cette
    ventilation est lu comme entièrement absolu, c'est-à-dire comme avant.
    """
    provenance = entry.get("provenance")
    by_signal = provenance.get("by_signal") if isinstance(provenance, Mapping) else None
    if not isinstance(by_signal, Mapping):
        return 0, 0
    wins = losses = 0
    for signal in RELATIVE_SIGNALS:
        counts = by_signal.get(signal)
        if isinstance(counts, Mapping):
            wins += max(0, int(counts.get("success", 0) or 0))
            losses += max(0, int(counts.get("failure", 0) or 0))
    successes = int(entry.get("success_count", 0))
    attempts = successes + int(entry.get("task_failure_count", 0))
    # Une provenance incohérente ne peut pas fabriquer plus d'essais qu'il n'y en a.
    wins, total = min(wins, successes), min(wins + losses, attempts)
    return wins, max(wins, total)


def _latency_context(dimension: str, key: str, entry: Mapping[str, Any]) -> str | None:
    """Contexte de mesure d'une durée, seulement s'il est contrôlé et enregistré.

    Seul un benchmark fixe le jeu de cas ; son environnement d'exécution
    (confinement) doit en plus être unique et connu. Toute autre durée (lancements
    réels de tailles diverses, outcomes) reste non contrôlée : None.
    """
    if dimension != "benchmark_category":
        return None
    provenance = entry.get("provenance")
    if not isinstance(provenance, Mapping):
        return None
    environment = provenance.get("execution_context")
    cases = provenance.get("case_ids")
    if not isinstance(environment, str) or not environment or environment == "mixed" \
            or not isinstance(cases, list) or not cases:
        return None
    digest = hashlib.sha256(_canonical(sorted(set(map(str, cases)))).encode()).hexdigest()[:16]
    return f"benchmark_category/{key}|cases={digest}|environment={environment}"


class PerformanceSnapshot:
    """Vue figée et identifiée des mesures compilées hors-run.

    L'instantané ne se met jamais à jour tout seul : une mesure arrivée après
    la décision d'une tâche ne peut pas rerouter cette tâche.
    """

    def __init__(self, payload: Mapping[str, Any] | None = None):
        data = dict(payload or {"qualifications": [], "min_samples": 1})
        entries = data.get("qualifications", [])
        if not isinstance(entries, list):
            raise SnapshotError("snapshot qualifications must be a list")
        self.min_samples = int(data.get("min_samples", 1))
        self._index: dict[tuple[str, str, str], Mapping[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, Mapping):
                raise SnapshotError("snapshot qualification must be an object")
            key = (str(entry["profile_id"]), str(entry["dimension"]), str(entry["key"]))
            # Une même clé mesurée plusieurs fois garde l'échantillon le plus large.
            current = self._index.get(key)
            if current is None or entry.get("sample_count", 0) > current.get("sample_count", 0):
                self._index[key] = entry
        # Méthodes notées par grille indépendante (`method_learning`) : par type de
        # tâche et topologie exécutée ; absentes d'un ancien instantané, rien n'est lu.
        self._methods: dict[tuple[str, str], Mapping[str, Any]] = {}
        for method in data.get("methods", []) or []:
            if isinstance(method, Mapping):
                self._methods[(str(method["task_type"]), str(method["topology"]))] = method
        self.id = "sha256:" + hashlib.sha256(
            (_canonical(data) + "\n").encode("utf-8")
        ).hexdigest()

    @classmethod
    def empty(cls) -> "PerformanceSnapshot":
        return cls(None)

    @classmethod
    def load(cls, path: str | Path) -> "PerformanceSnapshot":
        """Charge l'artifact canonique produit par `potato qualification compile`."""
        from qualification import load_qualifications

        return cls(load_qualifications(path))

    def method_trial(self, task_type: str, topology: str) -> tuple[int, int]:
        """(justes, notés) des runs de ce type de tâche sous cette topologie."""
        method = self._methods.get((task_type, topology))
        if method is None:
            return 0, 0
        return int(method.get("success_count", 0)), int(method.get("sample_count", 0))

    def method_graded_runs(self, task_type: str,
                           topology: str) -> list[Mapping[str, Any]] | None:
        """Runs notés par (tâche, auteurs, modèles servis) ; None pour une mesure
        compilée avant ce détail (elle reste lisible, mais ne dit pas ce qu'elle compare)."""
        method = self._methods.get((task_type, topology))
        if method is None:
            return []
        found = method.get("graded_runs")
        return list(found) if isinstance(found, list) else None

    def method_coverage(self, task_type: str, topology: str) -> tuple[int, int]:
        """(jugés, tentés) : les runs tentés comptent ceux sans note de grille (refus,
        échec technique, inconnu) et les notes neutres ; un ancien instantané sans
        couverture ne connaît que ses runs notés."""
        method = self._methods.get((task_type, topology))
        if method is None:
            return 0, 0
        judged = int(method.get("sample_count", 0))
        coverage = method.get("coverage")
        if isinstance(coverage, Mapping):
            return judged, int(coverage.get("attempted", judged))
        return judged, judged + int(method.get("neutral_count", 0))

    def entry(self, profile_id: str, dimension: str, key: str) -> Mapping[str, Any] | None:
        return self._index.get((profile_id, dimension, key))

    def evidence(
        self, profile_id: str, keys: Sequence[tuple[str, str]], *,
        prefer_absolute: bool = False,
    ) -> Evidence | None:
        """Première mesure disponible dans l'ordre de pertinence déclaré.

        ``prefer_absolute`` (lecture calibrée seulement) : une mesure faite
        uniquement de comparaisons relatives (Arena) ne masque plus une mesure
        absolue suffisante plus loin dans la même chaîne de pertinence (recettes
        officielles ou benchmark, ``VERIFIED_QUALITY_DIMENSIONS``). La complétion
        technique (``role/…``) n'est jamais une qualité : elle ne passe pas devant.
        """
        if prefer_absolute:
            first = self.evidence(profile_id, keys)
            if first is None or first.status != MEASURED or first.absolute_trial[1] > 0:
                return first
            following = list(keys)[list(keys).index((first.dimension, first.key)) + 1:]
            for dimension, key in following:
                if dimension not in VERIFIED_QUALITY_DIMENSIONS:
                    continue
                found = self.evidence(profile_id, ((dimension, key),))
                if found is not None and found.status == MEASURED \
                        and found.absolute_trial[1] > 0:
                    return found
            return first
        weak: Evidence | None = None
        weak_outcome: Evidence | None = None
        for dimension, key in keys:
            entry = self.entry(profile_id, dimension, key)
            if entry is None:
                continue
            relative = (0, 0)
            if dimension == OUTCOME_DIMENSION:
                relative = _relative_counts(entry)
            found = Evidence(
                dimension=dimension, key=key,
                successes=int(entry.get("success_count", 0)),
                task_failures=int(entry.get("task_failure_count", 0)),
                infra_failures=int(entry.get("infra_failure_count", 0)),
                sample_count=int(entry.get("sample_count", 0)),
                mean_duration_seconds=entry.get("mean_duration_seconds"),
                status=str(entry.get("status", INSUFFICIENT)),
                relative_successes=relative[0], relative_attempts=relative[1],
                latency_context=_latency_context(dimension, key, entry),
            )
            if found.status == MEASURED:
                return found
            # Un outcome encore insuffisant ne remplace pas la mesure faible
            # d'avant : sans outcome mesuré, le repli reste exactement l'ancien.
            if dimension == OUTCOME_DIMENSION:
                weak_outcome = weak_outcome or found
            else:
                weak = weak or found
        return weak or weak_outcome

    def reliability(self, profile_id: str) -> tuple[float | None, float | None, float | None]:
        """Fiabilité de lancement, fiabilité de protocole et latence technique."""
        entry = self.entry(profile_id, TECHNICAL_DIMENSION, TECHNICAL_KEY)
        if entry is None or entry.get("status") != MEASURED:
            return None, None, None
        samples = int(entry.get("sample_count", 0))
        failures = entry.get("failure_counts", {}) or {}
        invalid = int(failures.get("invalid_output", 0))
        protocol = None if not samples else 1.0 - invalid / samples
        return entry.get("success_rate"), protocol, entry.get("mean_duration_seconds")

    def reliability_trial(self, profile_id: str) -> tuple[int, int] | None:
        """Succès et lancements mesurés derrière la fiabilité : sa taille compte."""
        entry = self.entry(profile_id, TECHNICAL_DIMENSION, TECHNICAL_KEY)
        if entry is None or entry.get("status") != MEASURED:
            return None
        return int(entry.get("success_count", 0)), int(entry.get("sample_count", 0))

    def false_accept_rate(self, profile_id: str) -> float | None:
        """Taux de faux PASS lorsqu'il est réellement mesuré, sinon rien."""
        entry = self.entry(profile_id, CONTROL_DIMENSION, FALSE_ACCEPT_KEY)
        if entry is None or entry.get("status") != MEASURED:
            return None
        return entry.get("success_rate")


def wilson_interval(successes: int, attempts: int, confidence: float) -> tuple[float, float]:
    """Intervalle de Wilson ; il dit quand une hiérarchie n'est pas justifiée."""
    if attempts <= 0:
        return 0.0, 1.0
    # 95 % → 1.959964 ; toute autre confiance retombe sur la même table courte.
    z = {0.9: 1.644854, 0.95: 1.959964, 0.99: 2.575829}.get(round(confidence, 2), 1.959964)
    rate = successes / attempts
    denominator = 1 + z * z / attempts
    centre = (rate + z * z / (2 * attempts)) / denominator
    spread = z * math.sqrt(rate * (1 - rate) / attempts + z * z / (4 * attempts * attempts))
    spread /= denominator
    return max(0.0, centre - spread), min(1.0, centre + spread)


def difference_lower_bound(first: tuple[int, int], second: tuple[int, int],
                           confidence: float) -> float:
    """Borne basse de p(first) − p(second) (méthode hybride de Newcombe sur les
    intervalles de Wilson) : sert à une preuve de NON-INFÉRIORITÉ, que l'absence de
    différence significative ne remplace jamais. Petits effectifs : borne large."""
    if first[1] <= 0 or second[1] <= 0:
        return -1.0
    rate_first, rate_second = first[0] / first[1], second[0] / second[1]
    low_first, _ = wilson_interval(first[0], first[1], confidence)
    _, high_second = wilson_interval(second[0], second[1], confidence)
    return (rate_first - rate_second) - math.sqrt(
        (rate_first - low_first) ** 2 + (high_second - rate_second) ** 2)


def _fisher_p_value(first: tuple[int, int], second: tuple[int, int]) -> float:
    """Test exact de Fisher (bilatéral) sur deux proportions."""
    successes_first, attempts_first = first
    successes_second, attempts_second = second
    total = attempts_first + attempts_second
    drawn = successes_first + successes_second
    denominator = math.comb(total, drawn)

    def probability(value: int) -> float:
        return (math.comb(attempts_first, value)
                * math.comb(attempts_second, drawn - value)) / denominator

    observed = probability(successes_first)
    low, high = max(0, drawn - attempts_second), min(drawn, attempts_first)
    return min(1.0, math.fsum(
        value for value in (probability(item) for item in range(low, high + 1))
        if value <= observed * (1 + 1e-9)
    ))


def distinguishable(
    first: tuple[int, int], second: tuple[int, int], confidence: float,
    *, exact_small_samples: bool = False,
) -> bool:
    """Deux réussites sur deux effectifs sont-elles réellement différentes ?

    Test z sur deux proportions, avec proportion groupée. Comparer deux
    intervalles de confiance isolés serait trop conservateur : deux modèles
    réellement séparés paraîtraient équivalents, et le classement retomberait
    silencieusement sur un ordre arbitraire. Ici, tant que l'écart n'est pas
    significatif, aucune hiérarchie n'est affirmée.

    ``exact_small_samples`` : quand un effectif attendu passe sous 5 (règle de
    Cochran), l'approximation normale exagère les écarts — 3/3 contre 0/3
    paraît « significatif » au test z alors que le test exact ne l'est pas. On
    bascule alors sur le test exact de Fisher. Sans l'option, rien ne change.
    """
    successes_first, attempts_first = first
    successes_second, attempts_second = second
    if attempts_first <= 0 or attempts_second <= 0:
        return False
    if exact_small_samples:
        total = attempts_first + attempts_second
        drawn = successes_first + successes_second
        expected = min(
            attempts * share / total
            for attempts in (attempts_first, attempts_second)
            for share in (drawn, total - drawn)
        )
        if expected < 5:
            return _fisher_p_value(first, second) <= 1.0 - confidence
    rate_first = successes_first / attempts_first
    rate_second = successes_second / attempts_second
    pooled = (successes_first + successes_second) / (attempts_first + attempts_second)
    spread = pooled * (1 - pooled) * (1 / attempts_first + 1 / attempts_second)
    if spread <= 0:
        return rate_first != rate_second
    z = {0.9: 1.644854, 0.95: 1.959964, 0.99: 2.575829}.get(round(confidence, 2), 1.959964)
    return abs(rate_first - rate_second) / math.sqrt(spread) >= z
