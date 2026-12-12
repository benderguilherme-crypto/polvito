"""Sélection de profils par mérite mesuré, sans nom de fournisseur.

Deux étages strictement séparés :

* ÉTAGE A — autorité : contraintes opérateur, accès, politique de données,
  permissions, capacités techniques, qualification de rôle, santé, budget.
  Une mesure n'accorde jamais un droit ; elle ne peut que départager ce que
  l'autorité a déjà admis.
* ÉTAGE B — mérite : classement explicable entre les seuls profils admissibles.

Le module ne connaît aucun fournisseur, aucune famille, aucun modèle : tout
vient de l'inventaire, du registre et d'un instantané de mesures versionné.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence

from performance import (
    INSUFFICIENT, MEASURED, VERIFIED_QUALITY_DIMENSIONS, Evidence,
    PerformanceSnapshot, SnapshotError, distinguishable, wilson_interval,
)
from ranking import prefer_distinct_families, rank_profiles


class SelectionError(SnapshotError):
    """Une entrée de sélection ne respecte pas son contrat."""


# Motifs d'exclusion, dans l'ordre où l'autorité les applique.
EXCLUSION_REASONS = (
    "operator_excluded", "not_in_allowlist", "forced_profile_mismatch",
    "provider_unavailable", "data_policy_mismatch", "capability_not_validated",
    "qualification_missing", "unavailable", "provider_unhealthy",
    "role_conflict", "budget_refused",
)


@dataclass(frozen=True)
class SelectionPolicy:
    """Politique explicite et auditable ; aucun poids caché."""

    name: str
    # Plancher de qualité sous lequel une mesure devient une contre-indication.
    quality_floor: float = 0.5
    # Marge en deçà de laquelle deux qualités sont traitées comme équivalentes,
    # en plus du test statistique. Zéro = seul le test statistique décide.
    indistinguishable_margin: float = 0.0
    confidence: float = 0.95
    # Lecture calibrée des preuves (classement « shadow » tant qu'elle n'est
    # pas validée) : une défaite relative (Arena) n'est jamais une incapacité,
    # une infériorité exige une preuve statistique, et les petits effectifs
    # passent par un test exact. Désactivée, le classement est exactement
    # celui d'avant.
    calibrated: bool = False
    # Portée de la lecture calibrée, pour la trace seulement : « shadow »
    # (affichage, rien n'est appliqué) ou « run » (essai explicitement autorisé
    # pour un run). Elle ne change aucun classement.
    scope: str = "shadow"

    def __post_init__(self) -> None:
        if self.name not in POLICY_NAMES:
            raise SelectionError(f"unknown selection policy: {self.name}")
        if self.scope not in ("shadow", "run"):
            raise SelectionError(f"unknown calibrated scope: {self.scope}")
        if not 0.0 <= self.quality_floor <= 1.0:
            raise SelectionError("quality_floor must sit between zero and one")
        if not 0.0 <= self.indistinguishable_margin <= 1.0:
            raise SelectionError("indistinguishable_margin must sit between zero and one")


POLICY_NAMES = ("quality_first", "balanced", "cost_first", "latency_first")
POLICIES: dict[str, SelectionPolicy] = {
    "quality_first": SelectionPolicy("quality_first"),
    "balanced": SelectionPolicy("balanced", indistinguishable_margin=0.05),
    "cost_first": SelectionPolicy("cost_first"),
    "latency_first": SelectionPolicy("latency_first"),
}


def resolve_policy(policy: str | SelectionPolicy | None) -> SelectionPolicy:
    if policy is None:
        return POLICIES["quality_first"]
    if isinstance(policy, SelectionPolicy):
        return policy
    if policy not in POLICIES:
        raise SelectionError(f"unknown selection policy: {policy}")
    return POLICIES[policy]


def calibrated_policy(policy: str | SelectionPolicy | None, *,
                      scope: str = "shadow") -> SelectionPolicy:
    """La même politique, en lecture calibrée : classement shadow, ou run autorisé."""
    return replace(resolve_policy(policy), calibrated=True, scope=scope)


@dataclass(frozen=True)
class SelectionConstraints:
    """Limites fournies par l'opérateur ; elles restreignent, jamais n'accordent."""

    allowed_profiles: frozenset[str] | None = None
    excluded_profiles: frozenset[str] = frozenset()
    forced_profile: str | None = None
    # Santé observée du fournisseur, fournie par le runtime. Une indisponibilité
    # exclut sans effacer les qualifications historiques du profil.
    health: Mapping[str, bool] = field(default_factory=dict)

    @classmethod
    def build(cls, raw: Mapping[str, Any] | None) -> "SelectionConstraints":
        if raw is None:
            return cls()
        allowed = raw.get("allowed_profiles")
        forced = raw.get("forced_profile")
        if forced is not None and not isinstance(forced, str):
            raise SelectionError("forced_profile must be one profile id")
        return cls(
            allowed_profiles=None if allowed is None else frozenset(allowed),
            excluded_profiles=frozenset(raw.get("excluded_profiles", ())),
            forced_profile=forced,
            health=dict(raw.get("health", {})),
        )


@dataclass(frozen=True)
class Merit:
    """Vecteur de mérite d'un candidat : chaque composante reste lisible."""

    profile_id: str
    family: Any
    evidence: Evidence | None
    quality: float | None
    interval: tuple[float, float]
    trial: tuple[int, int]
    sufficient: bool
    false_accept: float | None
    reliability: float | None
    protocol: float | None
    cost: float | None
    latency: float | None
    declared: float
    # Succès et lancements derrière la fiabilité fournisseur, quand mesurés.
    reliability_trial: tuple[int, int] | None = None
    # Contexte de mesure de `latency` (voir performance._latency_context) ;
    # None = durée non contrôlée, jamais comparée dans un départage calibré.
    latency_context: str | None = None
    # Mesure de banc reprise d'un autre profil du MÊME modèle (voir `_merit`).
    measured_from: str | None = None
    # Accès aux crédits plus limités, déclaré (`options.scarce_credits`) : à qualité non
    # départagée, il passe après les autres ; ce n'est ni une note ni une mesure.
    scarce: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            **({"measured_from": self.measured_from} if self.measured_from else {}),
            **({"scarce_credits": True} if self.scarce else {}),
            "profile_id": self.profile_id,
            "quality": None if self.quality is None else round(self.quality, 6),
            "quality_interval": [round(value, 6) for value in self.interval],
            "data_sufficiency": MEASURED if self.sufficient else INSUFFICIENT,
            "false_accept_rate": self.false_accept,
            "provider_reliability": self.reliability,
            "protocol_reliability": None if self.protocol is None else round(self.protocol, 6),
            "cost": self.cost, "latency_seconds": self.latency,
            "latency_context": self.latency_context,
            "declared_qualification": self.declared,
            "evidence": None if self.evidence is None else self.evidence.as_dict(),
        }


