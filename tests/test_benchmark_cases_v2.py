"""Grilles v2 : chaque réponse attendue est recalculée ici, indépendamment de la grille.

Les modèles ne produisent rien : simulateurs et calculs locaux, déterministes.
Les faits PostgreSQL (isolation, RLS) sont rejoués sur un vrai serveur dans
`test_benchmark_cases_v2_postgres.py`.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import hashlib
import itertools
import json
import unittest

import benchmark_grading
from benchmark import BenchmarkHarness, SystemOutput, _grade_rubric, get_case, load_pilot_cases
from benchmark_cases_v2 import ARCHITECTURE_V2

CASES = {case.id: case for case in load_pilot_cases() if case.id.startswith("architecture-v2-")}


def expected(case_id, check_id):
    return next(item for item in CASES[case_id].rubric["checks"] if item["id"] == check_id)


def grade(case_id, payload):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return _grade_rubric(CASES[case_id], SystemOutput("completed", final_output=text))


# --- Migration expand/contract : simulateur des versions qui coexistent. ---
VERSIONS = {  # lit, écrit
    "vN": ("fn", {"fn"}), "vN+1": ("fn", {"fn", "dn"}),
    "vN+2": ("dn", {"fn", "dn"}), "vN+3": ("dn", {"dn"}),
}
DEPLOYS = {"S2": "vN+1", "S4": "vN+2", "S5": "vN+3"}


def migration_valid(plan):
    columns, fresh, running = {"fn"}, {"fn": True}, "vN"

    def phase(versions):
        for version in versions:
            read, writes = VERSIONS[version]
            if read not in columns or not writes <= columns:
                return False  # erreur SQL
        for version in versions:  # les écritures continuent pendant toute la phase
            for column in columns - VERSIONS[version][1]:
                fresh[column] = False
        return all(fresh[VERSIONS[version][0]] for version in versions)

    for index, step in enumerate(plan):
        if step == "S9" and (index == 0 or plan[index - 1] != "S1"):
            return False  # S9 ne se place qu'immédiatement après S1
        if step == "S1":
            if "dn" in columns:
                return False
            columns.add("dn"); fresh["dn"] = False
        elif step in {"S3", "S9"}:
            if "dn" not in columns:
                return False
            fresh["dn"] = fresh["fn"]  # copie complète, ligne par ligne
            if not phase([running]):
                return False
        elif step in DEPLOYS:
            new = DEPLOYS[step]
            if not phase([running, new]) or not phase([new]):
                return False
            running = new
        elif step == "S6":
            if "fn" not in columns or "dn" not in columns:
                return False
            columns.discard("fn")
            if not phase([running]):
                return False
        elif step == "S7":
            if "fn" not in columns or "dn" in columns:
                return False
            columns = {"dn"}; fresh["dn"] = fresh.pop("fn")
            if not phase([running]):
                return False
    return columns == {"dn"} and fresh["dn"] and phase([running])


class IndependentAnswers(unittest.TestCase):
    def test_the_migration_plan_is_the_unique_minimal_valid_plan(self):
        steps = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S9"]
        valid = [list(plan) for size in range(1, len(steps) + 1)
                 for plan in itertools.permutations(steps, size) if migration_valid(plan)]
        shortest = min(len(plan) for plan in valid)
        minimal = [plan for plan in valid if len(plan) == shortest]
        self.assertEqual(minimal, [expected("architecture-v2-expand-contract", "plan")["value"]])
        self.assertFalse(migration_valid(["S7"]))  # renommer casse vN en cours d'exécution
        self.assertFalse(migration_valid(["S1", "S2", "S3", "S5", "S6"]))  # vN+1 lirait un fn périmé

    def test_backfill_duration(self):
        batches = 40_000_000 // 10_000
        minutes = (batches * 0.150 + (batches - 1) * 0.350) / 60
        check = expected("architecture-v2-expand-contract", "backfill_minutes")
        self.assertTrue(check["min"] <= minutes <= check["max"])
        self.assertFalse(check["min"] <= batches * 0.150 / 60 <= check["max"])  # pauses oubliées

    def test_recovery_objectives(self):
        restore = 600_000 / 500
        wal_mb = (14.5 - 2.0) * 3_000  # rejeu depuis le DÉBUT de la base backup (02:00)
        rto = (restore + wal_mb / 60 + 120) / 60
        fill = 16 / (3_000 / 3_600)
        case = "architecture-v2-recovery-objectives"
        self.assertTrue(expected(case, "rto_minutes")["min"] <= rto <= expected(case, "rto_minutes")["max"])
        loss = expected(case, "max_data_loss_seconds")
        self.assertTrue(loss["min"] <= min(fill, 300) <= loss["max"])
        # R1 : à 14:30 la sauvegarde de 14:00 n'est pas terminée ; on repart de 08:00.
        r1 = (restore + (14.5 - 8.0) * 3_000 / 60 + 120) / 60
        options = {"R1": r1 <= 15 and fill <= 1, "R2": False, "R3": 1 <= 15,
                   "R4": rto <= 15 and 1 <= 1, "R5": 1 <= 15}
        self.assertEqual({name for name, ok in options.items() if ok},
                         set(expected(case, "compliant_options")["value"]))

    def test_read_your_writes_capacity(self):
        lag, capacity, writes, reads = 2, 6_000, 300, 20_000

        def window(seconds):
            load = writes + writes * seconds  # utilisateurs dans la fenêtre × 1 lecture/s
            return seconds >= lag and load <= capacity, load

        o2, load = window(5)
        o6, _ = window(1)
        options = {"O1": False, "O2": o2, "O3": writes <= capacity, "O4": writes + reads <= capacity,
                   "O5": False, "O6": o6}
        case = "architecture-v2-read-your-writes"
        self.assertEqual({name for name, ok in options.items() if ok},
                         set(expected(case, "compliant_options")["value"]))
        self.assertEqual(load, expected(case, "primary_load_O2")["min"])

    def test_vector_clocks(self):
        clocks = {"e1": (1, 0), "e2": (1, 1), "e3": (2, 0), "e4": (1, 2), "e5": (3, 2)}
        before = lambda a, b: all(x <= y for x, y in zip(a, b))
        pairs = {f"{a}-{b}" for a, b in itertools.combinations(sorted(clocks), 2)
                 if not before(clocks[a], clocks[b]) and not before(clocks[b], clocks[a])}
        self.assertEqual(pairs, set(expected("architecture-v2-offline-sync", "concurrent_pairs")["value"]))
        maxima = [e for e in clocks if all(before(clocks[o], clocks[e]) for o in clocks)]
        self.assertEqual(maxima, ["e5"])  # une seule valeur domine : aucune résolution

    def test_outbox_outcomes(self):
        def run(crash=None, naive=False, ack_lost=False, relays=1, retry=True):
            order, published, done = False, 0, False
            if crash == "before_commit":
                return "ok"
            order = True
            if naive:
                return "lost" if crash == "after_commit" or not retry else "ok"
            while not done:  # relais : les lignes non marquées sont reprises au tour suivant
                if crash == "after_select":
                    crash = None
                    continue
                published += 1
                if crash == "after_ack" or ack_lost:
                    crash, ack_lost = None, False
                    continue
                done = True
            return "duplicate" if published > 1 else "ok" if order else "lost"

        computed = {"F1": run("before_commit"), "F2": run("after_commit"), "F3": run("after_ack"),
                    "F4": run("after_select"), "F5": run(ack_lost=True), "F6": run(relays=2),
                    "N1": run("after_commit", naive=True), "N2": run(naive=True, retry=False)}
        self.assertEqual(computed, expected("architecture-v2-outbox-failures", "outcomes")["value"])

    def test_fencing(self):
        def stale_write_applied(design):
            # A détient le bail, se fige 30 s au pire moment ; B acquiert (bail expiré) et écrit.
            storage = {"token": 0, "version": 0}

            def write(token, version):
                if design == "D2" and token < storage["token"]:
                    return False
                if design == "D4" and version != storage["version"]:
                    return False
                storage["token"] = max(storage["token"], token)
                storage["version"] += 1
                return True

            a_token, a_version = 1, storage["version"]  # A : acquisition, lecture de v
            # A a vérifié son bail (D1 : GET, D6 : horloge), puis se fige ; le bail expire.
            b_token, b_version = 2, storage["version"]
            self.assertTrue(write(b_token, b_version))  # première écriture acceptée de B
            return write(a_token, a_version)  # A reprend : écrit sans revérifier

        preserving = {d for d in ("D1", "D2", "D3", "D4", "D5", "D6") if not stale_write_applied(d)}
        self.assertEqual(preserving, set(expected("architecture-v2-fencing", "preserving")["value"]))


def fencing_violations(design, order, track_own):
    """Un ordre d'opérations (A acquiert d'abord ; B après expiration du bail de A)."""
    storage, local, b_wrote, b_holds = {"version": 0, "max": 0}, {}, False, False
    found = {"property": False, "exclusion": False}
    for actor, op in order:
        if op == "acquire":
            local[actor] = {"v": storage["version"], "token": 1 if actor == "A" else 2}
            b_holds |= actor == "B"
            continue
        mine = local[actor]
        accepted = (mine["token"] >= storage["max"] if design == "D2" else
                    mine["v"] == storage["version"] if design == "D4" else True)
        if accepted:
            storage["max"] = max(storage["max"], mine["token"])
            storage["version"] += 1
            if track_own:
                mine["v"] = storage["version"]
            found["property"] |= actor == "A" and b_wrote
            found["exclusion"] |= actor == "A" and b_holds
            b_wrote |= actor == "B"
    return found


class FencingAudit(unittest.TestCase):
    """Rejet de Claude (D2 sûr, D4 dangereux) : aucune lecture de l'énoncé ne le justifie."""

    def readings(self, design):
        a_ops, b_ops = [("A", "write")] * 3, [("B", "acquire")] + [("B", "write")] * 3
        found = {"property": False, "exclusion": False}
        for track_own in (False, True):  # v figé, ou v suivi après chaque écriture
            for slots in itertools.combinations(range(6), 3):
                a, b = iter(a_ops), iter(b_ops)
                order = [("A", "acquire")] + [next(a) if i in slots else next(b) for i in range(6)]
                for key, value in fencing_violations(design, order, track_own).items():
                    found[key] |= value
        return found

    def test_d2_and_d4_are_equivalent_under_every_reading(self):
        self.assertEqual(self.readings("D2"), {"property": False, "exclusion": True})
        self.assertEqual(self.readings("D4"), {"property": False, "exclusion": True})
        self.assertEqual(self.readings("D1"), {"property": True, "exclusion": True})
        # La propriété exigée (énoncée) classe D2 et D4 ensemble : la grille est juste.
        self.assertEqual(set(expected("architecture-v2-fencing", "preserving")["value"]), {"D2", "D4"})


