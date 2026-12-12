"""Équipe durable : configurée une fois, réutilisée partout, jamais élargie ni devinée.

Hors ligne : aucun appel de modèle. Les profils sont ceux du catalogue livré
(router.json) ; chaque test a son runtime jetable.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import argparse
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import potato
import session_synthesis
import team
from session import PotatoSession


# Constat réel du 27 oct. (profile_availability.json de l'opérateur), rejoué ici
# explicitement : les scénarios d'équipe datent de cette situation.
FABLE_REFUSED = {"claude-fable-5-1": "2026-10-27 : ses garde-fous refusent tout message "
                                     "sous --restricted (confinement Potato)"}


def profiles(unavailable=None):
    """Catalogue livré, lu dans un runtime jetable : rien du runtime de la machine.

    ``unavailable`` rejoue un `profile_availability.json` ({profil: motif})."""
    with tempfile.TemporaryDirectory() as runtime:
        if unavailable:
            (Path(runtime) / "profile_availability.json").write_text(
                json.dumps(unavailable), encoding="utf-8")
        with potato._command_runtime(runtime):
            return {key: value for key, value in potato._active_profiles().items()
                    if not (value.get("options") or {}).get("auto_qualified")}


def admitted(model="gpt-6.1-sol", family="openai", expires="2026-11-09T13:14:38+00:00",
             served="provider_confirmed"):
    """Profil tel qu'auto_profiles.build_profile le construit : lecture seule, Codex."""
    return {"adapter": "codex", "model": model, "family": family, "auth_ref": "auth-qual",
            "options": {"available": True, "auto_qualified": True,
                        "join_provider_pools": False, "scarce_credits": True,
                        "provider_label": "OpenAI (auto-qualifié)", "model_label": model,
                        "qualifications": {},
                        "auto_qualification": {"expires_at": expires,
                                               "served_identity": served}},
            "capabilities": {"read_workspace": "validated", "structured_output": "validated",
                             "review": "validated", "judge": "validated",
                             "write_isolated_workspace": "untested",
                             "execute_commands": "untested", "write_code": "untested"}}