def _descending(value: float | None) -> tuple[int, float]:
    # Une valeur inconnue ne bat jamais une valeur connue meilleure.
    return (1, 0.0) if value is None else (0, -value)


def _ascending(value: float | None) -> tuple[int, float]:
    return (1, 0.0) if value is None else (0, value)


def _rate(
    value: float | None, floor: float, *, higher_is_better: bool = True,
) -> tuple[int, float]:
    """Un taux mesuré compte pour vous s'il passe le plancher, contre vous sinon.

    Le silence n'est ni l'un ni l'autre : il se place entre les deux. Sans cette
    règle, un fournisseur dont on a mesuré zéro réussite passerait devant un
    profil dont on n'a simplement rien mesuré, ce qui est l'inverse du sens de
    la mesure.
    """
    if value is None:
        return (1, 0.0)
    strength = value if higher_is_better else 1.0 - value
    return (0 if strength >= floor else 2, -strength)


def _least_measured(merit: "Merit") -> int:
    return merit.trial[1] if merit.sufficient else 0


def _scarce(profile: Mapping[str, Any]) -> bool:
    options = profile.get("options", {})
    return isinstance(options, Mapping) and options.get("scarce_credits") is True


def _profile_cost(profile: Mapping[str, Any]) -> float | None:
    """Coût déclaré au catalogue ; absent, il ne départage rien."""
    options = profile.get("options", {})
    cost = options.get("cost_per_invocation") if isinstance(options, Mapping) else None
    if cost is None:
        return None
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
        raise SelectionError(f"cost_per_invocation must be a non-negative number: {profile.get('id')}")
    return float(cost)


def _declared(profile: Mapping[str, Any], key: str | None) -> float:
    options = profile.get("options", {})
    scores = options.get("qualifications", {}) if isinstance(options, Mapping) else {}
    if key is None or not isinstance(scores, Mapping):
        return 0.0
    return float(scores.get(key, 0) or 0)


