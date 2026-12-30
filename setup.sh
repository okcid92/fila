#!/usr/bin/env bash
set -euo pipefail

# Script d'installation des dépendances pour Kali Linux / Debian (Xfce)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== Installation des dépendances pour Kali macOS Suite ==="

if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y python3 python3-gi gir1.2-gtk-4.0 python3-send2trash python3-pytest poppler-utils \
        git gvfs-backends gvfs-fuse rclone fuse3 python3-xlib
else
    echo "apt-get introuvable. Installation de Send2Trash via pip..."
    python3 -m pip install --user -r "${SCRIPT_DIR}/requirements.txt"
fi

echo ""
echo "Installation du lanceur .desktop utilisateur..."
APPS_DIR="${HOME}/.local/share/applications"
mkdir -p "${APPS_DIR}"
sed "s|/home/okcid/Documents/kali-deb/kali-macos-suite|${SCRIPT_DIR}|g" \
    "${SCRIPT_DIR}/kali-macos-suite.desktop" > "${APPS_DIR}/kali-macos-suite.desktop"

echo ""
echo "Vérification de l'environnement Python/GTK4..."
python3 - <<'PY'
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import GLib, Gtk
print(f"GTK4 : {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}")
print(f"GLib : {GLib.MAJOR_VERSION}.{GLib.MINOR_VERSION}.{GLib.MICRO_VERSION}")
print(f"PyGObject : {gi.__version__}")
try:
    import send2trash
    print("send2trash : OK")
except ImportError:
    print("send2trash : absent (fallback Gio.File.trash() actif)")
PY

echo ""
echo "Installation terminée ! Lancez l'application avec :"
echo "  python3 ${SCRIPT_DIR}/main.py"
