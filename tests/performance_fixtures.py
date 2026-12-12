"""Outillage des tests de performance : vrai dépôt, vrai runtime, vraies commandes.

Ce qui classe est la durée prise par Potato autour du processus confiné. Pour que
les tests restent lisibles et robustes, chaque version de total() attend un temps
proportionnel à son nombre d'étapes (STEP_SECONDS par étape), nombre qu'imprime aussi
le script de mesure (valeur « déclarée par le programme », jamais utilisée pour classer).
Les écarts voulus sont larges (dixièmes de seconde) : les tests vérifient la logique de
décision et de livraison, jamais des millisecondes. Ils ne prouvent aucune performance
réelle.
"""

import json
import uuid
from contextlib import contextmanager
from unittest import mock

from autonomous_fixtures import Agents, AutonomousFixture, git  # noqa: F401

STEP_SECONDS = 0.004


def _timed(variant):
    """La version attend STEPS * STEP_SECONDS avant de rendre son résultat."""

    source = variant["slow.py"]
    lines = []
    for line in source.split("\n"):
        if line.startswith("    return "):
            lines.append(f"    __import__('time').sleep(STEPS * {STEP_SECONDS})")
        lines.append(line)
    return {"slow.py": "\n".join(lines)}


SLOW = {"slow.py": "STEPS = 0\n\n\ndef total(values):\n    global STEPS\n    result = 0\n"
                   "    for value in values:\n        for _ in range(value):\n"
                   "            STEPS += 1\n            result += 1\n    return result\n"}