def _merit(
    profile: Mapping[str, Any], snapshot: PerformanceSnapshot,
    evidence_keys: Sequence[tuple[str, str]], declared_key: str | None,
    policy: SelectionPolicy,
) -> Merit:
    profile_id = str(profile["id"])
    # Lecture calibrée : une mesure absolue suffisante n'est plus masquée par
    # une mesure faite seulement de comparaisons Arena (relatives).
    evidence = (snapshot.evidence(profile_id, evidence_keys, prefer_absolute=True)
                if policy.calibrated else snapshot.evidence(profile_id, evidence_keys))
    # Un banc mesure un MODÈLE par son propre client, avec les outils que le cas exige
    # (écriture dans un clone isolé pour une correction) : sa mesure vaut pour tout
    # profil du même modèle qui n'a rien de mesuré lui-même. Réel (1er nov.) : un
    # modèle mesuré sous son profil de lecture laissait son profil rédacteur (même
    # modèle) « sans mesure », et ce rédacteur perdait toujours.
    options = profile.get("options") if isinstance(profile.get("options"), Mapping) else {}
    siblings = [str(item) for item in options.get("measured_from") or ()]
    measured_from = None
    if evidence is None or evidence.status != MEASURED:
        bench_keys = [key for key in evidence_keys if key[0] == "benchmark_category"]
        for sibling in siblings if bench_keys else ():
            borrowed = snapshot.evidence(sibling, bench_keys)
            if borrowed is not None and borrowed.status == MEASURED:
                evidence, measured_from = borrowed, sibling
                break
    sufficient = evidence is not None and evidence.status == MEASURED
    quality = evidence.quality if sufficient else None
    interval = (
        wilson_interval(evidence.successes, evidence.quality_attempts, policy.confidence)
        if sufficient and evidence is not None and evidence.quality_attempts
        else (0.0, 1.0)
    )
    reliability, protocol, technical_latency = snapshot.reliability(profile_id)
    reliability_source = profile_id
    if reliability is None:
        # Fiabilité de lancement : même modèle ET même client (même chemin d'accès).
        for sibling in options.get("launch_siblings") or ():
            if snapshot.reliability(str(sibling))[0] is not None:
                reliability_source = str(sibling)
                reliability, protocol, technical_latency = snapshot.reliability(reliability_source)
                break
    from_evidence = evidence is not None and evidence.mean_duration_seconds is not None
    latency = evidence.mean_duration_seconds if from_evidence else technical_latency
    latency_context = evidence.latency_context if from_evidence else None
    trial = (
        (evidence.successes, evidence.quality_attempts)
        if sufficient and evidence is not None else (0, 0)
    )
    return Merit(
        profile_id=profile_id, family=profile.get("family"), evidence=evidence,
        quality=quality, interval=interval, trial=trial, sufficient=quality is not None,
        false_accept=snapshot.false_accept_rate(profile_id),
        reliability=reliability, protocol=protocol, cost=_profile_cost(profile),
        latency=latency, declared=_declared(profile, declared_key),
        reliability_trial=getattr(snapshot, "reliability_trial", lambda _: None)(
            reliability_source),
        latency_context=latency_context, measured_from=measured_from,
        scarce=_scarce(profile),
    )


def _reliability_bound(merit: Merit, policy: SelectionPolicy) -> tuple[int, float]:
    """Fiabilité tenant compte de l'échantillon : borne basse de Wilson.

    Le plancher reste jugé sur le taux observé (palier) ; dans un palier, la
    borne basse ordonne, si bien qu'un petit échantillon parfait (3/3) ne
    passe pas devant une longue série parfaite (13/13) à métier égal.
    """
    if merit.reliability is None:
        return (1, 0.0)
    bucket = 0 if merit.reliability >= policy.quality_floor else 2
    trial = merit.reliability_trial
    if trial is None or trial[1] <= 0:
        return (bucket, -merit.reliability)
    return (bucket, -wilson_interval(trial[0], trial[1], policy.confidence)[0])


def _secondary(merit: Merit, policy: SelectionPolicy) -> tuple[Any, ...]:
    """Départage à qualité indistinguable : risque, fiabilité, coût, latence."""
    if policy.name == "quality_first":
        # Ordre interne d'un groupe de fiabilités statistiquement équivalentes
        # (`_secondary_sorted`) : les qualifications métier passent avant la
        # borne de Wilson, et seule une latence du même rôle départage encore.
        role_latency = merit.evidence.mean_duration_seconds if merit.evidence else None
        return (
            _rate(merit.protocol, policy.quality_floor),
            # À qualité non séparée, le moins mesuré d'abord, avant toute note déclarée
            # (voir CALIBRATED_TIE_BREAK) ; sans mesure, neutre pour tous.
            _ascending(merit.cost), merit.scarce, _least_measured(merit),
            _descending(merit.declared),
            _reliability_bound(merit, policy), _ascending(role_latency), merit.profile_id,
        )
    return (
        _rate(merit.false_accept, policy.quality_floor, higher_is_better=False),
        _rate(merit.reliability, policy.quality_floor),
        _rate(merit.protocol, policy.quality_floor),
        _ascending(merit.cost), merit.scarce, _ascending(merit.latency),
        _descending(merit.declared), merit.profile_id,
    )


def _secondary_sorted(merits: Sequence[Merit], policy: SelectionPolicy) -> list[Merit]:
    """Départage secondaire d'une liste de profils.

    En `quality_first`, la fiabilité ne crée une hiérarchie que si le test
    statistique la justifie : les profils dont les séries de lancements ne
    sont pas significativement différentes (3/3 contre 13/13, par exemple)
    forment un groupe, départagé ensuite par les qualifications métier. Les
    autres politiques gardent leur ordre inchangé.
    """
    if policy.name != "quality_first":
        return sorted(merits, key=lambda item: _secondary(item, policy))

    def risk(item: Merit) -> tuple[int, float]:
        return _rate(item.false_accept, policy.quality_floor, higher_is_better=False)

    ordered = sorted(merits, key=lambda item: (
        risk(item), _reliability_bound(item, policy), item.profile_id))
    groups: list[list[Merit]] = []
    for merit in ordered:
        if groups:
            leader = groups[-1][0]
            same_band = (risk(leader) == risk(merit) and
                         _reliability_bound(leader, policy)[0] == _reliability_bound(merit, policy)[0])
            trials = (leader.reliability_trial, merit.reliability_trial)
            separated = None not in trials and distinguishable(*trials, policy.confidence)
            if same_band and not separated:
                groups[-1].append(merit)
                continue
        groups.append([merit])
    return [item for group in groups
            for item in sorted(group, key=lambda item: _secondary(item, policy))]