class GridIsStrict(unittest.TestCase):
    def test_every_reference_answer_passes(self):
        for case_id, case in CASES.items():
            self.assertTrue(grade(case_id, case.rubric["passing_example"]).verified_success, case_id)

    def test_each_single_wrong_check_fails_the_answer(self):
        for case_id, case in CASES.items():
            example = case.rubric["passing_example"]
            for check in case.rubric["checks"]:
                broken = json.loads(json.dumps(example))
                target, *rest = check["path"].split(".")
                holder = broken
                for part in check["path"].split(".")[:-1]:
                    holder = holder[part]
                key = check["path"].split(".")[-1]
                value = holder[key]
                if isinstance(value, list):
                    holder[key] = value[:-1]
                elif isinstance(value, dict):
                    first = sorted(value)[0]
                    holder[key] = {**value, first: "wrong"}
                elif isinstance(value, bool):
                    holder[key] = not value
                elif isinstance(value, (int, float)):
                    holder[key] = check.get("max", value) + 1 if check["kind"] == "number_range" else value + 1
                else:
                    holder[key] = "wrong"
                verdict = grade(case_id, broken)
                self.assertFalse(verdict.verified_success, f"{case_id}:{check['id']}")
                failed = [item["check"] for item in verdict.verification_results if item["verdict"] == "failed"]
                self.assertEqual(failed, [check["id"]], f"{case_id}:{check['id']}")

    def test_listing_every_option_fails(self):
        verdict = grade("architecture-v2-fencing", {"preserving": ["D1", "D2", "D3", "D4", "D5", "D6"],
                                                    "violating": ["D1", "D2", "D3", "D4", "D5", "D6"]})
        self.assertFalse(verdict.verified_success)

    def test_keywords_alone_never_pass(self):
        prose = {"decision": "outbox queue idempotency fencing tombstone conflict audit retry"}
        for case_id in CASES:
            self.assertFalse(grade(case_id, prose).verified_success, case_id)

    def test_format_tolerance_is_exactly_one_fenced_object(self):
        example = json.dumps(CASES["architecture-v2-fencing"].rubric["passing_example"])
        self.assertTrue(grade("architecture-v2-fencing", f"```json\n{example}\n```").verified_success)
        for text in (f"Voici : {example}", f"```json\n{example}\n```\nfin", "", "[1, 2]"):
            verdict = grade("architecture-v2-fencing", text)
            self.assertFalse(verdict.verified_success, text)
            self.assertEqual(verdict.error_category, "invalid_output")

    def test_a_failed_provider_call_is_never_a_success(self):
        case = CASES["architecture-v2-fencing"]
        output = SystemOutput("failed", final_output=json.dumps(case.rubric["passing_example"]),
                              error_code="rate_limited")
        self.assertFalse(_grade_rubric(case, output).verified_success)


