"""Ouverture contrôlée de Potato dans le vrai navigateur ORCA, sans modèle réel."""
import argparse
import json
import subprocess
import base64
import time
from pathlib import Path


def orca(*arguments):
    done = subprocess.run(["orca", *arguments, "--json"], capture_output=True, text=True, timeout=30)
    data = json.loads(done.stdout)
    if not data.get("ok"):
        raise RuntimeError(data.get("error", {}).get("code", "orca_error"))
    return data["result"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--page")
    parser.add_argument("--exercise", action="store_true")
    parser.add_argument("--responsive", action="store_true")
    args = parser.parse_args()
    url = (args.runtime_root / "ouvrir.txt").read_text().strip()
    if not url.startswith("http://127.0.0.1:"):
        raise ValueError("Seule une démonstration locale est autorisée")
    if args.page:
        page = args.page
    else:
        result = orca("tab", "create", "--url", url, "--worktree",
                      "path:" + str(Path(__file__).resolve().parent.parent))
        page = result["browserPageId"]
    print("Page ORCA :", page)
    orca("tab", "switch", "--page", page, "--focus")
    def snapshot():
        return orca("snapshot", "--page", page)
    def reference(name, role):
        values = snapshot()["refs"]
        return next(key for key, item in values.items() if item.get("name") == name and item.get("role") == role)
    def click(name, role="button"):
        orca("click", "--page", page, "--element", reference(name, role))
    def capture(name):
        result = orca("screenshot", "--page", page)
        raw = result["data"].split(",", 1)[-1]
        output = args.runtime_root / name
        output.write_bytes(base64.b64decode(raw))
        print("Capture :", output)
    def evaluate(expression):
        return orca("eval", "--page", page, "--expression", expression)
    capture("orca-accueil.png")
    if args.exercise:
        # Les actions passent par les vrais champs et boutons du navigateur ORCA.
        assert "Démonstration sans frais" in snapshot()["snapshot"]
        for number in range(2, 7):
            orca("uncheck", "--page", page, "--element",
                 reference(f"Simulateur {number} Exécutant simulé", "checkbox"))
        orca("check", "--page", page, "--element", reference("Simulateur 1 Exécutant simulé", "checkbox"))
        orca("fill", "--page", page, "--element", reference("Votre message à Potato", "textbox"),
             "--value", "Analyse mon projet et trouve les problèmes importants.")
        click("Envoyer le message")
        time.sleep(0.5)
        assert "Aucun modèle n’a été appelé" in snapshot()["snapshot"]
        print("PASS : un seul modèle sélectionnable, blocage explicite de l’auto-vérification.")
        for number in range(2, 6):
            orca("check", "--page", page, "--element",
                 reference(f"Simulateur {number} Exécutant simulé", "checkbox"))
        orca("fill", "--page", page, "--element", reference("Votre message à Potato", "textbox"),
             "--value", "Analyse mon projet et trouve les problèmes importants.")
        click("Envoyer le message")
        time.sleep(0.8)
        assert "Votre accord avant de commencer" in snapshot()["snapshot"]
        capture("orca-consentement.png")
        click("J’autorise la lecture de ces fichiers locaux, y compris les modifications non commitées, dans une copie isolée.", "checkbox")
        click("Lancer l’analyse")
        observations = []
        for _ in range(35):
            time.sleep(0.25)
            text = snapshot()["snapshot"]
            observations.append(text)
            if "Exécution observée" in text and not (args.runtime_root / "orca-progression.png").exists():
                capture("orca-progression.png")
            if "Parcours terminé" in text:
                break
            if "Exécution bloquée" in text:
                raise AssertionError(text)
        assert any("Exécution observée" in text for text in observations), "Aucune progression observée"
        assert "Parcours terminé" in text, "Parcours non terminé"
        assert "Un panier vide provoque une division par zéro" in text
        assert "receipt.py:4" in text
        assert "Aucune validation par une IA réelle" in text
        assert "authorized_source_context" not in text
        capture("orca-resultat.png")
        (args.runtime_root / "orca-dialogue.txt").write_text(text, encoding="utf-8")
        print("PASS : cinq modèles sélectionnés, consentement, progression réelle, résultat sourcé et limite de simulation visibles dans ORCA.")
    else:
        print("Interface lisible :", "Potato" in snapshot()["snapshot"])
    if args.responsive:
        print("Dimensions initiales :", evaluate("JSON.stringify({width:innerWidth,height:innerHeight,overflow:document.documentElement.scrollWidth>innerWidth})"))
        print("Émulation :", orca("set", "device", "--page", page, "--name", "iPhone 12"))
        time.sleep(1)
        print("Dimensions étroites :", evaluate("JSON.stringify({width:innerWidth,height:innerHeight,overflow:document.documentElement.scrollWidth>innerWidth})"))
        evaluate("document.getElementById('scroll').scrollTop=document.getElementById('scroll').scrollHeight")
        time.sleep(0.5)
        capture("orca-mobile.png")
        click("Afficher ou masquer les modèles")
        capture("orca-mobile-modeles.png")
        click("Afficher ou masquer les modèles")
        # ORCA n’expose pas de profil Desktop Chrome dans cette version.
        # Un nouvel onglet local retrouve la taille normale ; seul notre onglet de test est fermé.
        mobile_page = page
        page = orca("tab", "create", "--url", url, "--worktree",
                    "path:" + str(Path(__file__).resolve().parent.parent))["browserPageId"]
        orca("tab", "switch", "--page", page, "--focus")
        time.sleep(1)
        orca("tab", "close", "--page", mobile_page)
        print("Page restaurée :", page)
        evaluate("document.getElementById('scroll').scrollTop=document.getElementById('scroll').scrollHeight")
        time.sleep(0.5)
        capture("orca-resultat-complet.png")


if __name__ == "__main__":
    main()