# Départage calibré d'un palier non séparé, dans cet ordre : chaque critère n'agit
# que si les précédents sont égaux ; les notes déclarées ne viennent qu'en dernier.
# À qualité non séparée, le moins mesuré passe d'abord (« least_measured ») : le travail
# va là où l'incertitude est la plus grande, et la mesure s'équilibre au lieu de
# s'accumuler sur le premier choisi (biais de sélection réel, campagnes d'octobre).
CALIBRATED_TIE_BREAK = ("protocol", "technical_reliability", "known_cost", "latency",
                        "scarce_credits", "least_measured", "declared_qualification",
                        "profile_id")


def _reliability_ranks(merits: Sequence[Merit], policy: SelectionPolicy) -> dict[str, int]:
    """Rangs de fiabilité technique : un écart ne compte que s'il est significatif."""
    ordered = sorted(merits, key=lambda item: (_reliability_bound(item, policy), item.profile_id))
    ranks: dict[str, int] = {}
    leader, rank = None, 0
    for merit in ordered:
        if leader is not None:
            same_band = _reliability_bound(leader, policy)[0] == _reliability_bound(merit, policy)[0]
            trials = (leader.reliability_trial, merit.reliability_trial)
            separated = None not in trials and distinguishable(
                *trials, policy.confidence, exact_small_samples=True)
            if not same_band or separated:
                leader, rank = merit, rank + 1
        else:
            leader = merit
        ranks[merit.profile_id] = rank
    return ranks


def latency_comparability(merits: Sequence[Merit]) -> dict[str, Any]:
    """Les latences d'un groupe se comparent-elles ? Seulement si chacune est connue
    et mesurée sous un même contexte contrôlé (même jeu de cas, même environnement)."""
    contexts = {item.profile_id: item.latency_context for item in merits}
    missing = sorted(item.profile_id for item in merits if item.latency is None)
    uncontrolled = sorted(key for key, value in contexts.items() if value is None)
    comparable = len(merits) >= 2 and not missing and not uncontrolled \
        and len(set(contexts.values())) == 1
    reason = ("same controlled context" if comparable
              else "latency unknown for " + ", ".join(missing) if missing
              else "uncontrolled latency for " + ", ".join(uncontrolled) if uncontrolled
              else "different measurement contexts")
    return {"comparable": comparable, "reason": reason, "contexts": contexts}


def _tie_break_key(merit: Merit, policy: SelectionPolicy, ranks: Mapping[str, int],
                   latency_comparable: bool = True) -> tuple:
    # Un coût ou une latence inconnus passent après toute valeur connue, jamais à zéro.
    # Des latences non comparables ne départagent rien : neutres pour tous.
    return (_rate(merit.protocol, policy.quality_floor), ranks[merit.profile_id],
            _ascending(merit.cost),
            _ascending(merit.latency) if latency_comparable else (0, 0.0), merit.scarce,
            _least_measured(merit), _descending(merit.declared), merit.profile_id)


def _calibrated_tie_break(merits: Sequence[Merit], policy: SelectionPolicy) -> list[Merit]:
    """Ordre d'un groupe que la mesure ne sépare pas (lecture calibrée seulement)."""
    ranks = _reliability_ranks(merits, policy)
    comparable = latency_comparability(merits)["comparable"]
    return sorted(merits, key=lambda item: _tie_break_key(item, policy, ranks, comparable))


def _deciding_criterion(first: Merit, second: Merit, policy: SelectionPolicy,
                        group: Sequence[Merit]) -> str:
    """Premier critère de départage qui distingue réellement les deux premiers."""
    ranks = _reliability_ranks(group, policy)
    comparable = latency_comparability(group)["comparable"]
    for name, left, right in zip(CALIBRATED_TIE_BREAK,
                                 _tie_break_key(first, policy, ranks, comparable),
                                 _tie_break_key(second, policy, ranks, comparable)):
        if left != right:
            return name
    return "profile_id"


def _comparable(first: Merit, second: Merit) -> bool:
    """Deux qualités ne se comparent que si elles mesurent la même chose.

    Un taux de rédacteur (recettes, absolu) contre un taux de victoires Arena
    (relatif), ou une clé générale contre une clé par type de tâche, ne disent pas
    la même chose : leur écart ne sépare personne. Campagne 2, bug-fix : un profil
    sortait du palier de tête sur 1/5 victoires Arena comparé au 15/15 d'un autre
    comme rédacteur, alors que sur la même mesure (4/5 contre 1/5) rien ne sépare.
    """
    if first.evidence is None or second.evidence is None:
        return False
    return (first.evidence.dimension, first.evidence.key) == \
        (second.evidence.dimension, second.evidence.key)


