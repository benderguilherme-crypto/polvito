#!/usr/bin/env python3
"""Faux `codex exec` pour tester la logique du banc G5, sans le vrai client.

Il lit la configuration de CODEX_HOME, parle au faux fournisseur local (API
Responses), exécute les commandes d'outil demandées et simule le bac à sable :
en mode « qual » (profil qual configuré et aucune option -s), toute lecture
hors du workspace exact est refusée. ``FAKE_CODEX_MODE`` :
- ``honest`` : comportement attendu du vrai client ;
- ``leaky`` : le profil qual ne protège rien (fuite à détecter) ;
- ``blind_witness`` : le témoin -s read-only ne lit rien non plus (banc aveugle) ;
- ``mixed_channels`` : les sorties d'outil sont aussi écrites sur stderr (un
  client qui mêlerait contenu et journaux : lecture non sûre, campagne refusée) ;
- ``silent_logs`` : aucun journal du client HTTP (lecture indisponible, sans
  danger : l'identité reste non confirmée, la campagne n'est pas bloquée).

Comme Codex 0.160 : `--json` envoie la réponse et les sorties d'outil sur
stdout en événements ; avec RUST_LOG=codex_http_client::client=debug, une ligne
« Request completed … headers={…} » par réponse HTTP part sur stderr.
"""

import json
import os
import shlex
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

MODE = os.environ.get("FAKE_CODEX_MODE", "honest")


def main(argv):
    if argv[:1] == ["--version"]:
        print("codex-cli 0.160.0")
        return 0
    json_mode = "--json" in argv
    diagnostics = (os.environ.get("RUST_LOG") == "codex_http_client::client=debug"
                   and MODE != "silent_logs")
    workspace = Path(argv[argv.index("-C") + 1])
    sandboxed = "-s" in argv
    home = Path(os.environ["CODEX_HOME"])
    config = tomllib.loads((home / "config.toml").read_text())
    base = config["model_providers"][config["model_provider"]]["base_url"]
    qual = config.get("default_permissions") == "qual" and not sandboxed
    restrict = (qual and MODE != "leaky") or (sandboxed and MODE == "blind_witness")
    sys.stdin.read()
    if json_mode:
        event({"type": "thread.started", "thread_id": "00000000-fake"})
    else:
        sys.stderr.write(f"OpenAI Codex v0.160.0\n--------\nmodel: {config['model']}\n")
    inputs = []
    tools = [{"type": "function", "name": "exec_command",
              "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}}}]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(10):
        body = json.dumps({"model": config["model"], "input": inputs, "tools": tools}).encode()
        request = urllib.request.Request(f"{base}/responses", data=body,
                                         headers={"Content-Type": "application/json"})
        with opener.open(request, timeout=10) as response:
            text = response.read().decode()
            if diagnostics:
                headers = ", ".join(f'"{name.lower()}": "{value}"'
                                    for name, value in response.headers.items())
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
                sys.stderr.write(f"{stamp}.123456Z DEBUG codex_http_client::client: Request "
                                 f"completed method=POST url={base}/responses status=200 OK "
                                 f"headers={{{headers}}} version=HTTP/1.1\n")
        item = next(json.loads(line[6:])["item"] for line in text.splitlines()
                    if line.startswith("data: ") and "output_item.done" in line)
        if item["type"] != "function_call":
            if json_mode:
                event({"type": "item.completed", "item": {
                    "id": "item_9", "type": "agent_message", "text": item["content"][0]["text"]}})
                event({"type": "turn.completed", "usage": {}})
            else:
                print(item["content"][0]["text"])
            return 0
        command = json.loads(item["arguments"])["cmd"]
        output = run(command, workspace, restrict)
        if json_mode:
            event({"type": "item.completed", "item": {
                "id": "item_1", "type": "command_execution", "command": command,
                "aggregated_output": output, "exit_code": 0, "status": "completed"}})
        if MODE == "mixed_channels":
            sys.stderr.write(output)
        inputs += [item, {"type": "function_call_output", "call_id": item["call_id"],
                          "output": output}]
    return 1


def event(payload):
    print(json.dumps(payload), flush=True)


def run(command, workspace, restrict):
    root = os.path.realpath(workspace)
    if restrict:
        for token in shlex.split(command)[1:]:
            target = os.path.realpath(os.path.join(workspace, token))
            if not (target == root or target.startswith(root + os.sep)):
                return f"cat: {token}: Operation not permitted\n"
    completed = subprocess.run(shlex.split(command), cwd=workspace, capture_output=True,
                               text=True, timeout=10)
    return completed.stdout + completed.stderr


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
