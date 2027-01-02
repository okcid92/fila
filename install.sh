#!/usr/bin/env bash
# Installe Fila pour l'utilisateur courant, sans sudo.
#   ./install.sh               application, icône et lanceur
#   ./install.sh --raccourcis  et raccourcis GNOME : Alt+Espace (Spotlight), Super+E (Finder),
#                              avec Fila prêt en arrière-plan dès l'ouverture de session
#   ./install.sh --par-defaut  et gestionnaire de fichiers par défaut
set -euo pipefail

SHORTCUTS=0
DEFAULT=0
for arg in "$@"; do
    case "$arg" in
        --raccourcis) SHORTCUTS=1 ;;
        --par-defaut) DEFAULT=1 ;;
        *) echo "Option inconnue : $arg" >&2; exit 2 ;;
    esac
done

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

sed "s|@APP@|$APP|" "$SRC/fila.sh" > "$BIN"
chmod 755 "$BIN"
# Chemin complet : ~/.local/bin n'est pas toujours dans le PATH de la session
sed "s|^Exec=fila|Exec=$BIN|" "$SRC/fila.desktop" > "$DESKTOP"
chmod 644 "$DESKTOP"
rm -f "$DATA/applications/kali-macos-suite.desktop"  # lanceur de l'ancien nom
update-desktop-database "$DATA/applications" 2>/dev/null || true
# Un ancien cache d'icônes masquerait la nouvelle icône
if [ -f "$DATA/icons/hicolor/icon-theme.cache" ]; then
    gtk-update-icon-cache -f -t -q "$DATA/icons/hicolor" 2>/dev/null || touch "$DATA/icons/hicolor"
fi
# Service d'indexation, relancé à chaque ouverture de session
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
install -d "$UNITS"
sed "s|/usr/share/fila/|$APP/|" "$SRC/fila-indexer.service" > "$UNITS/fila-indexer.service"
if systemctl --user daemon-reload 2>/dev/null; then
    systemctl --user enable -q fila-indexer.service
    systemctl --user restart fila-indexer.service
    echo "Indexation lancée (état : python3 $APP/file_indexer.py --status)"
fi
echo "Fila est installé : $BIN"

if [ "$DEFAULT" = 1 ]; then
    gio mime inode/directory org.kali.Fila.desktop >/dev/null
    # « Afficher dans le dossier » des autres applications
    install -d "$DATA/dbus-1/services"
    printf '[D-BUS Service]\nName=org.freedesktop.FileManager1\nExec=%s --service\n' "$BIN" \
        > "$DATA/dbus-1/services/org.freedesktop.FileManager1.service"
    gdbus call --session -d org.freedesktop.DBus -o /org/freedesktop/DBus \
        -m org.freedesktop.DBus.ReloadConfig >/dev/null 2>&1 || true
    echo "Fila est le gestionnaire de fichiers par défaut"
fi

if [ "$SHORTCUTS" = 1 ]; then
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
    # Sans cela, le premier appui après l'ouverture de session charge toute l'application
    AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
    install -d "$AUTOSTART"
    printf '[Desktop Entry]\nType=Application\nName=Fila\nIcon=org.kali.Fila\nExec=%s --background\nNoDisplay=true\n' "$BIN" \
        > "$AUTOSTART/org.kali.Fila.desktop"
fi
