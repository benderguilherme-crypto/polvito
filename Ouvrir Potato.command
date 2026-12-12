#!/bin/zsh
# Ouvre la démonstration privée dans l’espace Potato d’ORCA, sans installation.
set -eu
cd -- "${0:A:h}"
exec python3 chat_server.py --background --open-orca