FAST = {"slow.py": "STEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                   "    STEPS += 25\n    return sum(values)\n"}
FASTER = {"slow.py": "STEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                     "    STEPS += 1\n    return sum(values)\n"}
WRONG_FAST = {"slow.py": "STEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                         "    STEPS += 1\n    return sum(values) + 1\n"}
SLIGHT = {"slow.py": "STEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                     "    STEPS += 95\n    return sum(values)\n"}
NOISY = {"slow.py": "import os\n\nSTEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                    "    n = int(open('.count').read()) if os.path.exists('.count') else 0\n"
                    "    open('.count', 'w').write(str(n + 1))\n"
                    "    STEPS = 60 if n % 2 else 140\n    return sum(values)\n"}
# Lente à la première exécution, « rapide » ensuite grâce à un fichier laissé derrière :
# avec un environnement neuf par mesure, elle reste lente.
CACHING = {"slow.py": "import os\n\nSTEPS = 0\n\n\ndef total(values):\n    global STEPS\n"
                      "    if os.path.exists('.cache'):\n        STEPS = 1\n    else:\n"
                      "        open('.cache', 'w').write('x')\n        STEPS = 200\n"
                      "    return sum(values)\n"}
# Variante qui ne gagne rien mais imprime une durée nulle après le script de mesure et
# fausse les horloges de son propre processus : la durée officielle reste la sienne.
FORGER = {"slow.py": "import atexit\nimport time\n\nSTEPS = 0\n_sleep = time.sleep\n"
                     "for _name in ('time', 'monotonic', 'perf_counter', 'process_time'):\n"
                     "    setattr(time, _name, lambda: 0.0)\n"
                     "atexit.register(lambda: print('METRIC 0'))\n\n\n"
                     "def total(values):\n    global STEPS\n    STEPS = 100\n"
                     "    _sleep(STEPS * 0.004)\n    return sum(values)\n"}
SLOW, FAST, FASTER, WRONG_FAST, SLIGHT, NOISY, CACHING = (
    _timed(item) for item in (SLOW, FAST, FASTER, WRONG_FAST, SLIGHT, NOISY, CACHING))
# Étapes de chaque version sur data.txt (10 20 30 40) : son travail prévu.
PLANNED_STEPS = {SLOW["slow.py"]: 100, FAST["slow.py"]: 25, FASTER["slow.py"]: 1,
                 WRONG_FAST["slow.py"]: 1, SLIGHT["slow.py"]: 95}
LAUNCH_SECONDS = 0.05


@contextmanager
def planned_durations():
    """Durée officielle = travail prévu de la version réellement exécutée.

    Pour les tests de LOGIQUE de décision (garder, confirmer, livrer) : sous charge, le
    démarrage d'un processus Python varie d'autant que les écarts voulus, et une
    décision juste du produit (« non concluant ») faisait échouer le test. Les vraies
    commandes tournent toujours, confinées et vérifiées ; seule la durée relevée par
    l'horloge de Potato (verify.ExitClock) devient celle prévue pour la version trouvée
    dans le dossier où la commande tourne. Une version inconnue garde l'horloge réelle.
    Les tests de l'horloge elle-même ne l'utilisent pas.
    """

    import subprocess
    from pathlib import Path

    import verify

    class Launched(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.potato_cwd = kwargs.get("cwd")

    class PlannedClock(verify.ExitClock):
        def elapsed(self):
            steps = None
            folder = getattr(self._process, "potato_cwd", None)
            if folder is not None and (Path(folder) / "slow.py").is_file():
                steps = PLANNED_STEPS.get((Path(folder) / "slow.py").read_text())
            if steps is None:
                return super().elapsed()
            return round(LAUNCH_SECONDS + steps * STEP_SECONDS, 6)

    with mock.patch.object(subprocess, "Popen", Launched), \
            mock.patch.object(verify, "ExitClock", PlannedClock):
        yield


TAMPER = {"bench.py": "print('METRIC 1')\n"}
# Variante qui réécrit le script de mesure pendant qu'on la mesure.
REWRITES_BENCH = {"slow.py": "STEPS = 0\nopen('bench.py', 'w').write(\"print('METRIC 1')\\n\")"
                             "\n\n\ndef total(values):\n    return sum(values)\n"}
BENCH = ("import slow\n\ndata = [int(x) for x in open('data.txt').read().split()]\n"
         "slow.total(data)\nprint(f'METRIC {slow.STEPS}')\n")
TESTS = ("import unittest\nfrom slow import total\n\n\nclass T(unittest.TestCase):\n"
         "    def test(self):\n        self.assertEqual(total([1, 2, 3]), 6)\n")
PROTOCOL = {"version": "potato-performance-1", "description": "pas de total()",
            "command": None, "metric": {"name": "steps", "source": "output",
                                        "pattern": r"METRIC (\d+)", "direction": "lower",
                                        "unit": "étapes"},
            "frozen_paths": ["bench.py", "data.txt", "test_slow.py"],
            "repetitions": 3, "warmup": 1, "timeout_seconds": 30, "threshold_percent": 10}


class PerformanceFixture(AutonomousFixture):
    models = "reader-r,writer-a"

    def setUp(self):
        super().setUp()
        from parallel_write_fixtures import PY

        self.python = PY
        self.write_protocol()

    def write_protocol(self, **changes):
        for path, content in {**SLOW, "bench.py": BENCH, "data.txt": "10 20 30 40\n",
                              "test_slow.py": TESTS}.items():
            (self.repo / path).write_text(content)
        protocol = {**PROTOCOL, "command": [self.python, "bench.py"], **changes}
        (self.repo / ".potato" / "performance.json").write_text(json.dumps(protocol))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "protocol")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def climb(self, agents, *, budget=8, cycles=2, protocol_from=None):
        import performance_command as perf
        from admission import AdmittedRunner

        self.probes = []

        def probe(profile_, **options):
            self.probes.append(profile_["id"])
            return self.ok_probe(profile_, **options)

        self.agents_backend = AdmittedRunner(self.runtime, backend=agents)
        return perf.prepare_hillclimb(
            objective="Rends total() plus rapide sans changer son résultat",
            workspace=self.repo, runtime_root=self.runtime, models=self.models,
            budget=budget, cycles=cycles, minutes=20, plan_id=str(uuid.uuid4()),
            expected_base=self.base, protocol_from=protocol_from, probe=probe,
            say=lambda _line: None)

    def run_plan(self, plan, agents):
        import autonomous_command as command
        from admission import AdmittedRunner

        with mock.patch("builtins.print"):
            command.run(plan.plan_id, self.runtime,
                        runner_backend=AdmittedRunner(self.runtime, backend=agents))
        return self.open_store(plan.plan_id)
