#!/usr/bin/env bash
# Linux counterpart of Enregistrer_une_partie.bat: same window, same
# features (record, test the pad, preview, robot controller over USB).
# First time: creates a .venv next to this file with pygame-ce,
# imageio-ffmpeg and pyserial. Then: opens the window.
#   ./Enregistrer_une_partie.sh      (or: bash Enregistrer_une_partie.sh)
cd "$(dirname "$(readlink -f "$0")")" || exit 1
VPY=.venv/bin/python
CHECK="import pygame._sdl2.controller, imageio_ffmpeg, serial, tkinter"

pause() { [ -t 0 ] && read -rp "Appuyez sur Entrée pour fermer..." _; }

fail() {
    echo
    echo "$1"
    pause
    exit 1
}

# What the system must provide (apt cannot be run without asking).
command -v python3 >/dev/null ||
    fail "Python 3 manque : sudo apt install python3 python3-venv python3-tk"
python3 -c "import tkinter" 2>/dev/null ||
    fail "Tkinter manque (la fenêtre) : sudo apt install python3-tk"
python3 -c "import ensurepip, venv" 2>/dev/null ||
    fail "venv manque : sudo apt install python3-venv"

# Already set up and working: open the window.
if [ -x "$VPY" ] && ! "$VPY" -c "$CHECK" 2>/dev/null; then
    echo "L'installation précédente est incomplète : on recommence."
    rm -rf .venv
fi

if [ ! -x "$VPY" ]; then
    echo "Première utilisation : préparation, environ une minute..."
    # --system-site-packages: tkinter comes from the system (python3-tk).
    python3 -m venv --system-site-packages .venv &&
    "$VPY" -m pip install --disable-pip-version-check -q --upgrade pip &&
    "$VPY" -m pip install --disable-pip-version-check -q --only-binary=:all: \
        pygame-ce imageio-ffmpeg pyserial &&
    "$VPY" -c "$CHECK" || {
        rm -rf .venv
        fail "L'installation a échoué. Vérifiez la connexion internet, puis relancez."
    }
fi

# Same checks as the README's "Permissions (Linux)": warn, do not block.
groups | grep -qw dialout ||
    echo "Note : pour la manette robot, ajoutez-vous au groupe dialout (sudo usermod -aG dialout \$USER, puis reconnectez-vous)."

echo "La fenêtre d'enregistrement s'ouvre."
"$VPY" record_game_gui.pyw || {
    echo
    echo "La fenêtre s'est fermée sur une erreur : le détail est ci-dessus"
    echo "et dans le fichier erreur.txt."
    pause
    exit 1
}
