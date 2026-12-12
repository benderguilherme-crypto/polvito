"""Ce que l'utilisateur voit avec son code de confirmation (canal de session).

Le code ne quitte jamais Potato sans ce qu'il confirme, en entier : une fenêtre
d'alerte du système montre tout ce que Potato a affiché pour poser la question. Pas
de notification : macOS la masque en mode Concentration et en coupe le texte. Une
demande qui ne peut pas être montrée en entier ne reçoit aucun code (voir
session_channel)."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
from typing import Any

# Au-delà, l'alerte dépasserait un écran d'ordinateur portable (mesuré : 2 490
# caractères tiennent sur 982 points de haut) : refus plutôt qu'un texte coupé.
PRESENTATION_MAX_CHARS = 2500
PRESENTATION_MAX_LINES = 42     # lignes affichées, à 60 caractères par ligne
CODE_TTL_SECONDS = 900.0
# Questions qui lancent une demande : ces champs partent au moteur (la demande, puis le
# contexte repris d'un run précédent), ils doivent figurer mot pour mot dans ce que
# l'utilisateur voit avec son code.
REQUEST_FIELDS = {"confirm_action": ("message", "request"),
                  "confirm_autonomous_prepare": ("objective",),
                  "confirm_swarm_prepare": ("objective",), "confirm_impl_prepare": ("objective",),
                  "confirm_hillclimb_prepare": ("objective",), "confirm_perf_issue": ("symptom",),
                  "confirm_tool_plan": ("plan_text",),
                  "confirm_sensitive_tool_action": ("action_text",)}


def _applescript_text(value: str) -> str:
    """Littéral AppleScript sûr : caractères imprimables seulement, guillemets échappés."""

    clean = "".join(char for char in value if char.isprintable())[:180]
    return '"' + clean.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _applescript_block(value: str) -> str:
    """Littéral AppleScript multiligne ; le texte a déjà été vérifié par `presentation`."""

    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return '"' + escaped + '"'


def displayed_lines(text: str) -> int:
    return sum(max(1, math.ceil(len(line) / 60)) for line in text.split("\n"))


def notify_user(code: str, question: str = "") -> bool:
    """Remet le code à l'utilisateur avec ce qu'il confirme, en entier, dans une fenêtre
    d'alerte du système. Le script passe par l'entrée standard d'osascript : le code
    n'apparaît jamais dans la liste des processus. Faux si la surface est indisponible."""

    if os.environ.get("POTATO_CHANNEL_NOTIFY") == "0" or sys.platform != "darwin" \
            or not shutil.which("osascript"):
        return False
    shown = "".join(char for char in (question or "question en attente")
                    if char.isprintable() or char == "\n")
    script = (f"display alert {_applescript_text('Polvito — code ' + code)} message "
              f"{_applescript_block(shown)} giving up after {int(CODE_TTL_SECONDS)}")
    try:  # l'alerte attend l'utilisateur : on vérifie seulement qu'elle s'est ouverte
        process = subprocess.Popen(["osascript", "-"], stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        process.stdin.write(script.encode("utf-8"))
        process.stdin.close()
        return process.wait(timeout=4) == 0  # une erreur d'affichage arrive avant
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False


def presentation(pending: dict[str, Any], shown: list[str],
                 question: str) -> tuple[str | None, str]:
    """Ce que l'utilisateur verra avec son code, ou None et le motif du refus.

    Pour une question qui lance une demande : tout ce que Potato a affiché pour la
    poser, qui doit contenir la demande mot pour mot. Pour les autres : la question."""

    from session_store import contains_secret

    fields = REQUEST_FIELDS.get(str(pending.get("kind")))
    text = question if fields is None else "\n".join(shown).strip("\n")
    if len(text) > PRESENTATION_MAX_CHARS or displayed_lines(text) > PRESENTATION_MAX_LINES:
        return None, (f"la demande est trop longue pour être montrée en entier "
                      f"({len(text)} caractères, {displayed_lines(text)} lignes affichées)")
    if fields is None:
        return question, ""
    sent = [str(pending[field]) for field in fields if pending.get(field) is not None]
    if contains_secret(text):
        return None, "la demande semble contenir un secret, elle n'est jamais affichée"
    if not sent or any(not (char.isprintable() or char == "\n")
                       for request in sent for char in request) \
            or any(request not in text for request in sent):
        return None, ("la demande exacte qui partirait n'apparaît pas telle quelle dans ce "
                      "qui serait montré (caractères invisibles ou de contrôle)")
    return text, ""