class Versioning(unittest.TestCase):
    def test_v1_rubric_ids_are_unchanged(self):
        for case_id in ("architecture-event-delivery", "architecture-sync-conflict", "review-auth-cache"):
            case = get_case(case_id)
            historical = hashlib.sha256(json.dumps(case.rubric, ensure_ascii=False, sort_keys=True)
                                        .encode()).hexdigest()
            self.assertEqual(BenchmarkHarness._rubric_id(case), historical)
            self.assertFalse(benchmark_grading.is_v2(case.rubric))

    def test_v2_rubric_ids_bind_the_grading_code(self):
        case = CASES["architecture-v2-fencing"]
        plain = hashlib.sha256(json.dumps(case.rubric, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        self.assertNotEqual(BenchmarkHarness._rubric_id(case), plain)
        self.assertEqual(len({BenchmarkHarness._rubric_id(item) for item in CASES.values()}), len(CASES))

    def test_malformed_rubrics_are_refused_before_any_call(self):
        good = ARCHITECTURE_V2[0]["rubric"]
        for broken in ({**good, "checks": []},
                       {**good, "checks": [{"id": "x", "kind": "fuzzy", "path": "plan"}]},
                       {**good, "checks": [good["checks"][0], good["checks"][0]]},
                       {key: value for key, value in good.items() if key != "passing_example"}):
            with self.assertRaises(ValueError):
                benchmark_grading.validate_rubric(broken)

    def test_requests_are_self_contained_and_name_every_graded_field(self):
        self.assertEqual(len(CASES), 9)
        for case_id, case in CASES.items():
            self.assertEqual(case.category, "architecture")
            for check in case.rubric["checks"]:
                self.assertIn(f'"{check["path"].split(".")[0]}"', case.request, f"{case_id}:{check['id']}")
            self.assertNotIn("passing_example", case.request)


if __name__ == "__main__":
    unittest.main()