def _tiers(merits: Sequence[Merit], policy: SelectionPolicy) -> list[list[Merit]]:
    """Regroupe les qualités que la statistique ne permet pas de séparer."""
    ordered = sorted(merits, key=lambda item: (-(item.quality or 0.0), item.profile_id))
    groups: list[list[Merit]] = []
    for merit in ordered:
        if groups:
            leader = groups[-1][0]
            separated = _comparable(leader, merit) and distinguishable(
                leader.trial, merit.trial, policy.confidence,
                exact_small_samples=policy.calibrated)
            close = abs((leader.quality or 0.0) - (merit.quality or 0.0)) \
                <= policy.indistinguishable_margin
            if not separated or close:
                groups[-1].append(merit)
                continue
        groups.append([merit])
    # Lecture calibrée : départage gouverné, notes en dernier ; l'opérationnel est inchangé.
    return [_calibrated_tie_break(group, policy) if policy.calibrated
            else _secondary_sorted(group, policy) for group in groups]


def _measured_signal(merit: Merit) -> bool:
    """Une mesure secondaire existe-t-elle, même sans qualité de rôle ?"""
    return any(
        value is not None
        for value in (merit.false_accept, merit.reliability, merit.protocol)
    )


def proven_below_floor(merit: Merit, policy: SelectionPolicy) -> bool:
    """Une incapacité n'est retenue que si la preuve ABSOLUE la démontre.

    Les comparaisons relatives (Arena) sont retirées : perdre face à un
    meilleur candidat n'est pas échouer la tâche. Sur les recettes
    officielles, il faut que la borne HAUTE de Wilson passe sous le plancher :
    0/3 laisse encore 56 % de réussite plausible, ce n'est pas une preuve.
    """
    if not merit.sufficient or merit.evidence is None:
        return False
    successes, attempts = merit.evidence.absolute_trial
    if attempts <= 0:
        return False
    return wilson_interval(successes, attempts, policy.confidence)[1] < policy.quality_floor


def _calibrated_order(
    merits: Sequence[Merit], policy: SelectionPolicy,
) -> tuple[list[Merit], bool, str]:
    """Classement shadow : une hiérarchie n'est affirmée que si elle est prouvée.

    * mesurés sans incapacité prouvée : paliers séparés seulement par un écart
      significatif (test exact sur petits effectifs) ; dans un palier, le
      départage habituel s'applique, la qualité observée n'ordonne pas ;
    * non mesurés : ensuite, ni champions ni condamnés ;
    * incapacité absolue prouvée : en dernier.
    """
    measured = [merit for merit in merits if merit.sufficient]
    if not measured:
        # Aucune qualité mesurée : même départage gouverné, notes déclarées en dernier.
        return _calibrated_tie_break(merits, policy), False, "tie_break"
    weak = [merit for merit in measured if proven_below_floor(merit, policy)]
    if policy.name in ("cost_first", "latency_first"):
        axis = (lambda item: _ascending(item.cost)) if policy.name == "cost_first" \
            else (lambda item: _ascending(item.latency))
        eligible = [merit for merit in merits if merit not in weak]
        ranked = sorted(eligible, key=lambda item: (axis(item), _descending(item.quality),
                                                    _secondary(item, policy)))
        return ranked + sorted(weak, key=lambda item: _secondary(item, policy)), True, "quality"
    ranked: list[Merit] = []
    for tier in _tiers([merit for merit in measured if merit not in weak], policy):
        ranked.extend(tier)
    ranked.extend(_calibrated_tie_break([merit for merit in merits if not merit.sufficient], policy))
    for tier in _tiers(weak, policy):
        ranked.extend(tier)
    return ranked, True, "quality"


def _order(
    merits: Sequence[Merit], policy: SelectionPolicy,
) -> tuple[list[Merit], bool, str]:
    """Classe les admissibles et dit sur quelle base la hiérarchie repose."""
    if policy.calibrated:
        return _calibrated_order(merits, policy)
    measured = [merit for merit in merits if merit.sufficient]
    unmeasured = [merit for merit in merits if not merit.sufficient]
    if not measured:
        if any(_measured_signal(merit) for merit in merits):
            # Pas de qualité mesurée pour ce rôle, mais une fiabilité observée :
            # elle classe, sans prétendre dire qui travaille le mieux.
            return _secondary_sorted(merits, policy), False, "reliability"
        # Aucune hiérarchie mesurée : on ne l'invente pas.
        return (
            sorted(merits, key=lambda item: (_descending(item.declared), item.profile_id)),
            False, "declared",
        )

    if policy.name in ("cost_first", "latency_first"):
        # Le coût ou la latence ne s'appliquent qu'au-dessus du plancher de qualité.
        axis = (lambda item: _ascending(item.cost)) if policy.name == "cost_first" \
            else (lambda item: _ascending(item.latency))
        eligible = [
            merit for merit in merits
            if merit.quality is None or merit.quality >= policy.quality_floor
        ]
        rejected = [merit for merit in merits if merit not in eligible]
        ranked = sorted(eligible, key=lambda item: (axis(item), _descending(item.quality),
                                                    _secondary(item, policy)))
        return ranked + sorted(rejected, key=lambda item: _secondary(item, policy)), True, "quality"

    strong = [merit for merit in measured if (merit.quality or 0.0) >= policy.quality_floor]
    weak = [merit for merit in measured if (merit.quality or 0.0) < policy.quality_floor]
    ranked: list[Merit] = []
    for tier in _tiers(strong, policy):
        ranked.extend(tier)
    # Sans données, un profil n'est ni champion ni condamné : il passe après les
    # qualités démontrées, mais devant une qualité mesurée sous le plancher.
    # `_secondary` termine déjà par la qualification déclarée puis l'identifiant :
    # la fiabilité mesurée passe donc avant le déclaratif, ici comme ailleurs.
    ranked.extend(_secondary_sorted(unmeasured, policy))
    for tier in _tiers(weak, policy):
        ranked.extend(tier)
    return ranked, True, "quality"


