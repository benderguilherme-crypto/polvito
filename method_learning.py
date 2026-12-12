"""Choix de méthode appuyé sur des résultats observés, jamais sur un mot-clé de plus.

Campagne 2, H2 : Potato a choisi Solo (`figure-it-out`) parce qu'aucun mot de la demande
ne déclenchait l'Arena ; aucune mesure n'était lue pour choisir la méthode, seulement
pour choisir les modèles. Ici, la décision lexicale reste la proposition par défaut ;
elle n'est remplacée que si l'instantané PROMU montre, pour le même type de tâche, une
autre topologie exécutable statistiquement meilleure (test exact sur petits effectifs).

- un échantillon = un run dont le livrable a été noté par une grille indépendante
  (déterministe ou humaine, jamais un modèle) : « juste », pas « approuvé » ni « livré » ;
- comparaison sur la même mesure (type de tâche × topologie exécutée) ;
- égalité, petits effectifs ou absence de mesure : la proposition lexicale est gardée et
  l'incertitude est dite ; Solo reste choisi quand rien ne montre qu'il ne suffit pas ;
- rien n'est lu en direct : seules les mesures promues (`qualification promote`) comptent ;
- couverture : les runs tentés sans note (refus de sécurité, échec technique, inconnu)
  ne sont jamais des échecs de justesse, mais une méthode ne gagne pas parce que ses
  runs non jugés disparaissent. Le changement exige que la séparation tienne encore si
  les runs non jugés de l'Arena en excès de la part non jugée du Solo avaient échoué
  (borne prudente, aucune note n'est changée) ; sinon la proposition est gardée.

Recevabilité (ce que la mesure compare réellement) :
- une tâche = un échantillon : les runs répétés sur une même tâche (même grille) sont
  dépendants ; ils comptent pour la proportion de cette tâche, jamais pour la confiance ;
- seuls les runs dont tous les auteurs sont des rédacteurs admissibles du pool concerné
  et dont les modèles servis sont connus comptent ; les autres restent dans l'instantané,
  écartés de la décision et comptés dans le motif ;
- une mesure compilée sans ce détail (historique) n'est pas effacée, mais ne justifie
  aucun changement ;
- les arrondis vont contre le changement (candidat arrondi vers le bas, référence vers
  le haut).

Politique qualité d'abord (décision produit A) : la justesse vérifiée décide, le coût
jamais à sa place. Preuves distinctes :
- Solo → Arena : SUPÉRIORITÉ de l'Arena (test exact, inchangé) ;
- Arena → Solo par SUPÉRIORITÉ du Solo (même test exact, runs Solo non jugés en excès
  comptés comme échoués) : un gain de justesse démontré, sans aucune marge ;
- Arena → Solo par NON-INFÉRIORITÉ du Solo — la borne basse de p(Solo) − p(Arena) doit
  dépasser −marge. L'absence de différence significative n'est jamais une preuve de
  qualité équivalente, et deux séries parfaites ne prouvent pas l'équivalence. La marge
  (perte de justesse acceptée contre l'économie d'appels) n'existe que si elle est
  déclarée : `selection.method_non_inferiority_margin`. La politique A n'en déclare
  aucune : l'Arena par défaut est gardée et le motif le dit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from performance import difference_lower_bound, distinguishable

FIELD = "method_choice"
CONFIDENCE = 0.95


def executed_topology(spec: Mapping[str, Any]) -> str:
    """Topologie réellement compilée d'un run (et non celle que la demande suggérait)."""

    topology = spec.get("multi_agent_topology")
    if not isinstance(topology, Mapping):
        return "solo"
    if topology.get("arena"):
        return "arena"
    return str(topology.get("kind") or "multi_agent")


