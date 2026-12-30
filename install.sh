#!/usr/bin/env bash
# Installe Fila pour l'utilisateur courant, sans sudo.
#   ./install.sh               application, icône et lanceur
#   ./install.sh --raccourcis  et raccourcis GNOME : Alt+Espace (Spotlight), Super+E (Finder)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP="$HOME/.local/lib/fila"
BIN="$HOME/.local/bin/fila"
DESKTOP="$DATA/applications/org.kali.Fila.desktop"

install -d "$APP" "$(dirname "$BIN")" "$DATA/applications"
rm -f "$APP"/*.py  # modules d'une version précédente
install -m 644 "$SRC"/*.py "$SRC/style.css" "$APP/"
(cd "$SRC" && find icons -name '*.svg' -exec install -D -m 644 {} "$APP/{}" \;)
install -D -m 644 "$SRC/icons/hicolor/scalable/apps/org.kali.Fila.svg" \
    "$DATA/icons/hicolor/scalable/apps/org.kali.Fila.svg"

printf '#!/bin/sh\nexec python3 "%s/main.py" "$@"\n' "$APP" > "$BIN"
chmod 755 "$BIN"
# Chemin complet : ~/.local/bin n'est pas toujours dans le PATH de la session
sed "s|^Exec=fila|Exec=$BIN|" "$SRC/fila.desktop" > "$DESKTOP"
chmod 644 "$DESKTOP"
rm -f "$DATA/applications/kali-macos-suite.desktop"  # lanceur de l'ancien nom
update-desktop-database "$DATA/applications" 2>/dev/null || true
echo "Fila est installé : $BIN"

if [ "${1:-}" = "--raccourcis" ]; then
    python3 - "$BIN" <<'PY'
import sys
from gi.repository import Gio

BASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
MEDIA = "org.gnome.settings-daemon.plugins.media-keys"
if Gio.SettingsSchemaSource.get_default().lookup(MEDIA, True) is None:
    sys.exit("Raccourcis non configurés : cette session n'est pas GNOME.")

media = Gio.Settings.new(MEDIA)
paths = media.get_strv("custom-keybindings")
for slug, name, keys, option in (
    ("fila-spotlight", "Fila : Spotlight", "<Alt>space", "--spotlight"),
    ("fila-finder", "Fila : Finder", "<Super>e", "--finder"),
):
    path = f"{BASE}{slug}/"
    entry = Gio.Settings.new_with_path(f"{MEDIA}.custom-keybinding", path)
    entry.set_string("name", name)
    entry.set_string("command", f"{sys.argv[1]} {option}")
    entry.set_string("binding", keys)
    if path not in paths:
        paths.append(path)
media.set_strv("custom-keybindings", paths)

# GNOME réserve Alt+Espace au menu de la fenêtre
wm = Gio.Settings.new("org.gnome.desktop.wm.keybindings")
menu = wm.get_strv("activate-window-menu")
if "<Alt>space" in menu:
    wm.set_strv("activate-window-menu", [k for k in menu if k != "<Alt>space"])
Gio.Settings.sync()
print("Raccourcis : Alt+Espace (Spotlight), Super+E (Finder)")
PY
fi
