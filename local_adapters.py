"""Adaptateurs locaux réels des parcours runtime-forensics et visual-parity.

Aucun des deux n'appelle un modèle et aucun ne lit le checkout vivant : chacun
exporte le dépôt au commit de base du run (`git archive`) dans un dossier
temporaire, agit sur cette copie, puis la détruit. Chaque effet est autorisé
(local_authority), admis par le Governor et exécuté confiné (phase4.py).

- LocalProcessInstrumentation : lance un script Python autorisé sous le
  confinement des commandes de vérification (aucune lecture de /Users hors
  copie, écriture dans la copie et un dossier temporaire seulement, aucun
  réseau), instrumenté par cProfile et faulthandler ; rend une capture réduite
  (sortie, exception, profil, piles d'un processus bloqué) avec son empreinte.
- HeadlessChromeDriver : rend chaque état HTML autorisé dans Chrome headless
  (profil jetable, aucune extension), confiné par Seatbelt : écriture limitée
  aux dossiers du rendu, réseau distant refusé, /Users illisible ; puis compare
  chaque PNG à la référence figée du dépôt (visual_parity), sans jamais la
  modifier. Le verdict vient de la différence de pixels, pas d'un modèle.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Mapping

import visual_parity
from verify import SANDBOX_EXEC, _seatbelt_string, confined_command

CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
CAPTURE_LIMIT = 16_384  # caractères gardés de stdout, stderr et des piles
PROFILE_ROWS = 25


class LocalAdapterError(RuntimeError):
    """Effet local impossible ou refusé : aucun résultat positif n'en sort."""


def export_revision(repository: str | Path, commit: str, destination: Path) -> Path:
    """Copie figée du dépôt au commit donné ; jamais le checkout vivant."""

    archive = subprocess.run(
        ["git", "-C", str(repository), "archive", "--format=tar", commit],
        capture_output=True, check=False, timeout=60,
    )
    if archive.returncode != 0:
        raise LocalAdapterError("export du dépôt impossible : "
                                + archive.stderr.decode(errors="replace")[-300:])
    destination.mkdir(parents=True, exist_ok=False)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(destination, filter="data")
    return destination.resolve()


def _inside(root: Path, relative: str) -> Path:
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise LocalAdapterError(f"chemin hors de la copie : {relative}")
    return target