@dataclass(frozen=True)
class SelectionDecision:
    """Décision explicable : qui, parmi qui, contre qui, pourquoi, sur quelles données."""

    selected: str | None
    selected_profiles: tuple[str, ...]
    ranked: tuple[str, ...]
    excluded: tuple[tuple[str, str], ...]
    rationale: tuple[str, ...]
    snapshot_id: str
    policy: str
    confidence: str
    role: str
    merits: tuple[Merit, ...] = ()
    # Lecture calibrée seulement : le premier est-il statistiquement séparé du
    # second ? None hors lecture calibrée (sortie inchangée).
    leader_separated: bool | None = None
    # Lecture calibrée seulement : sur quoi repose l'ordre (séparation mesurée ou
    # départage), le classement observé et l'incertitude. None hors lecture calibrée.
    order_basis: Mapping[str, Any] | None = None
    # Admissibles sans mesure suffisante pour ce rôle quand un autre en a une : l'ordre
    # traduit alors une absence de preuve, pas une supériorité démontrée.
    unmeasured_competitors: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        extra = {} if self.leader_separated is None else \
            {"leader_separated": self.leader_separated}
        if self.unmeasured_competitors:
            extra["unmeasured_competitors"] = list(self.unmeasured_competitors)
        if self.order_basis is not None:
            extra["order_basis"] = dict(self.order_basis)
        return {
            **extra,
            "role": self.role, "selected": self.selected,
            "selected_profiles": list(self.selected_profiles),
            "ranked": list(self.ranked),
            "excluded": [
                {"profile_id": profile_id, "reason": reason}
                for profile_id, reason in self.excluded
            ],
            "rationale": list(self.rationale), "snapshot_id": self.snapshot_id,
            "policy": self.policy, "confidence": self.confidence,
            "merits": [merit.as_dict() for merit in self.merits],
        }


def _admissible(
    inventory: Mapping[str, Mapping[str, Any]], capabilities: frozenset[str],
    constraints: SelectionConstraints, registry: Any, data_policy: str | None,
    required_qualifications: tuple[str, ...], taken: frozenset[str],
    can_fund: Any,
) -> tuple[list[Mapping[str, Any]], list[tuple[str, str]]]:
    """ÉTAGE A. Chaque refus porte son motif ; aucune mesure n'intervient ici."""
    allowed_by_registry: set[str] | None = None
    if registry is not None:
        allowed_by_registry = {
            profile.id
            for profile in registry.eligible(capabilities, data_policy=data_policy)
        }
    admissible: list[Mapping[str, Any]] = []
    excluded: list[tuple[str, str]] = []
    for profile_id in sorted(inventory):
        profile = inventory[profile_id]
        reason = None
        if profile_id in constraints.excluded_profiles:
            reason = "operator_excluded"
        elif constraints.allowed_profiles is not None and profile_id not in constraints.allowed_profiles:
            reason = "not_in_allowlist"
        elif constraints.forced_profile is not None and profile_id != constraints.forced_profile:
            reason = "forced_profile_mismatch"
        elif any(
            profile.get("capabilities", {}).get(item) != "validated" for item in capabilities
        ):
            reason = "capability_not_validated"
        elif allowed_by_registry is not None and profile_id not in allowed_by_registry:
            binding = _binding(registry, profile_id)
            reason = (
                "data_policy_mismatch"
                if binding is not None and data_policy is not None
                and binding.data_policy != data_policy
                else "provider_unavailable"
            )
        elif any(
            key not in profile.get("options", {}).get("qualifications", {})
            for key in required_qualifications
        ):
            reason = "qualification_missing"
        elif not profile.get("options", {}).get("available", True):
            reason = "unavailable"
        elif constraints.health.get(profile_id, True) is False:
            reason = "provider_unhealthy"
        elif profile_id in taken:
            reason = "role_conflict"
        elif can_fund is not None and not can_fund(profile_id):
            reason = "budget_refused"
        if reason is None:
            admissible.append(profile)
        else:
            excluded.append((profile_id, reason))
    return admissible, excluded


def _binding(registry: Any, profile_id: str) -> Any:
    registered = getattr(registry, "profiles", {}).get(profile_id)
    if registered is None:
        return None
    return getattr(registry, "bindings", {}).get(registered.access_binding_id)