class TeamStorage(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.profiles = profiles()

    def tearDown(self):
        self.temporary.cleanup()

    def test_no_team_gives_no_pool(self):
        self.assertIsNone(team.load(self.root))
        self.assertIsNone(team.pool_argument(self.root, self.profiles))

    def test_saved_providers_expand_to_their_qualified_profiles(self):
        saved, pool = team.save(self.root, ["openai", "xai"], policy="quality_first",
                                call_cap=None, set_via="test", profiles=self.profiles)
        self.assertEqual(saved.providers, ("openai", "xai"))
        argument = team.pool_argument(self.root, self.profiles)
        self.assertEqual(argument.source, "team_config")
        self.assertEqual(argument.split(","), pool)
        self.assertEqual(set(pool), {"codex-default", "grok-default"})

    def test_an_unknown_provider_is_refused_and_nothing_is_written(self):
        with self.assertRaises(team.TeamError):
            team.save(self.root, ["mistral"], policy="quality_first", call_cap=None,
                      set_via="test", profiles=self.profiles)
        self.assertFalse(team.path(self.root).exists())

    def test_a_provider_that_lost_its_profiles_makes_the_team_unusable_not_substituted(self):
        team.save(self.root, ["openai", "xai"], policy="quality_first", call_cap=None,
                  set_via="test", profiles=self.profiles)
        without_xai = {key: value for key, value in self.profiles.items()
                       if value.get("family") != "xai"}
        with self.assertRaises(team.TeamError) as raised:
            team.pool_argument(self.root, without_xai)
        self.assertIn("--models pour ce seul lancement", str(raised.exception))

    def test_every_replaced_version_stays_in_history(self):
        for providers in (["openai", "xai"], ["anthropic", "openai"]):
            team.save(self.root, providers, policy="balanced", call_cap=6, set_via="test",
                      profiles=self.profiles)
        self.assertTrue(team.clear(self.root))
        data = json.loads(team.path(self.root).read_text())
        self.assertIsNone(data["current"])
        self.assertEqual([item["providers"] for item in data["history"]],
                         [["openai", "xai"], ["anthropic", "openai"]])
        self.assertIsNone(team.load(self.root))

    def test_an_unreadable_file_is_an_error_never_an_empty_team(self):
        team.path(self.root).write_text("{not json")
        with self.assertRaises(team.TeamError):
            team.load(self.root)
        self.assertIsNone(team.load_quietly(self.root))  # préférences : ne décide rien

    def test_a_single_model_team_is_told_it_cannot_verify_independently(self):
        pool = ["claude-default", "claude-writer"]  # deux profils, un seul modèle
        self.assertIn("aucune vérification indépendante",
                      team.independence_note(pool, self.profiles))
        self.assertIsNone(team.independence_note(["claude-default", "codex-default"],
                                                 self.profiles))


def team_approval_pending(root):
    import team_approval

    return team_approval.pending(root)


class SeveralModelsPerProvider(unittest.TestCase):
    """Contrat produit (docs/CONTRAT-PRODUIT.md, §2-3) : autoriser un fournisseur n'est pas
    choisir un seul de ses modèles. Réel (2 nov.) : gpt-6.1-sol, qualifié par Polvito en
    lecture et admis jusqu'au 9 nov., restait hors de l'équipe anthropic + openai ; Arena
    et architecture étaient refusées faute de trois modèles distincts."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.profiles = {**profiles(FABLE_REFUSED), "auto-gpt61": admitted()}

    def test_an_admitted_model_of_an_authorized_provider_joins_the_team(self):
        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=self.profiles)
        self.assertIn("auto-gpt61", pool)
        self.assertIn("codex-default", pool)
        shown = "\n".join(team.describe(team.load(self.root), self.profiles))
        self.assertIn("gpt-6.1-sol (qualifié par Polvito : lecture et vérification "
                      "seulement, jusqu'au 2026-11-09)", shown)
        self.assertIn("- OpenAI: ", shown)  # il ne renomme pas le fournisseur

    def test_it_only_holds_the_roles_its_qualification_proved(self):
        from model_selection import plan_roles

        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=self.profiles)
        plan = plan_roles(pool, self.profiles, task_type="bug_fix", methodology="bug-fix")
        self.assertNotEqual(plan.as_assignment()["writer"], "auto-gpt61")
        # Deux des trois modèles passent par Codex : sous son plafond (3 appels par
        # lancement), l'Arena est refusée avant tout appel, jamais un dépassement.
        from model_selection import SelectionError

        with self.assertRaises(SelectionError) as refused:
            plan_roles(pool, self.profiles, task_type="architecture", methodology="arena")
        self.assertIn("plafond d'appels par lancement", str(refused.exception))
        # Sans plafond : trois modèles distincts, la comparaison indépendante est possible,
        # et le modèle admis n'y tient que ses rôles prouvés.
        uncapped = {key: {**value, "options": {
            **(value.get("options") or {}),
            "quota": {k: v for k, v in ((value.get("options") or {}).get("quota") or {}).items()
                      if k != "max_invocations"}}} for key, value in self.profiles.items()}
        arena = plan_roles(pool, uncapped, task_type="architecture", methodology="arena")
        self.assertIn("auto-gpt61", arena.used)

    def test_an_unconfirmed_served_identity_keeps_it_out_and_says_so(self):
        # Réel (2 nov.) : gpt-6.1-sol admis, mais « source du modèle servi : aucune ».
        held = {**profiles(), "auto-gpt61": admitted(served="unconfirmed")}
        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=held)
        self.assertNotIn("auto-gpt61", pool)
        shown = "\n".join(team.describe(team.load(self.root), held))
        self.assertIn("Hors équipe : gpt-6.1-sol", shown)
        self.assertIn("pas pleinement validé", shown)

    def test_an_unauthorized_provider_never_brings_its_admitted_model(self):
        _, pool = team.save(self.root, ["anthropic", "xai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=self.profiles)
        self.assertNotIn("auto-gpt61", pool)

    def test_a_command_providers_pool_keeps_the_named_only_rule(self):
        from provider_selection import expand_providers

        self.assertNotIn("auto-gpt61", expand_providers(["openai"], self.profiles))

    def test_an_expired_admission_leaves_with_nothing_substituted(self):
        import auto_profiles

        self.assertEqual(auto_profiles.admissible_profiles(self.root), {})
        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=profiles())
        self.assertNotIn("auto-gpt61", pool)


class ModelAdoptionNeedsTheUser(unittest.TestCase):
    """Réel (2 nov.) : Sonnet 5.5 qualifié (lecture, sortie structurée, modèle servi
    confirmé). L'équipe autorise des fournisseurs : sans porte, il y serait entré seul.
    Son ajout est préparé ; l'activer reste le geste confirmé de l'utilisateur."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.profiles = profiles(FABLE_REFUSED)

    def test_a_newly_qualified_model_is_prepared_never_activated(self):
        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=self.profiles)
        self.assertNotIn("claude-sonnet-5-5", pool)
        shown = "\n".join(team.describe(team.load(self.root), self.profiles))
        self.assertIn("En attente de ton adoption : Sonnet 5.5", shown)
        self.assertIn("--adopt claude-sonnet-5-5", shown)

    def test_once_adopted_it_joins_and_makes_a_three_model_arena(self):
        from model_selection import model_identity, plan_roles

        _, pool = team.save(self.root, ["anthropic", "openai"], policy="quality_first",
                            call_cap=None, set_via="test", profiles=self.profiles,
                            adopted=["claude-sonnet-5-5"])
        self.assertIn("claude-sonnet-5-5", pool)
        self.assertEqual(team.load(self.root).adopted, ("claude-sonnet-5-5",))
        arena = plan_roles(pool, self.profiles, task_type="architecture", methodology="arena")
        producers = {model_identity(self.profiles[item]) for item in arena.producers}
        self.assertEqual(len(producers), 2)
        self.assertNotIn(model_identity(self.profiles[arena.judge]), producers)

    def test_only_a_qualified_waiting_model_of_a_team_provider_can_be_adopted(self):
        for adopted, providers in ((["claude-fable-5-1"], ["anthropic", "openai"]),
                                   (["claude-sonnet-5-5"], ["openai", "xai"]),
                                   (["nope"], ["anthropic", "openai"])):
            with self.subTest(adopted=adopted), self.assertRaises(team.TeamError):
                team.save(self.root, providers, policy="quality_first", call_cap=None,
                          set_via="test", profiles=self.profiles, adopted=adopted)
        self.assertIsNone(team.load(self.root))

    def test_a_command_providers_pool_never_brings_it_in(self):
        from provider_selection import expand_providers

        self.assertNotIn("claude-sonnet-5-5", expand_providers(["anthropic"], self.profiles))

    def test_the_users_code_confirms_the_exact_adoption(self):
        from team_approval import change_text

        text = change_text({"action": "set", "providers": ["anthropic", "openai"],
                            "policy": "quality_first", "call_cap": None,
                            "adopted": ["claude-sonnet-5-5"]})
        self.assertIn("Modèles adoptés : claude-sonnet-5-5", text)