def _environment(temporary: Path) -> dict[str, str]:
    return {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": str(temporary),
            "TMPDIR": str(temporary) + "/", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1"}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hostile_file(path: Path, folder: Path, limit: int) -> bytes | None:
    """Lit un fichier écrit par du code confiné : il est hostile. Ouvert relativement
    au dossier de confiance, sans suivre de lien et sans bloquer (un tube nommé ne
    fige pas Potato) ; seul un fichier régulier à un seul lien physique, borné, est
    lu (un lien dur vers un fichier privé est refusé). Sinon rien."""

    import os
    import stat

    if path.parent.resolve() != folder.resolve() or path.name in {"", ".", ".."}:
        return None
    try:
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
    except OSError:
        return None
    finally:
        os.close(directory)
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1 \
                or status.st_size > limit:
            return None
        return stream.read(limit + 1)[:limit]


# --------------------------------------------------------------- runtime-forensics

_HARNESS = r'''
import cProfile, faulthandler, io, json, pstats, runpy, sys, traceback
from pathlib import Path
script, timeout, out, args = sys.argv[1], float(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:]
stacks = open(out / "stacks.txt", "w")
faulthandler.dump_traceback_later(timeout, exit=True, file=stacks)
sys.argv = [script, *args]
sys.path.insert(0, str(Path(script).resolve().parent))
profiler, error, code = cProfile.Profile(), None, 0
try:
    profiler.runcall(runpy.run_path, script, run_name="__main__")
except SystemExit as stop:
    code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
except BaseException:
    error, code = traceback.format_exc(), 1
faulthandler.cancel_dump_traceback_later()
profiler.dump_stats(str(out / "profile.pstats"))
stats = pstats.Stats(str(out / "profile.pstats"))
rows = []
for (filename, line, function), (calls, primitive, own, cumulative, _) in stats.stats.items():
    rows.append({"file": filename, "line": line, "function": function, "calls": calls,
                 "own_seconds": round(own, 6), "cumulative_seconds": round(cumulative, 6)})
(out / "result.json").write_text(json.dumps({"exit_code": code, "exception": error,
                                             "profile": rows}))
'''


class LocalProcessInstrumentation:
    """Instrumente un script Python autorisé, sur la copie figée du dépôt."""

    def __init__(self, python: str | None = None):
        self.python = python or shutil.which("python3", path="/opt/homebrew/bin:/usr/bin") \
            or sys.executable
        self.root: Path | None = None
        self.copy: Path | None = None

    def _target(self, context: Mapping[str, Any]) -> Path:
        if self.copy is None:
            self.root = Path(tempfile.mkdtemp(prefix="potato-forensics-")).resolve()
            self.copy = export_revision(context["repository_path"], context["base_commit"],
                                        self.root / "copy")
        return _inside(self.copy, str(context["authorized_instance"]))

    def identity(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        target = self._target(context)
        if not target.is_file() or target.suffix != ".py":
            raise LocalAdapterError(f"instance autorisée introuvable : {context['authorized_instance']}")
        return {"identity": context["authorized_instance"], "kind": "python_script",
                "sha256": _digest(target), "base_commit": context["base_commit"]}

    def health(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        probe = subprocess.run([self.python, "-I", "-c", "import cProfile, faulthandler"],
                               capture_output=True, timeout=30, check=False)
        return {"healthy": probe.returncode == 0 and SANDBOX_EXEC.is_file(),
                "python": self.python, "confinement": str(SANDBOX_EXEC)}

    def capture(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        target = self._target(context)
        assert self.root is not None and self.copy is not None
        contract = context["contract"]
        timeout = float(contract.get("timeout_seconds", 20))
        arguments = [str(item) for item in contract.get("arguments", ())]
        output = self.root / "capture"
        temporary = self.root / "tmp"
        output.mkdir()
        temporary.mkdir()
        harness = temporary / "harness.py"
        harness.write_text(_HARNESS, encoding="utf-8")
        command = [self.python, "-I", "-B", str(harness), str(target), str(timeout), str(output),
                   *arguments]
        launched = confined_command(command, self.copy, (temporary, output),
                                    self.root / "forensics.sb")
        try:
            process = subprocess.run(launched, cwd=target.parent, env=_environment(temporary),
                                     capture_output=True, timeout=timeout + 30, check=False)
            stdout, stderr, returncode = process.stdout, process.stderr, process.returncode
        except subprocess.TimeoutExpired as expired:
            # Le harnais arrête lui-même un processus bloqué ; ceci n'arrive que s'il
            # ne le peut pas. Le processus est alors tué, sans résultat positif.
            stdout, stderr, returncode = expired.stdout or b"", expired.stderr or b"", None
        stdout = stdout.decode(errors="replace")
        stderr = stderr.decode(errors="replace")
        raw_result = _hostile_file(output / "result.json", output, 8_000_000)
        try:
            result = json.loads(raw_result) if raw_result else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        stacks = (_hostile_file(output / "stacks.txt", output, 1_000_000) or b"").decode(
            errors="replace")
        prefix = str(self.copy) + "/"
        rows = [
            {**row, "file": row["file"].replace(prefix, "")}
            for row in result.get("profile", [])
            if str(row.get("file", "")).startswith(prefix)
        ]
        evidence = Path(context["evidence_dir"])
        evidence.mkdir(parents=True, exist_ok=True)
        for name in ("profile.pstats", "stacks.txt"):
            content = _hostile_file(output / name, output, 50_000_000)
            if content is not None:
                (evidence / name).write_bytes(content)
        return {
            "instance": context["authorized_instance"], "arguments": arguments,
            "timeout_seconds": timeout,
            "exit_code": result.get("exit_code", returncode),
            "hung": bool(stacks.strip()) or returncode is None,
            "stdout_tail": stdout[-CAPTURE_LIMIT:].replace(prefix, ""),
            "stderr_tail": stderr[-CAPTURE_LIMIT:].replace(prefix, ""),
            "exception": (result.get("exception") or "")[-CAPTURE_LIMIT:].replace(prefix, ""),
            "stacks_at_timeout": stacks[-CAPTURE_LIMIT:].replace(prefix, ""),
            "project_profile_by_own_time": sorted(
                rows, key=lambda row: -row["own_seconds"])[:PROFILE_ROWS],
            "project_profile_by_cumulative_time": sorted(
                rows, key=lambda row: -row["cumulative_seconds"])[:PROFILE_ROWS],
            "evidence_files": sorted(str(evidence / name) for name in ("profile.pstats", "stacks.txt")
                                     if (evidence / name).exists()),
            "confinement": "seatbelt: no network, no /Users read outside the frozen copy, "
                           "writes limited to the capture folders",
        }

    def cleanup(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
        cleaned = self.root is None or not self.root.exists()
        self.root = self.copy = None
        return {"cleaned": cleaned}


# --------------------------------------------------------------- visual-parity

def chrome_profile(workspace: Path, writable: tuple[Path, ...]) -> str:
    """Seatbelt du rendu. Chrome ne démarre pas sous le refus par défaut des
    commandes de vérification (sockets internes, services système) : ici tout ce
    qui n'est pas nommé reste permis, mais toute écriture hors des dossiers du
    rendu (et du dossier de socket que Chrome crée sous T/), tout réseau distant
    et toute lecture de /Users sont refusés."""

    quoted = _seatbelt_string
    allowed = " ".join(f"(subpath {quoted(str(path))})" for path in (workspace, *writable))
    socket = '(regex #"^/private/var/folders/[^/]+/[^/]+/T/com[.]google[.]Chrome[.][^/]+(/.*)?$")'
    return f"""(version 1)
(allow default)
(deny file-write*)
(allow file-write* {allowed} (literal "/dev/null") (literal "/dev/tty") {socket})
(deny network-outbound (remote ip))
(deny network-inbound (remote ip))
(deny file-read* (subpath "/Users") (subpath "/private/var/root"))
"""


class HeadlessChromeDriver:
    """Rendu headless confiné puis différence de pixels contre la référence figée."""

    CANDIDATE = ".potato-visual-candidate"

    def __init__(self, chrome: Path = CHROME):
        self.chrome = chrome
        self.root: Path | None = None
        self.copy: Path | None = None

    def launch(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        if not self.chrome.is_file():
            raise LocalAdapterError(f"navigateur headless absent : {self.chrome}")
        self.root = Path(tempfile.mkdtemp(prefix="potato-visual-")).resolve()
        self.copy = export_revision(context["repository_path"], context["base_commit"],
                                    self.root / "copy")
        return {"copy": str(self.copy), "base_commit": context["base_commit"]}

    def _states_dir(self, context: Mapping[str, Any]) -> Path:
        assert self.copy is not None
        return _inside(self.copy, str(context["contract"]["states"]))

    def health(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        assert self.copy is not None
        manifest = visual_parity.load_manifest(self.copy)
        states = self._states_dir(context)
        return {"healthy": manifest is not None and states.is_dir() and SANDBOX_EXEC.is_file(),
                "baseline": manifest and manifest.get("baseline"),
                "states_dir": str(context["contract"]["states"])}

    def states(self, context: Mapping[str, Any]) -> list[str]:
        return sorted(path.name for path in self._states_dir(context).glob("*.html"))

    def capture(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        assert self.root is not None and self.copy is not None
        width, height = (int(value) for value in context["contract"].get("viewport", (800, 600)))
        output = self.copy / self.CANDIDATE
        output.mkdir()
        profile_dir = self.root / "chrome"
        profile_dir.mkdir()
        sandbox = self.root / "render.sb"
        sandbox.write_text(chrome_profile(self.copy, (profile_dir,)), encoding="utf-8")
        captured, attempts = {}, {}
        for name in context["states"]:
            page = self._states_dir(context) / name
            png = output / (Path(name).stem + ".png")
            content, attempts[png.name] = self._stable_render(
                page, png, output, profile_dir, sandbox, width, height)
            captured[png.name] = hashlib.sha256(content).hexdigest()
        return {"candidate": self.CANDIDATE, "images": captured, "viewport": [width, height],
                "renders_until_stable": attempts}

    STABLE_RENDERS = 4

    def _stable_render(self, page: Path, png: Path, output: Path, profile_dir: Path,
                       sandbox: Path, width: int, height: int) -> tuple[bytes, int]:
        """Chrome headless peut capturer une image en cours de peinture (bloc
        tronqué ou dupliqué, observé sous charge). Un état n'est retenu que si deux
        rendus consécutifs sont identiques au pixel près ; sinon refus, jamais un
        résultat positif."""

        previous = None
        for attempt in range(1, self.STABLE_RENDERS + 1):
            content = self._render(page, png, output, profile_dir, sandbox, width, height)
            image = visual_parity.decode_png(content)
            if previous is not None and visual_parity.compare(previous, image)["identical"]:
                return content, attempt
            previous = image
        raise LocalAdapterError(f"capture_unstable: {page.name} ({self.STABLE_RENDERS} rendus)")

    def _render(self, page: Path, png: Path, output: Path, profile_dir: Path,
                sandbox: Path, width: int, height: int) -> bytes:
        if png.exists() or png.is_symlink():
            png.unlink()
        command = [
            str(SANDBOX_EXEC), "-f", str(sandbox), str(self.chrome), "--headless=new",
            "--no-sandbox", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-crash-reporter", "--disable-breakpad",
            # Jamais le trousseau macOS de l'utilisateur (aucune fenêtre système) :
            # profil jetable et trousseau simulé.
            "--use-mock-keychain", f"--user-data-dir={profile_dir}", "--hide-scrollbars",
            "--force-device-scale-factor=1", f"--window-size={width},{height}",
            f"--screenshot={png}", page.as_uri(),
        ]
        done = subprocess.run(command, env=_environment(profile_dir), capture_output=True,
                              text=True, timeout=120, check=False)
        content = _hostile_file(png, output, 50_000_000)
        if content is None:
            raise LocalAdapterError(
                f"rendu impossible pour {page.name} (code {done.returncode}) : {done.stderr[-300:]}")
        return content

    def compare(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        assert self.copy is not None
        evidence = Path(context["evidence_dir"])
        evidence.mkdir(parents=True, exist_ok=True)
        result = visual_parity.run(self.copy, self.CANDIDATE, evidence)
        candidate_dir = self.copy / self.CANDIDATE
        for image in result["images"]:
            content = _hostile_file(candidate_dir / image["image"], candidate_dir, 50_000_000)
            if content is not None:
                (evidence / f"{image['image']}.candidate.png").write_bytes(content)
        return {**result, "match": result["identical"] and not result["unmatched_candidates"]}

    def cleanup(self, context: Mapping[str, Any]) -> Mapping[str, Any]:
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
        cleaned = self.root is None or not self.root.exists()
        self.root = self.copy = None
        return {"cleaned": cleaned}