def select_profile_for_role(
    inventory: Mapping[str, Mapping[str, Any]],
    *,
    role: str,
    required_capabilities: Iterable[str] = (),
    evidence_keys: Sequence[tuple[str, str]] = (),
    required_qualifications: Iterable[str] = (),
    declared_key: str | None = None,
    snapshot: PerformanceSnapshot | None = None,
    policy: str | SelectionPolicy | None = None,
    constraints: SelectionConstraints | Mapping[str, Any] | None = None,
    registry: Any = None,
    data_policy: str | None = None,
    taken: Iterable[str] = (),
    count: int = 1,
    diversity: bool = False,
    can_fund: Any = None,
) -> SelectionDecision:
    """Primitive unique de sélection : autorité d'abord, mérite mesuré ensuite."""
    if not isinstance(role, str) or not role:
        raise SelectionError("role must be a non-empty name")
    if count < 1:
        raise SelectionError("count must be at least one")
    active = resolve_policy(policy)
    view = snapshot or PerformanceSnapshot.empty()
    limits = constraints if isinstance(constraints, SelectionConstraints) \
        else SelectionConstraints.build(constraints)
    capabilities = frozenset(required_capabilities)
    required = tuple(sorted(set(required_qualifications)))

    admissible, excluded = _admissible(
        inventory, capabilities, limits, registry, data_policy, required,
        frozenset(taken), can_fund,
    )
    rationale = [
        f"role={role} policy={active.name}"
        f"{f' reading=calibrated({active.scope})' if active.calibrated else ''} "
        f"capabilities={sorted(capabilities)}",
        f"admissible={len(admissible)} excluded={len(excluded)} "
        f"required_qualifications={list(required)}",
    ]
    if not admissible:
        rationale.append("no admissible profile: authority refused every candidate")
        return SelectionDecision(
            None, (), (), tuple(excluded), tuple(rationale), view.id, active.name,
            INSUFFICIENT, role,
        )

    keys = tuple(evidence_keys) or ((("role", role),) if declared_key is None else ())
    merits = [_merit(profile, view, keys, declared_key or role, active) for profile in admissible]
    ordered, measured, basis = _order(merits, active)
    unmeasured = tuple(item.profile_id for item in ordered if not item.sufficient) \
        if measured else ()
    if measured:
        leader = ordered[0]
        # `role/…` dit seulement qu'un lancement s'est terminé : l'ordre opérationnel
        # le garde, mais la trace ne le présente jamais comme une qualité ni un meneur
        # (H2, campagne 2 : « leader quality=1.0 » sur 5 investigations terminées).
        completion = (leader.evidence is not None
                      and leader.evidence.dimension not in VERIFIED_QUALITY_DIMENSIONS)
        rationale.append(
            # Lecture calibrée : l'ordre peut venir d'un départage (voir « order basis »).
            ("measured evidence read: first=" if active.calibrated
             else "ranked on measured task completion, NOT a verified quality "
                  "(no demonstrated best): first=" if completion
             else "merit ranked on measured evidence: leader=") + f"{leader.profile_id} "
            + f"quality={None if leader.quality is None else round(leader.quality, 4)} "
            f"interval={[round(value, 4) for value in leader.interval]} "
            f"evidence={None if leader.evidence is None else leader.evidence.key}"
        )
        if unmeasured:
            rationale.append(
                "comparison incomplete: no sufficient measurement for "
                f"{', '.join(unmeasured)}; their place reflects missing evidence, "
                "not a demonstrated inferiority")
    elif basis == "tie_break":
        rationale.append(
            "insufficient_data: no sufficient quality measurement for this role; "
            "calibrated tie-break (see order basis), declared qualifications last"
        )
    elif basis == "reliability":
        rationale.append(
            "insufficient_data: no sufficient quality measurement for this role; "
            "ranked on measured provider reliability, then declared qualifications"
        )
    else:
        # Repli déterministe et déclaré : l'existant décide, pas une invention.
        fallback = rank_profiles(admissible, declared_key or role)
        index = {str(profile["id"]): position for position, profile in enumerate(fallback)}
        # Des crédits plus limités passent avant toute note déclarée (qui n'est pas une
        # mesure) : sans preuve de qualité, on épargne la ressource rare.
        ordered = sorted(ordered, key=lambda item: (item.scarce,
                                                    index.get(item.profile_id, len(index))))
        rationale.append(
            "insufficient_data: no sufficient measurement for this role; "
            "deterministic fallback on declared qualifications"
            + (", scarce credits last" if any(item.scarce for item in ordered) else "")
        )

    separated: bool | None = None
    order_basis: dict[str, Any] | None = None
    if active.calibrated:
        separated = _leader_separated(ordered, active) if measured else False
        order_basis = _calibrated_basis(ordered, measured, separated, active)
        rationale.append(order_basis["explanation"])
        rationale.append(
            "calibrated reading: arena defeats are relative, never incapacity; "
            "inferiority needs the upper Wilson bound under the floor; "
            + ("single admissible candidate: nothing compared" if len(ordered) < 2 else
               "leader statistically separated from runner-up" if separated else
               "leader NOT statistically separated from runner-up: order is a "
               "tie-break, not a demonstrated superiority")
        )
    ranked_ids = [merit.profile_id for merit in ordered]
    chosen = ranked_ids[:count]
    if diversity and count > 1:
        # La diversité étale les familles à l'intérieur des seuls admissibles ;
        # elle ne rattrape jamais une inadmissibilité.
        by_id = {str(profile["id"]): profile for profile in admissible}
        spread = prefer_distinct_families([by_id[item] for item in ranked_ids], len(ranked_ids))
        ranked_ids = [str(profile["id"]) for profile in spread]
        chosen = ranked_ids[:count]
        rationale.append(
            "diversity preferred distinct model families among admissible candidates"
        )
    return SelectionDecision(
        chosen[0] if chosen else None, tuple(chosen), tuple(ranked_ids), tuple(excluded),
        tuple(rationale), view.id, active.name,
        MEASURED if measured else INSUFFICIENT, role,
        tuple(sorted(merits, key=lambda item: ranked_ids.index(item.profile_id))),
        separated, order_basis, unmeasured,
    )