class AdoptionProposals(unittest.TestCase):
    def test_only_announced_models_of_team_providers_never_adopted_are_proposed(self):
        def entry(model, provider, status="quarantined", profile_ids=()):
            return {"model": model, "provider": provider, "status": status,
                    "profile_ids": list(profile_ids),
                    "evidence": {"announced": {"listed_in_latest": True}}}

        inventory = {"entries": [
            entry("gpt-6.1-sol", "openai"), entry("gpt-5.6-sol", "openai"),
            entry("gpt-5.6-sol", "openai", status="configured", profile_ids=["codex-default"]),
            entry("grok-5", "xai")]}
        chosen = team.Team(("openai",), "quality_first", None, "", "")
        with mock.patch("model_inventory.load_inventory", return_value=inventory):
            self.assertEqual(team.announced_not_adopted("/runtime", chosen), ["gpt-6.1-sol"])
        self.assertEqual(team.announced_not_adopted(None, chosen), [])


class CandidateAssessment(unittest.TestCase):
    """Un nouveau modèle annoncé : mérite-t-il une évaluation ? Sur faits enregistrés seulement."""

    def entry(self, model, *, status="quarantined", listed=True, visibility="list",
              state="never_attempted", hints=()):
        return {"model": model, "provider": "openai", "status": status,
                "candidate_id": f"openai/x/{model}", "profile_ids": [],
                "qualification_state": state, "hints": list(hints),
                "evidence": {"announced": {"listed_in_latest": listed, "supported_in_api": True,
                                           "visibility": visibility},
                             "qualification": ({"completed_at": "2026-10-10",
                                                "capabilities": {"review": {}, "judge": {}}}
                                               if state == "admissible" else None)}}

    def test_replacement_or_qualification_makes_a_priority_never_an_adoption(self):
        from model_discovery_render import assess_candidates, candidate_lines

        payload = {"entries": [
            self.entry("current", status="configured"),
            self.entry("old", hints=[{"kind": "retirement", "replacement_model": "next"}]),
            self.entry("next"), self.entry("next", state="admissible"),
            self.entry("plain"), self.entry("hidden", visibility="hide"),
            self.entry("gone", listed=False)]}
        verdicts = {item["model"]: item["verdict"] for item in assess_candidates(payload)}
        self.assertEqual(verdicts, {"next": "priority", "plain": "on_request", "old": "on_request",
                                    "hidden": "no", "gone": "no"})
        text = "\n".join(candidate_lines(payload))
        self.assertIn("remplaçant indiqué par le fournisseur pour old", text)
        self.assertIn("qualifié par Polvito en judge, review", text)
        self.assertIn("jamais une adoption", text)
        self.assertNotIn("current", text)
        self.assertEqual(assess_candidates(payload, providers={"anthropic"}), [])


