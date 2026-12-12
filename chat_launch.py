"""Ouverture vérifiée dans ORCA et résultat explicite du lancement détaché."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def launch_status(root, state, detail=""):
    # Remplacement atomique : le lanceur ne peut pas lire un résultat partiel.
    target = root / "launch-status.json"
    temporary = root / "launch-status.tmp"
    temporary.write_text(json.dumps({"state": state, "detail": detail}), encoding="utf-8")
    temporary.replace(target)


def wait_for_launch(process, root, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Le service Polvito s’est arrêté pendant son lancement.")
        status = root / "launch-status.json"
        if status.exists():
            result = json.loads(status.read_text())
            if result["state"] == "ready":
                return
            if result["state"] == "error":
                raise RuntimeError(result["detail"])
        time.sleep(0.1)
    raise RuntimeError("ORCA n’a pas confirmé l’ouverture de Polvito dans le délai prévu.")


def open_in_orca(url, workspace, root, page=None):
    # Le double-clic du Finder peut fournir un PATH réduit ; aucun outil à installer.
    cli = shutil.which("orca") or "/Applications/Orca.app/Contents/Resources/bin/orca"
    resources = Path(cli).resolve().parent.parent
    electron = resources.parent / "MacOS" / "Orca"
    client_root = resources / "app.asar.unpacked" / "out"
    if not electron.is_file() or not (client_root / "cli/runtime-client.js").is_file():
        raise RuntimeError("Le client local de la version installée d’ORCA est introuvable.")
    env = {key: value for key, value in os.environ.items()
           if key not in {"ORCA_PAIRING_CODE", "ORCA_REMOTE_PAIRING", "ORCA_ENVIRONMENT",
                          "NODE_OPTIONS", "NODE_REPL_EXTERNAL_MODULE"}}
    worktree = f"path:{workspace.resolve()}"
    if page is None:
        opened = subprocess.run([cli, "tab", "create", "--url", url, "--worktree", worktree, "--json"],
                                capture_output=True, text=True, timeout=30, env=env)
        result = json.loads(opened.stdout)
        page = result.get("result", {}).get("browserPageId")
        if opened.returncode or result.get("ok") is not True or not page:
            raise RuntimeError("ORCA n’a pas créé l’onglet Polvito.")
        (root / "orca-page.txt").write_text(page, encoding="utf-8")
    # --focus seul prépare un onglet masqué ; l’activation de l’espace est nécessaire.
    revealed = subprocess.run([str(electron), str(ROOT / "scripts/orca_reveal.cjs"),
                               str(client_root), worktree, page],
                              capture_output=True, text=True, timeout=45,
                              env={**env, "ELECTRON_RUN_AS_NODE": "1"})
    if revealed.returncode:
        raise RuntimeError("ORCA n’a pas confirmé l’affichage de Polvito : " + revealed.stderr.strip())
    # La sélection interne d’ORCA ne met pas l’application devant le Terminal du Finder.
    subprocess.run(["/usr/bin/open", "-a", str(resources.parent.parent)],
                   check=True, capture_output=True, timeout=10)
    return page