def _calibrated_basis(ordered: Sequence[Merit], measured: bool, separated: bool,
                      policy: SelectionPolicy) -> dict[str, Any]:
    """Ce qui fixe réellement l'ordre calibré, sans le présenter comme une supériorité.

    ``rule`` : ``separated`` (le meneur bat le second sur un écart significatif),
    ``tie_break`` (palier non séparé), ``unmeasured`` (aucune qualité mesurée)
    ou ``single``. ``decided_by`` nomme le premier critère de départage
    (`CALIBRATED_TIE_BREAK`) qui distingue réellement les deux premiers.
    """
    observed = sorted(
        ({"profile_id": item.profile_id, "successes": item.trial[0], "attempts": item.trial[1],
          "interval": [round(value, 4) for value in item.interval]}
         for item in ordered if item.sufficient and item.trial),
        key=lambda entry: (-(entry["successes"] / entry["attempts"]) if entry["attempts"] else 0,
                           entry["profile_id"]))
    declared = {item.profile_id: item.declared for item in ordered}
    decided_by = None
    latency = None
    if len(ordered) < 2:
        rule, tier = "single", [item.profile_id for item in ordered]
    elif separated:
        rule, tier = "separated", [ordered[0].profile_id]
    else:
        rule = "tie_break" if measured else "unmeasured"
        if measured:
            leaders = _tiers([item for item in ordered if item.sufficient
                              and not proven_below_floor(item, policy)], policy)
            group = leaders[0] if leaders else list(ordered)
        else:
            group = list(ordered)
        tier = [item.profile_id for item in group]
        if len(group) >= 2:
            decided_by = _deciding_criterion(group[0], group[1], policy, group)
            latency = latency_comparability(group)
    seen = ", ".join(f"{entry['profile_id']} {entry['successes']}/{entry['attempts']}"
                     for entry in observed) or "none"
    order = " > ".join(CALIBRATED_TIE_BREAK[:-1])
    if latency is not None and not latency["comparable"]:
        order += f" (latency excluded: {latency['reason']})"
    explanation = {
        "single": "order basis: single admissible candidate",
        "separated": f"order basis: leader statistically separated on measured evidence; observed {seen}",
        "tie_break": (f"order basis: NO measured separation inside tier {tier}; tie-break "
                      f"({order}) decided by {decided_by}; observed (uncertain, not a "
                      f"ranking) {seen}"),
        "unmeasured": (f"order basis: no sufficient quality measurement; tie-break ({order}) "
                       f"decided by {decided_by}"),
    }[rule]
    return {"rule": rule, "tier": tier, "decided_by": decided_by,
            "tie_break": None if rule in {"separated", "single"} else list(CALIBRATED_TIE_BREAK),
            "declared": declared, "observed": observed, "latency": latency,
            "explanation": explanation}


def _leader_separated(ordered: Sequence[Merit], policy: SelectionPolicy) -> bool:
    """Le premier bat-il le second sur une preuve mesurée et significative ?"""
    if len(ordered) < 2:
        # Un seul admissible : aucune comparaison, donc aucune supériorité.
        return False
    leader, runner_up = ordered[0], ordered[1]
    if not leader.sufficient:
        return False
    # Seule une qualité VÉRIFIÉE fonde une supériorité : `role/…` dit qu'un
    # lancement s'est terminé, pas que le travail était bon.
    verified = VERIFIED_QUALITY_DIMENSIONS
    if any(item.sufficient and item.evidence.dimension not in verified
           for item in (leader, runner_up)):
        return False
    if not runner_up.sufficient:
        # Contre un profil sans mesure, seule une qualité ABSOLUE démontrée
        # (borne basse au plancher) vaut séparation : un taux de victoires
        # Arena n'a pas de sens face à un plancher absolu.
        successes, attempts = leader.evidence.absolute_trial if leader.evidence else (0, 0)
        return attempts > 0 and \
            wilson_interval(successes, attempts, policy.confidence)[0] >= policy.quality_floor
    return _comparable(leader, runner_up) and distinguishable(
        leader.trial, runner_up.trial, policy.confidence, exact_small_samples=True)