class TeamCommand(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.lines = []

    def tearDown(self):
        self.temporary.cleanup()

    def run_command(self, arguments, *, interactive=False, answers=(), surface=True):
        replies = iter(answers)
        self.delivered = []  # (code, texte) remis à l'utilisateur, jamais à l'agent

        def notifier(code, text):
            if surface:
                self.delivered.append((code, text))
            return surface

        return team.run_team_command(
            [*arguments, "--runtime-root", str(self.root)], profiles_loader=profiles,
            runtime_root_of=lambda value: Path(value), interactive=lambda: interactive,
            read=lambda prompt: next(replies), write=self.lines.append, notifier=notifier)

    def code(self):
        return self.delivered[-1][0]

    def test_without_a_terminal_the_providers_must_be_explicit(self):
        with self.assertRaises(SystemExit):
            self.run_command(["set"])
        self.assertIsNone(team.load(self.root))

    def test_in_a_terminal_only_a_literal_yes_saves_when_no_code_can_be_shown(self):
        self.assertEqual(self.run_command(["set", "--providers", "openai,xai"],
                                          interactive=True, answers=["peut-être"],
                                          surface=False), 3)
        self.assertIsNone(team.load(self.root))
        self.assertEqual(self.run_command(["set", "--providers", "openai,xai", "--priority",
                                           "cost", "--call-cap", "8"],
                                          interactive=True, answers=["oui"], surface=False), 0)
        saved = team.load(self.root)
        self.assertEqual((saved.policy, saved.call_cap), ("cost_first", 8))
        self.assertIn("oui dans un terminal", saved.set_via)

    def test_an_adoption_from_a_host_waits_for_the_users_code(self):
        arguments = ["set", "--providers", "anthropic,openai", "--adopt", "claude-sonnet-5-5"]
        self.assertEqual(self.run_command(arguments), 3)  # hors terminal : proposition
        self.assertIsNone(team.load(self.root))
        self.assertIn("Modèles adoptés : claude-sonnet-5-5", self.delivered[-1][1])
        self.assertEqual(self.run_command(["approve", self.code()]), 0)
        self.assertEqual(team.load(self.root).adopted, ("claude-sonnet-5-5",))

    def test_an_unqualified_adoption_is_refused_before_any_confirmation(self):
        self.assertEqual(self.run_command(["set", "--providers", "anthropic,openai",
                                           "--adopt", "claude-fable-5-1"],
                                          interactive=True, answers=["oui"]), 3)
        self.assertEqual(self.delivered, [])
        self.assertIsNone(team.load(self.root))

    def test_in_a_terminal_a_typed_yes_is_not_enough_when_a_code_is_shown(self):
        # Un agent dans un pseudo-terminal peut taper « oui », pas lire la fenêtre d'alerte.
        self.assertEqual(self.run_command(["set", "--providers", "openai"], interactive=True,
                                          answers=["oui"]), 3)
        self.assertIsNone(team.load(self.root))
        self.run_command(["set", "--providers", "openai"], interactive=True,
                         answers=iter(lambda: self.code(), None))
        self.assertEqual(team.load(self.root).set_via, "code confirmé dans un terminal")

    def test_a_host_request_is_only_a_proposal_until_the_users_code(self):
        self.assertEqual(self.run_command(["set", "--providers", "openai,xai", "--priority",
                                           "balanced"]), 3)
        self.assertIsNone(team.load(self.root))
        code, shown = self.delivered[-1]
        self.assertIn("openai, xai", shown)  # le changement en entier, avec le code
        self.assertNotIn(code, "\n".join(self.lines))  # jamais montré à l'agent
        self.assertIn("NON modifiée", self.lines[-1])
        self.assertEqual(self.run_command(["approve", "000000"]), 3)
        self.assertIsNone(team.load(self.root))
        self.assertEqual(self.run_command(["approve", code]), 0)
        saved = team.load(self.root)
        self.assertEqual((saved.providers, saved.policy), (("openai", "xai"), "balanced"))
        self.assertIn("code de l'utilisateur", saved.set_via)
        self.assertEqual(self.run_command(["approve", code]), 3)  # usage unique

    def test_a_host_cannot_approve_by_guessing_or_after_expiry(self):
        import team_approval

        self.run_command(["set", "--providers", "openai"])
        for _ in range(team_approval.MAX_WRONG_CODES):
            self.run_command(["approve", "zzzzzz"])
        self.assertIsNone(team_approval.pending(self.root))  # proposition annulée
        self.run_command(["set", "--providers", "openai"])
        applied, message = team_approval.approve(
            self.root, self.code(), profiles=profiles(),
            clock=lambda: 10 ** 12)
        self.assertFalse(applied)
        self.assertIn("expiré", message)
        self.assertIsNone(team.load(self.root))

    def test_a_pending_change_edited_after_the_code_was_shown_is_refused(self):
        import json as json_module
        import team_approval

        self.run_command(["set", "--providers", "openai"])
        pending_path = self.root / team_approval.PENDING_FILE
        entry = json_module.loads(pending_path.read_text())
        self.assertNotIn(self.code(), pending_path.read_text())  # seule l'empreinte salée
        entry["change"]["providers"] = ["openai", "xai"]  # élargie par l'agent
        pending_path.write_text(json_module.dumps(entry))
        self.assertEqual(self.run_command(["approve", self.code()]), 3)
        self.assertIsNone(team.load(self.root))

    def test_a_decision_taken_in_the_terminal_supersedes_a_pending_host_proposal(self):
        import team_approval

        self.run_command(["set", "--providers", "openai,xai"])
        stale = self.code()
        self.run_command(["set", "--providers", "openai"], interactive=True, answers=["oui"],
                         surface=False)
        self.assertIsNone(team_approval.pending(self.root, include_expired=True))
        self.assertEqual(self.run_command(["approve", stale]), 3)
        self.assertEqual(team.load(self.root).providers, ("openai",))

    def test_an_expired_proposal_is_no_longer_shown_as_pending(self):
        import team_approval

        self.run_command(["set", "--providers", "openai"])
        self.assertIsNotNone(team_approval.pending(self.root))
        self.assertIsNone(team_approval.pending(self.root, clock=lambda: 10 ** 12))

    def test_without_a_code_surface_a_host_cannot_change_the_team_at_all(self):
        self.assertEqual(self.run_command(["set", "--providers", "openai"], surface=False), 3)
        self.assertIsNone(team_approval_pending(self.root))
        self.assertIsNone(team.load(self.root))

    def test_withdrawing_the_team_from_a_host_also_needs_the_code_and_is_recorded(self):
        team.save(self.root, ["openai"], policy="quality_first", call_cap=None,
                  set_via="essai", profiles=profiles())
        self.assertEqual(self.run_command(["clear"]), 3)
        self.assertIsNotNone(team.load(self.root))
        self.run_command(["approve", self.code()])
        self.assertIsNone(team.load(self.root))
        self.lines.clear()
        self.run_command(["show", "--history"])
        self.assertIn("remplacé par code de l'utilisateur", "\n".join(self.lines))

    def test_show_says_what_the_team_does_not_authorize(self):
        team.save(self.root, ["openai", "xai"], policy="quality_first", call_cap=None,
                  set_via="essai", profiles=profiles())
        self.lines.clear()
        self.run_command(["show"])
        text = "\n".join(self.lines)
        self.assertIn("openai, xai", text)
        self.assertIn("n'autorise ni écriture, ni commit, ni publication", text)


class TeamAsDefaultPool(unittest.TestCase):
    """Sans --models ni --providers, toute commande lit l'équipe ; sinon le choix explicite prime."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def parse(self, arguments):
        parser = argparse.ArgumentParser()
        potato._add_pool_arguments(parser, "aide")
        with potato._command_runtime(self.root):
            return parser.parse_args(arguments).models

    def test_no_team_leaves_the_pool_absent_as_before(self):
        self.assertIsNone(self.parse([]))

    def test_the_team_is_the_default_pool_with_its_origin(self):
        team.save(self.root, ["openai", "xai"], policy="quality_first", call_cap=None,
                  set_via="test", profiles=profiles())
        models = self.parse([])
        self.assertEqual(getattr(models, "source", None), "team_config")
        self.assertEqual(set(models.split(",")), {"codex-default", "grok-default"})

    def test_explicit_models_and_providers_win_without_touching_the_team(self):
        team.save(self.root, ["openai", "xai"], policy="quality_first", call_cap=None,
                  set_via="test", profiles=profiles())
        self.assertEqual(self.parse(["--models", "claude-default,codex-default"]),
                         "claude-default,codex-default")
        with mock.patch("builtins.print"):
            chosen = self.parse(["--providers", "anthropic,openai"])
        self.assertEqual(chosen.source, "providers_explicit")
        self.assertEqual(team.load(self.root).providers, ("openai", "xai"))

    def test_an_unusable_team_stops_the_command_instead_of_running_single_model(self):
        team.path(self.root).write_text("{broken")
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self.parse([])
        # Un choix explicite reste possible : l'équipe n'est alors pas lue.
        self.assertEqual(self.parse(["--models", "codex-default"]), "codex-default")

    def test_the_team_priority_drives_the_selection_policy(self):
        team.save(self.root, ["openai", "xai"], policy="cost_first", call_cap=None,
                  set_via="test", profiles=profiles())
        with potato._command_runtime(self.root):
            policy, _constraints = potato._selection_settings()
        self.assertEqual(policy, "cost_first")


class TeamInConversation(unittest.TestCase):
    """La conversation reprend l'équipe sans redemander le pool, et garde un choix explicite."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root, self.repo = base / "runtime", base / "repo"
        self.repo.mkdir()
        for command in (["init", "-q"], ["config", "user.email", "t@t"],
                        ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True)
        (self.repo / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], check=True)
        self.scope = potato._command_runtime(self.root)
        self.scope.__enter__()

    def tearDown(self):
        self.scope.__exit__(None, None, None)
        self.temporary.cleanup()

    def open(self, **named):
        session = PotatoSession(
            self.repo, self.root, out=lambda line: None, read=lambda prompt: "",
            model_notices=lambda root: [], auto_qualification=lambda root: [],
            auto_announcements=lambda root: [], setup_notices=lambda repo, root: [], **named)
        session.store.close()
        return session

    def save(self, providers):
        team.save(self.root, providers, policy="quality_first", call_cap=None,
                  set_via="test", profiles=profiles())

    def test_a_new_conversation_uses_the_team(self):
        self.save(["openai", "xai"])
        session = self.open(new=True)
        self.assertEqual(set(session.session.pool), {"codex-default", "grok-default"})
        self.assertEqual(session.session.pool_source, "team_config")

    def test_a_resumed_conversation_follows_a_changed_team(self):
        self.save(["openai", "xai"])
        first = self.open(new=True)
        self.save(["anthropic", "openai"])
        resumed = self.open()
        self.assertEqual(resumed.session.id, first.session.id)
        self.assertIn("claude-default", resumed.session.pool)
        self.assertNotIn("grok-default", resumed.session.pool)

    def test_a_pool_chosen_for_the_conversation_is_never_replaced_by_the_team(self):
        self.save(["openai", "xai"])
        first = self.open(new=True, models="claude-default,codex-default")
        resumed = self.open()
        self.assertEqual(resumed.session.id, first.session.id)
        self.assertEqual(resumed.session.pool, ("claude-default", "codex-default"))
        self.assertEqual(resumed.session.pool_source, "models_explicit")

    def test_a_withdrawn_team_takes_its_pool_away_from_the_conversation(self):
        self.save(["openai", "xai"])
        first = self.open(new=True)
        team.clear(self.root)
        resumed = self.open()
        self.assertEqual(resumed.session.id, first.session.id)
        self.assertEqual(resumed.session.pool, ())

    def test_without_team_nothing_is_chosen(self):
        self.assertEqual(self.open(new=True).session.pool, ())

    def test_the_host_channel_needs_models_only_without_a_team(self):
        import session_channel

        self.assertTrue(session_channel._no_team(self.root))
        self.save(["openai", "xai"])
        self.assertFalse(session_channel._no_team(self.root))


