"""Isolement des tests : aucun test ne lit ni n'écrit l'environnement de l'utilisateur.

Importé EN PREMIER par chaque module de test (``import tests.hermetic_runtime``),
avant tout module du produit : certains figent `Path.home()` à leur import. Cela
vaut pour la suite complète comme pour un module ou un test lancé seul, quel que
soit l'ordre de chargement ; `tests/test_hermetic_runtime.py` le vérifie.

Effets, une seule fois par processus :
- ``HOME`` devient un dossier jetable, créé sous le vrai répertoire personnel
  (donc sous `/Users` sur macOS, là où le confinement de vérification refuse
  tout : les tests de confinement gardent leur sens) et effacé à la sortie ;
- ``POTATO_RUNTIME_ROOT`` pointe vers un runtime Potato vide dans ce dossier :
  ni approbations, ni mémoires, ni bases, ni disponibilités de la machine ;
- les identifiants hérités du shell sont retirés (fournisseurs d'IA, jetons,
  clés, mots de passe, agent SSH) : aucun test ne peut s'authentifier auprès
  d'un vrai service ;
- les sous-processus lancés par les tests héritent de tout cela.
"""

import atexit
import os
import pwd
import shutil
import tempfile
from pathlib import Path

# Variables qui porteraient un identifiant ou un réglage personnel de fournisseur.
_SCRUBBED_PREFIXES = (
    "ANTHROPIC_", "OPENAI_", "XAI_", "GROK_", "CURSOR_", "GEMINI_", "GOOGLE_API",
    "AZURE_OPENAI", "OPENROUTER_", "MISTRAL_", "POTATO_",
)
_SCRUBBED_NAMES = (
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "LIMA_HOME",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "SSH_AUTH_SOCK",
)
# Toute variable au nom d'identifiant, quel que soit le service.
_SCRUBBED_SUFFIXES = (
    "_API_KEY", "_APIKEY", "_TOKEN", "_SECRET", "_SECRET_KEY", "_PASSWORD",
    "_ACCESS_KEY", "_ACCESS_KEY_ID", "_CREDENTIALS",
)


def scrubbed(name: str) -> bool:
    return (name.startswith(_SCRUBBED_PREFIXES) or name in _SCRUBBED_NAMES
            or name.upper().endswith(_SCRUBBED_SUFFIXES))


def _real_home() -> Path:
    # Le compte, pas la variable : un HOME déjà détourné ne déplace pas la base.
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


PREFIX = ".potato-tests-home-"


def _inherited() -> Path | None:
    """HOME jetable déjà installé par le processus parent (multiprocessing, sous-processus)."""
    current = Path(os.path.realpath(os.environ.get("HOME") or "/"))
    real = Path(os.path.realpath(_real_home()))
    if current.name.startswith(PREFIX) and current.parent == real and current.is_dir():
        return current
    return None


def _install() -> Path:
    # Un processus enfant réutilise le dossier de son parent, qui seul l'efface :
    # un enfant terminé sans `atexit` (os._exit) ne laisse ainsi aucun dossier.
    base = _inherited()
    if base is None:
        base = Path(os.path.realpath(tempfile.mkdtemp(prefix=PREFIX, dir=_real_home())))
        atexit.register(shutil.rmtree, base, True)
    for name in list(os.environ):
        if scrubbed(name):
            del os.environ[name]
    os.environ["HOME"] = str(base)
    os.environ["POTATO_RUNTIME_ROOT"] = str(base / ".potato-runtime")
    return base


HOME = _install()
RUNTIME_ROOT = HOME / ".potato-runtime"
# Vrai dossier personnel, pour LOCALISER des programmes installés (Python d'uv,
# helper de Cursor…) que des tests d'intégration exercent sans modèle. Jamais
# pour lire une donnée, une configuration, une mémoire ou un identifiant.
INSTALLED_PROGRAMS_HOME = Path(os.path.realpath(_real_home()))