@dataclass(frozen=True)
class MethodChoice:
    task_type: str | None
    lexical: str
    chosen: str
    methodology_override: str | None
    reason: str
    evidence: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    separated: bool = False
    coverage: Mapping[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        return self.chosen != self.lexical

    def as_dict(self) -> dict[str, Any]:
        found = {"task_type": self.task_type, "lexical": self.lexical, "chosen": self.chosen,
                 "changed": self.changed, "separated": self.separated, "reason": self.reason,
                 "evidence": {key: {"successes": value[0], "attempts": value[1]}
                              for key, value in sorted(self.evidence.items())}}
        if self.coverage:
            found["coverage"] = {key: {"judged": value[0], "attempted": value[1]}
                                 for key, value in sorted(self.coverage.items())}
        return found


def _keep(task_type: str | None, lexical: str, reason: str,
          evidence: Mapping[str, tuple[int, int]] | None = None,
          coverage: Mapping[str, tuple[int, int]] | None = None) -> MethodChoice:
    return MethodChoice(task_type, lexical, lexical, None, reason, dict(evidence or {}),
                        coverage=dict(coverage or {}))


def _coverage(snapshot: Any, task_type: str, topology: str) -> tuple[int, int]:
    reader = getattr(snapshot, "method_coverage", None)
    if reader is None:
        judged = snapshot.method_trial(task_type, topology)[1]
        return judged, judged
    return reader(task_type, topology)


def pessimistic_trial(trial: tuple[int, int], coverage: tuple[int, int],
                      reference: tuple[int, int]) -> tuple[int, int]:
    """Essai borné : les runs non jugés de ``trial`` en excès de la part non jugée de
    la référence comptés comme non réussis. Ce n'est pas une note : seulement le
    test qu'un avantage ne vient pas de runs disparus des statistiques."""
    judged, attempted = coverage
    reference_judged, reference_attempted = reference
    unjudged = max(0, attempted - judged)
    share = (reference_attempted - reference_judged) / reference_attempted \
        if reference_attempted else 0.0
    excess = max(0, unjudged - math.floor(share * attempted))
    return trial[0], trial[1] + excess


MARGIN_MISSING = "non_inferiority_margin_undefined"


@dataclass(frozen=True)
class Evidence:
    """Mesure recevable d'une topologie : une tâche = un échantillon."""
    receivable: bool
    cases: int = 0
    total: float = 0.0
    excluded: Mapping[str, int] = field(default_factory=dict)
    note: str = ""

    def trial(self, candidate: bool) -> tuple[int, int]:
        """Arrondi contre le changement : candidat vers le bas, référence vers le haut."""
        value = math.floor(self.total + 1e-9) if candidate else math.ceil(self.total - 1e-9)
        return value, self.cases

    def describe(self) -> str:
        found = f"{self.total:g}/{self.cases} tasks"
        if self.excluded:
            found += " (excluded runs: " + ", ".join(
                f"{key} {value}" for key, value in sorted(self.excluded.items())) + ")"
        return found


def evidence(snapshot: Any, task_type: str, topology: str,
             admissible: frozenset[str] | None) -> Evidence:
    """Runs notés recevables pour décider, regroupés par tâche."""
    reader = getattr(snapshot, "method_graded_runs", None)
    runs = reader(task_type, topology) if reader is not None else None
    if runs is None:
        judged = snapshot.method_trial(task_type, topology)[1]
        return Evidence(judged == 0, note="" if judged == 0 else
                        f"{topology}: {judged} graded runs compiled without task, author and "
                        "served-model detail; not receivable for a method change")
    if not runs:
        return Evidence(True)
    if admissible is None:
        return Evidence(False, note="admissible profiles of the pool unknown; measures "
                                    "cannot be matched to what would run")
    excluded: dict[str, int] = {}
    by_case: dict[str, list[int]] = {}
    for item in runs:
        count = int(item.get("success_count", 0)) + int(item.get("failure_count", 0))
        profiles = set(item.get("profiles") or ())
        reason = ("task_unknown" if not item.get("case") else
                  "served_model_unknown" if not item.get("served") else
                  "profile_not_admissible" if not profiles or not profiles <= admissible
                  else None)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + count
            continue
        found = by_case.setdefault(str(item["case"]), [0, 0])
        found[0] += int(item.get("success_count", 0))
        found[1] += count
    total = math.fsum(ok / count for ok, count in by_case.values() if count)
    return Evidence(True, len(by_case), total, excluded)


def choose(snapshot: Any, request: str, catalog: Any, *,
           confidence: float = CONFIDENCE,
           default_topology: str | None = None,
           admissible: frozenset[str] | set[str] | None = None,
           margin: float | None = None) -> MethodChoice:
    """Méthode d'une demande naturelle, dans les deux sens.

    ``default_topology`` : ce qui s'exécuterait sans mesure (un pool fait d'une écriture
    une Arena de rédacteurs), sinon la proposition lexicale. ``admissible`` : rédacteurs
    admissibles du pool concerné (seuls leurs runs comptent). ``margin`` : marge de
    non-infériorité métier ; sans elle, aucune rétrogradation Arena → Solo.
    Solo → Arena si l'Arena est séparée meilleure ; Arena → Solo si le Solo est prouvé
    non inférieur. Une comparaison demandée par la formulation n'est jamais rétrogradée ;
    sans données recevables suffisantes, rien ne change.
    """

    from supermode import DecisionPlanError, SuperMode

    admissible = frozenset(admissible) if admissible is not None else None
    try:
        natural = SuperMode(catalog).plan(request)
    except DecisionPlanError as error:
        return _keep(None, "unknown", f"no natural plan: {error}")
    lexical = natural.topology_proposed
    if natural.state != "ready" or not natural.selected_methodology:
        return _keep(natural.task_type, lexical or "unknown", "natural plan not ready")
    task_type = natural.task_type
    if lexical not in {"solo", "arena"}:
        return _keep(task_type, lexical, f"topology {lexical} is not compared by measurement")
    if default_topology == "arena" and lexical == "solo":
        return _downgrade(snapshot, natural, confidence, admissible, margin)
    trials = {topology: snapshot.method_trial(task_type, topology)
              for topology in ("solo", "arena")}
    shown = {topology: trial for topology, trial in trials.items() if trial[1]}
    covered = {topology: _coverage(snapshot, task_type, topology)
               for topology in ("solo", "arena")}
    attempted = {topology: value for topology, value in covered.items() if value[1]}
    # Couverture affichée dès qu'un run tenté n'a pas été jugé.
    coverage = attempted if any(value[1] > value[0] for value in attempted.values()) else {}
    if lexical == "arena":
        # Le routeur garde l'Arena demandée par la formulation : rien n'est retiré ici.
        return _keep(task_type, lexical, "lexical arena kept (no measured downgrade path)",
                     shown, coverage)
    try:
        arena = SuperMode(catalog).plan(request, explicit_methodology="arena")
    except DecisionPlanError:
        arena = None
    if arena is None or arena.state != "ready" or arena.task_type != task_type:
        return _keep(task_type, lexical, "no executable arena for this task type", shown,
                     coverage)
    found = {topology: evidence(snapshot, task_type, topology, admissible)
             for topology in ("solo", "arena")}
    refused = list(dict.fromkeys(item.note for item in found.values() if not item.receivable))
    if refused:
        return _keep(task_type, lexical, "not_receivable: " + "; ".join(refused)
                     + "; lexical proposal kept", shown, coverage)
    minimum = int(getattr(snapshot, "min_samples", 1) or 1)
    attempts = (f" (attempted: solo {covered['solo'][1]}, arena {covered['arena'][1]})"
                if coverage else "")
    observed = (f"{task_type}: arena {found['arena'].describe()}, "
                f"solo {found['solo'].describe()}")
    if found["solo"].cases < minimum or found["arena"].cases < minimum:
        return _keep(task_type, lexical,
                     f"insufficient_data: independent graded tasks for {observed} "
                     f"(at least {minimum} each){attempts}; lexical proposal kept",
                     shown, coverage)
    arena_trial, solo_trial = found["arena"].trial(True), found["solo"].trial(False)
    better = arena_trial[0] / arena_trial[1] > solo_trial[0] / solo_trial[1]
    separated = distinguishable(arena_trial, solo_trial, confidence, exact_small_samples=True)
    if not (better and separated):
        return _keep(task_type, lexical,
                     f"no measured separation ({observed}){attempts}; lexical proposal kept, "
                     "the order is not a demonstrated superiority", shown, coverage)
    bounded = pessimistic_trial(arena_trial, covered["arena"], covered["solo"])
    if bounded != arena_trial and not (
            bounded[0] / bounded[1] > solo_trial[0] / solo_trial[1]
            and distinguishable(bounded, solo_trial, confidence, exact_small_samples=True)):
        unjudged = covered["arena"][1] - covered["arena"][0]
        return _keep(task_type, lexical,
                     f"coverage: graded tasks separate ({observed}) but arena has {unjudged} "
                     f"of {covered['arena'][1]} attempted runs without a grade against solo "
                     f"{covered['solo'][1] - covered['solo'][0]} of {covered['solo'][1]}; the "
                     f"separation does not survive them (bounded arena {bounded[0]}/{bounded[1]}"
                     "); lexical proposal kept", shown, coverage)
    return MethodChoice(task_type, lexical, "arena", "arena",
                        f"graded tasks separate in favour of arena ({observed}){attempts}",
                        shown, True, coverage)


def _downgrade(snapshot: Any, natural: Any, confidence: float,
               admissible: frozenset[str] | None, margin: float | None) -> MethodChoice:
    """Arena par défaut (pool) : Solo seulement sur preuve de non-infériorité."""
    task_type, default = natural.task_type, "arena"
    trials = {topology: snapshot.method_trial(task_type, topology)
              for topology in ("solo", "arena")}
    shown = {topology: trial for topology, trial in trials.items() if trial[1]}
    covered = {topology: _coverage(snapshot, task_type, topology)
               for topology in ("solo", "arena")}
    attempted = {topology: value for topology, value in covered.items() if value[1]}
    coverage = attempted if any(value[1] > value[0] for value in attempted.values()) else {}
    attempts = (f" (attempted: solo {covered['solo'][1]}, arena {covered['arena'][1]})"
                if coverage else "")
    found = {topology: evidence(snapshot, task_type, topology, admissible)
             for topology in ("solo", "arena")}
    refused = list(dict.fromkeys(item.note for item in found.values() if not item.receivable))
    if refused:
        return _keep(task_type, default, "not_receivable: " + "; ".join(refused)
                     + "; default arena kept", shown, coverage)
    minimum = int(getattr(snapshot, "min_samples", 1) or 1)
    observed = (f"{task_type}: arena {found['arena'].describe()}, "
                f"solo {found['solo'].describe()}")
    if found["solo"].cases < minimum or found["arena"].cases < minimum:
        return _keep(task_type, default,
                     f"insufficient_data: independent graded tasks for {observed} "
                     f"(at least {minimum} each){attempts}; default arena kept",
                     shown, coverage)
    solo_trial, arena_trial = found["solo"].trial(True), found["arena"].trial(False)
    if arena_trial[0] / arena_trial[1] > solo_trial[0] / solo_trial[1] and distinguishable(
            arena_trial, solo_trial, confidence, exact_small_samples=True):
        return MethodChoice(task_type, default, "arena", None,
                            f"graded tasks separate in favour of arena ({observed}){attempts}; "
                            "arena kept", shown, True, coverage)
    # Runs Solo non jugés en excès de la part de l'Arena : comptés comme tâches
    # échouées (borne prudente, aucune note changée).
    bounded = pessimistic_trial(solo_trial, covered["solo"], covered["arena"])
    if bounded[0] / bounded[1] > arena_trial[0] / arena_trial[1] and distinguishable(
            bounded, arena_trial, confidence, exact_small_samples=True):
        # Qualité d'abord : un Solo démontré plus juste est choisi, sans marge.
        return MethodChoice(task_type, default, "solo", None,
                            f"graded tasks separate in favour of solo ({observed}){attempts}; "
                            "solo is more correct", shown, True, coverage)
    if margin is None:
        return _keep(task_type, default,
                     f"{MARGIN_MISSING}: no separation in favour of arena ({observed}) is not "
                     "evidence that solo is as good; quality first: no accepted loss of "
                     "correctness is declared (selection.method_non_inferiority_margin), so "
                     "only a demonstrated superiority of solo would change it; default arena "
                     "kept", shown, coverage)
    lower = difference_lower_bound(bounded, arena_trial, confidence)
    if lower <= -margin:
        return _keep(task_type, default,
                     f"non-inferiority not shown ({observed}){attempts}: lower bound of "
                     f"solo - arena is {lower:.3f}, margin -{margin:g}; default arena kept",
                     shown, coverage)
    return MethodChoice(task_type, default, "solo", None,
                        f"solo non-inferior ({observed}){attempts}: lower bound of solo - "
                        f"arena {lower:.3f} > -{margin:g}; solo is cheaper (one producer, "
                        "no judge)", shown, False, coverage)


def margin_setting(selection: Mapping[str, Any] | None) -> float | None:
    """Marge métier déclarée hors du code ; absente : None (aucune n'est inventée)."""
    value = (selection or {}).get("method_non_inferiority_margin")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1:
        raise ValueError("selection.method_non_inferiority_margin must be a number in ]0, 1[")
    return float(value)
