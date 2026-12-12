"""`potato watch` : exécutant d'arrière-plan et lecture des surveillances de PR.

- `potato watch run <id> [--runtime-root R]` : lit la PR jusqu'à un arrêt (lancé
  par /watch ; un second exécutant sur la même surveillance repart aussitôt) ;
- `potato watch status [--workspace W] [--runtime-root R]` ;
- `potato watch stop <id> [--runtime-root R]` : annulation.

Aucune surveillance n'est créée ici : le contrat se confirme dans `potato session`.
L'exécutant observe seulement ; une correction autorisée attend la session.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pr_watch
from github_forge import GitHubForge
from final_report_render import terminal_safe


def run_watch_command(arguments: list[str]) -> None:
    import potato

    parser = argparse.ArgumentParser(prog="polvito watch")
    parser.add_argument("action", choices=["run", "status", "stop"])
    parser.add_argument("watch_id", nargs="?")
    parser.add_argument("--workspace")
    parser.add_argument("--runtime-root")
    options = parser.parse_args(arguments)
    database = potato._runtime_root(options.runtime_root) / "runtime.db"
    if not database.exists():
        raise SystemExit(f"Runtime introuvable ({database.parent}) : aucune surveillance.")
    if options.action == "status":
        workspace = Path(options.workspace).resolve() if options.workspace else None
        watches = pr_watch.listing(database, workspace)
        for watch in watches:
            for line in pr_watch.status_lines(watch):
                print(terminal_safe(line))
        if not watches:
            print("Aucune surveillance de PR.")
        return
    if not options.watch_id:
        parser.error("identifiant de surveillance requis")
    watch = pr_watch.get(database, options.watch_id)
    if watch is None:
        raise SystemExit(f"Surveillance {options.watch_id} introuvable.")
    if options.action == "stop":
        done = pr_watch.stop(database, watch["id"], "cancelled", "demandé depuis le terminal")
        print("Surveillance annulée." if done else "Surveillance déjà arrêtée.")
        return
    reason = pr_watch.run(database, watch["id"], GitHubForge(watch["repo"]),
                          on_tick=lambda r, summary: print(terminal_safe(summary), flush=True))
    final = pr_watch.get(database, watch["id"])
    for line in pr_watch.status_lines(final):
        print(terminal_safe(line))
    if reason is None:
        print("Un autre exécutant tient cette surveillance : rien n'est fait ici.")
