#!/bin/zsh
# Ouvre Polvito dans ORCA, sans installation. Même service que « Ouvrir Potato.command »,
# conservé pour la compatibilité.
set -eu
cd -- "${0:A:h}"
exec python3 chat_server.py --background --open-orca
