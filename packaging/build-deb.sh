#!/usr/bin/env bash
# Usage : packaging/build-deb.sh [version]   ->  dist/fila_<version>_all.deb
set -euo pipefail

VERSION="${1:-0.0.0}"
NAME="fila"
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

install -m 644 "$SRC/fila.desktop" "$PKG/usr/share/applications/org.kali.Fila.desktop"
install -D -m 644 "$SRC/icons/hicolor/scalable/apps/org.kali.Fila.svg" \
    "$PKG/usr/share/icons/hicolor/scalable/apps/org.kali.Fila.svg"

# Service d'indexation, actif pour chaque utilisateur dès l'ouverture de session
UNITS="$PKG/usr/lib/systemd/user"
install -D -m 644 "$SRC/fila-indexer.service" "$UNITS/fila-indexer.service"
install -d "$UNITS/default.target.wants"
ln -s ../fila-indexer.service "$UNITS/default.target.wants/fila-indexer.service"

cat > "$PKG/DEBIAN/control" <<CTL
Package: $NAME
Version: $VERSION
Section: utils
Priority: optional
Architecture: all
Depends: python3, python3-gi, gir1.2-gtk-4.0
Recommends: python3-send2trash, poppler-utils, git, gvfs-backends, gvfs-fuse, rclone, fuse3, python3-xlib
Suggests: ffmpeg
Conflicts: kali-macos-suite
Replaces: kali-macos-suite
Provides: kali-macos-suite
Maintainer: Dicko Alou <noreply@users.noreply.github.com>
Description: Fila, Finder et Spotlight facon macOS pour Kali Linux
CTL

dpkg-deb --build --root-owner-group "$PKG" "$ROOT/dist/${NAME}_${VERSION}_all.deb"
