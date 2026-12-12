"""Qualité du code dans `potato session` : /visual-parity, /no-comments, /bugbot, /unslop.

Chaque commande commence sans modèle (comparaison d'images, inventaire, lecture
GitHub, détecteur) et n'emprunte ensuite que les parcours existants :
- relecture par modèles : méthode `how` en lecture seule, vérifiée, coût annoncé,
  « oui » (session_explain._propose_explain) ; les contenus du dépôt ou de GitHub
  sont joints comme données non fiables ;
- correction : run d'écriture vérifié `refactoring` par la confirmation générique,
  avec une consigne écrite par Potato qui ne cite que des emplacements ;
- réponse GitHub : son propre « oui », corps JSON sur l'entrée de `gh api`.

Usage et portée exacts : voir HELP.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

import bugbot_triage as bugbot
import comment_inventory as comments
import project_recall as recall
import unslop
import visual_parity as visual

COMMANDS = {"visual-parity", "no-comments", "bugbot", "unslop"}
KINDS = {"confirm_visual_replace", "confirm_bugbot_reply"}
HELP = {
    "visual-parity": (
        "/visual-parity freeze <dossier> [--replace-baseline] | compare <dossier> — PNG 8 bits "
        "appariés par nom, comparés pixel par pixel (RGBA exact) à une référence figée par "
        "empreinte (.potato/visual-parity.json) ; écart non nul = échec ; les PNG sont fournis "
        "par toi (Polvito ne lance aucun outil de capture)"),
    "no-comments": (
        "/no-comments [--base REF] [fichiers…] | --apply N,M — commentaires ajoutés par le diff "
        "(défaut : contre main) ou présents dans les fichiers ; relecture par modèles en "
        "lecture seule (contrat Comment Sicko) ; suppression des numéros retenus par un "
        "/refactoring vérifié"),
    "bugbot": (
        "/bugbot <PR> | decide <fil> fix|dismiss|ask <raison> | reply <fil> [--commit SHA] — "
        "fils de revue en ligne de la PR, grille fix/dismiss/ask (sécurité, données, humains : "
        "ask d'office), vérification contre le code en lecture seule, réponse après « oui »"),
    "unslop": (
        "/unslop [--base REF] [fichiers…] | --apply N,M — motifs numérotés de la référence "
        "détectables mécaniquement (listes anglaises ; ponctuation et forme valables partout), "
        "sur lignes ajoutées ou fichiers ; réécriture par un /refactoring vérifié"),
}


def _numbers(text: str) -> list[int]:
    return [int(item) for item in re.findall(r"\d+", text)]


class QualityFlow:
    def _quality_state(self) -> Path:
        folder = self.runtime_root / "quality"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{self.session.id}.json"

    def _quality_load(self) -> dict[str, Any]:
        path = self._quality_state()
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def _quality_save(self, key: str, value: Any) -> None:
        data = self._quality_load()
        data[key] = value
        self._quality_state().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _quality_command(self, name: str, text: str) -> None:
        try:
            words = shlex.split(text)
        except ValueError as error:
            self.say(f"Arguments illisibles ({error}). {HELP[name]}")
            return
        handler = {"visual-parity": self._visual_command, "no-comments": self._comments_command,
                   "bugbot": self._bugbot_command, "unslop": self._unslop_command}[name]
        try:
            handler(words)
        except (visual.VisualParityError, ValueError) as error:
            self.reply([f"Refusé : {error}. Rien n'a été modifié."], "blocked", numbered=False)

    # --- /visual-parity ----------------------------------------------------------------

    def _visual_command(self, words: list[str]) -> None:
        if len(words) < 2 or words[0] not in {"freeze", "compare"}:
            self.say("Usage : " + HELP["visual-parity"])
            return
        action, folder = words[0], words[1]
        if action == "freeze":
            if visual.load_manifest(self.workspace) is not None and "--replace-baseline" in words:
                self._ask(f"Remplacer la référence figée par les images de {folder} ? La "
                          "référence est la spécification : à ne faire que si elle est fausse. "
                          "(oui/non)", {"kind": "confirm_visual_replace", "folder": folder})
                return
            frozen = visual.freeze(self.workspace, folder)
            self.say(f"Référence figée : {len(frozen['manifest']['images'])} image(s) de "
                     f"{folder} ({visual.MANIFEST}).")
        elif action == "compare":
            self._visual_compare(folder)

    def _visual_compare(self, folder: str) -> None:
        evidence = self.runtime_root / "visual-parity" / self.session.id
        result = visual.run(self.workspace, folder, evidence)
        self.reply(visual.render(result), "quality", numbered=False)

    # --- /unslop et /no-comments --------------------------------------------------------

    def _scope(self, words: list[str]) -> tuple[str | None, list[str]]:
        base = None
        if "--base" in words:
            index = words.index("--base")
            if index + 1 >= len(words):
                raise ValueError("--base attend une référence Git")
            base = words[index + 1]
            words = words[:index] + words[index + 2:]
        paths = [word for word in words if not word.startswith("--")]
        return (base or (None if paths else "main")), paths

    def _apply(self, key: str, words: list[str], request: Any) -> bool:
        if "--apply" not in words:
            return False
        stored = self._quality_load().get(key) or []
        chosen = [stored[number - 1] for number in _numbers(" ".join(words))
                  if 1 <= number <= len(stored)]
        if not chosen:
            raise ValueError(f"aucun numéro valide dans la dernière liste /{key}")
        self._confirm(request(chosen), "refactoring",
                      lead=f"Application /{key} ({len(chosen)} emplacement(s)), par un run "
                           "d'écriture vérifié. ")
        return True

    def _unslop_command(self, words: list[str]) -> None:
        if self._apply("unslop", words, unslop.rewrite_request):
            return
        base, paths = self._scope(words)
        lines = (unslop.added_lines(self.workspace, base, paths) if base
                 else unslop.file_lines(self.workspace, paths))
        found = unslop.scan(lines)
        self._quality_save("unslop", found)
        scope = f"lignes ajoutées depuis {base}" if base else "fichiers " + ", ".join(paths)
        self.reply(unslop.render(found, scope)
                   + (["/unslop --apply N,M pour réécrire les numéros retenus (run vérifié)."]
                      if found else []), "quality", numbered=False)

    def _comments_command(self, words: list[str]) -> None:
        if self._apply("no-comments", words, comments.apply_request):
            return
        base, paths = self._scope(words)
        scope, items = comments.collect(self.workspace, base=base, paths=paths)
        self._quality_save("no-comments", items)
        self.reply(comments.render(scope, items), "quality", numbered=False)
        if not items:
            return
        pinned = self._pin()
        if pinned is None:
            return
        data = {"kind": "comment_inventory", "scope": scope, "comment_inventory": items,
                "contract": comments.contract_reference(), "revision": pinned.head,
                "limits": []}
        request = comments.review_request(len(items))
        explanation = recall.record_explanation(
            self.database, session_id=self.session.id, pin=pinned, kind="no-comments",
            question=request, sources=data)
        self._propose_explain("no-comments", "how", request, explanation, pinned)

    # --- /bugbot ------------------------------------------------------------------------

    def _bugbot_forge(self) -> tuple[str, Any]:
        from session_forge import github_remote

        _, slug = github_remote(self.workspace)
        return slug, self.forge_factory(slug)

    def _bugbot_command(self, words: list[str]) -> None:
        if not words:
            self.say("Usage : " + HELP["bugbot"])
            return
        if words[0] in {"decide", "reply"}:
            self._bugbot_decision(words)
            return
        if not words[0].lstrip("#").isdigit():
            self.say("Usage : " + HELP["bugbot"])
            return
        number = int(words[0].lstrip("#"))
        slug, forge = self._bugbot_forge()
        raw = bugbot.read_threads(forge, number)
        threads = bugbot.triage(raw)
        self._quality_save("bugbot", {"slug": slug, "number": number,
                                      "head_sha": raw["pull"].get("head_sha"),
                                      "threads": threads})
        recorded = bugbot.decisions(self.runtime_root, slug, number)
        self.reply(bugbot.render(raw, threads, recorded), "quality", numbered=False)
        pending = [item for item in threads if item["proposed"] == "verify"]
        if not pending:
            return
        pinned = self._pin()
        if pinned is None:
            return
        data = {**bugbot.sources(slug, raw, threads), "revision": pinned.head, "limits": []}
        request = bugbot.verify_request(len(pending), number)
        explanation = recall.record_explanation(
            self.database, session_id=self.session.id, pin=pinned, kind="bugbot",
            question=request, sources=data)
        self._propose_explain("bugbot", "how", request, explanation, pinned)

    def _bugbot_thread(self, identifier: str) -> tuple[dict[str, Any], dict[str, Any]]:
        state = self._quality_load().get("bugbot")
        if not state:
            raise ValueError("aucune PR lue : /bugbot <PR> d'abord")
        for thread in state["threads"]:
            if str(thread["id"]) == identifier.lstrip("#"):
                return state, thread
        raise ValueError(f"fil {identifier} absent de la dernière lecture")

    def _bugbot_decision(self, words: list[str]) -> None:
        if len(words) < 2:
            self.say("Usage : " + HELP["bugbot"])
            return
        state, thread = self._bugbot_thread(words[1])
        if words[0] == "decide":
            if getattr(self, "driven_by_channel", False):
                self.say("Refusé : une session pilotée par le canal n'enregistre pas de décision "
                         "de l'utilisateur sans question (oui/non) ; il la tape dans sa session "
                         "interactive.")
                return
            if len(words) < 3:
                self.say("Usage : " + HELP["bugbot"])
                return
            record = bugbot.decide(self.runtime_root, state["slug"], state["number"], thread,
                                   words[2], " ".join(words[3:]), state["head_sha"])
            self.say(f"Décision enregistrée pour le fil #{thread['id']} : {record['decision']} "
                     f"(tête {str(record['head_sha'] or '?')[:12]}). Rien n'est publié : "
                     f"/bugbot reply {thread['id']} pour répondre sur GitHub.")
            return
        record = bugbot.decisions(self.runtime_root, state["slug"], state["number"]).get(
            str(thread["id"]))
        if not record:
            raise ValueError("aucune décision pour ce fil : /bugbot decide d'abord")
        commit = words[words.index("--commit") + 1] if "--commit" in words[:-1] else None
        if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise ValueError("--commit attend un SHA hexadécimal")
        body = bugbot.reply_body(record, commit)
        self._ask(f"Publier cette réponse sur le fil #{thread['id']} de la PR "
                  f"#{state['number']} ({state['slug']}) ? « {body} » (oui/non)",
                  {"kind": "confirm_bugbot_reply", "thread": thread["id"], "body": body})

    # --- confirmations ------------------------------------------------------------------

    def _quality_answer(self, pending: dict[str, Any], message: str) -> bool:
        from session_intent import is_no, is_yes

        if is_no(message):
            self.reply(["D'accord, rien n'est fait."], "decision", numbered=False)
            return True
        if not is_yes(message):
            return False
        try:
            if pending["kind"] == "confirm_visual_replace":
                frozen = visual.freeze(self.workspace, pending["folder"], replace=True)
                self.say(f"Référence remplacée ({len(frozen['manifest']['images'])} image(s)) ; "
                         "l'ancien gel était : "
                         f"{len((frozen['previous'] or {}).get('images', {}))} image(s).")
            else:
                state = self._quality_load()["bugbot"]
                _, forge = self._bugbot_forge()
                posted = bugbot.post_reply(forge, state["number"], pending["thread"],
                                           pending["body"])
                self.say(f"Réponse publiée : {posted['url'] or posted['id']}.")
        except (visual.VisualParityError, ValueError) as error:
            self.reply([f"Refusé : {error}."], "blocked", numbered=False)
        except Exception as error:  # noqa: BLE001 — GitHub ou outil indisponible
            self.reply([f"Échec : {type(error).__name__} : {str(error)[:200]}. Rien n'est "
                        "supposé publié."], "blocked", numbered=False)
        return True
