#!/usr/bin/env bash
set -euo pipefail

# Script d'installation des dépendances pour Kali Linux / Debian (Xfce)
echo "=== Installation des dépendances pour Kali macOS Suite ==="

if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y python3 python3-gi gir1.2-gtk-4.0 python3-send2trash
else
    echo "apt-get introuvable. Installation de Send2Trash via pip..."
    python3 -m pip install --user -r requirements.txt
fi

echo ""
echo "Vérification de l'environnement Python/GTK4..."
python3 - <<'PY'
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk
print(f"GTK4 OK : {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}")
try:
    import send2trash
    print("send2trash OK")
except ImportError:
    print("send2trash absent (le fallback Gio.File.trash() sera utilisé)")
PY

echo ""
echo "Installation terminée ! Lancez l'application avec :"
echo "  python3 main.py"
