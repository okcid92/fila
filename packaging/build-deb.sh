#!/usr/bin/env bash
# Usage : packaging/build-deb.sh [version]   ->  dist/kali-macos-suite_<version>_all.deb
set -euo pipefail

VERSION="${1:-0.0.0}"
NAME="kali-macos-suite"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT"
[ -f "$SRC/main.py" ] || SRC="$ROOT/$NAME"
[ -f "$SRC/main.py" ] || { echo "main.py introuvable" >&2; exit 1; }

PKG="$(mktemp -d)"
trap 'rm -rf "$PKG"' EXIT
chmod 755 "$PKG"
APP="$PKG/usr/share/$NAME"
install -d "$APP" "$PKG/DEBIAN" "$PKG/usr/bin" "$PKG/usr/share/applications" "$ROOT/dist"
install -m 644 "$SRC"/*.py "$SRC/style.css" "$APP/"
(cd "$SRC" && find icons -name '*.svg' -exec install -D -m 644 {} "$APP/{}" \;)

cat > "$PKG/usr/bin/$NAME" <<SH
#!/bin/sh
exec python3 /usr/share/$NAME/main.py "\$@"
SH
chmod 755 "$PKG/usr/bin/$NAME"

desktop() { # fichier, nom, option, icône
    local target="$PKG/usr/share/applications/$1.desktop"
    cat > "$target" <<DESK
[Desktop Entry]
Type=Application
Name=$2
Exec=$NAME $3
Icon=$4
Terminal=false
Categories=Utility;GTK;
DESK
    chmod 644 "$target"
}
desktop "$NAME-finder" "Finder" "--finder" "system-file-manager"
desktop "$NAME-spotlight" "Spotlight" "--spotlight" "system-search"

cat > "$PKG/DEBIAN/control" <<CTL
Package: $NAME
Version: $VERSION
Section: utils
Priority: optional
Architecture: all
Depends: python3, python3-gi, gir1.2-gtk-4.0
Recommends: python3-send2trash, poppler-utils, git, gvfs-backends, gvfs-fuse, rclone, fuse3, python3-xlib
Suggests: ffmpeg
Maintainer: Dicko Alou <noreply@users.noreply.github.com>
Description: Finder et Spotlight facon macOS pour Kali Linux
CTL

dpkg-deb --build --root-owner-group "$PKG" "$ROOT/dist/${NAME}_${VERSION}_all.deb"