class TeamFromHostTools(unittest.TestCase):
    """Outils MCP (Codex, Cursor) : sans pool donné, l'équipe ; sans équipe, refus habituel."""

    def setUp(self):
        import integrations

        self.integrations = integrations
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root, self.repo = base / "runtime", base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.spawned = []
        self.profiles = [{"id": item, "qualified": True}
                         for item in ("codex-default", "grok-default", "claude-default")]

    def tearDown(self):
        self.temporary.cleanup()

    def launch(self):
        class Process:
            pid = 999999999

        return self.integrations.launch(
            self.root, interface="codex", methodology="how", request="explique",
            workspace=str(self.repo), models=[], budget=6, profiles=self.profiles,
            spawn=lambda argv, log: self.spawned.append(argv) or Process())

    def test_without_team_an_omitted_pool_is_refused(self):
        with self.assertRaises(self.integrations.IntegrationRefused):
            self.launch()
        self.assertEqual(self.spawned, [])

    def test_with_a_team_the_omitted_pool_is_the_team(self):
        team.save(self.root, ["openai", "xai"], policy="quality_first", call_cap=None,
                  set_via="test", profiles=profiles())
        result = self.launch()
        record = json.loads(Path(self.integrations._record_path(
            self.root, result["run_id"])).read_text())
        self.assertEqual(set(record["models"]), {"codex-default", "grok-default"})


class Provenance(unittest.TestCase):
    def test_models_and_potato_are_named_and_the_host_is_excluded(self):
        line = session_synthesis.provenance_line({
            "author": {"profile": "codex-default", "model": "gpt-5.6-sol", "confirmed": False},
            "verifier": {"profile": "claude-default", "model": "claude-opus-5-5",
                         "confirmed": True}})
        self.assertIn("rédigé par gpt-5.6-sol (codex-default, modèle servi non confirmé)", line)
        self.assertIn("vérifié par claude-opus-5-5 (claude-default, modèle servi confirmé)",
                      line)
        self.assertIn("ne viennent de l'agent hôte", line)

    def test_no_origin_no_line(self):
        self.assertIsNone(session_synthesis.provenance_line({}))


if __name__ == "__main__":
    unittest.main()
