"""
file_tags.py — Tags de couleur façon macOS, sans dépendance GTK.

Les tags sont écrits dans l'attribut étendu standard `user.xdg.tags` : ils suivent
donc le fichier quand il est renommé ou déplacé, et d'autres applications les lisent.
`TagIndex` mémorise seulement les chemins déjà vus, pour lister un tag sans
parcourir le disque ; l'attribut du fichier fait toujours foi.
"""

from __future__ import annotations

import errno
import json
import os
import re
from pathlib import Path
from typing import Iterable, Optional

XATTR_NAME = "user.xdg.tags"
INDEX_PATH = Path.home() / ".config" / "kali-macos-suite" / "tags.json"

# (nom affiché, classe CSS)
TAGS: tuple[tuple[str, str], ...] = (
    ("Rouge", "tag-red"),
    ("Orange", "tag-orange"),
    ("Jaune", "tag-yellow"),
    ("Vert", "tag-green"),
    ("Bleu", "tag-blue"),
    ("Violet", "tag-purple"),
    ("Gris", "tag-gray"),
)
TAG_CSS = dict(TAGS)
TAG_ORDER = {name: i for i, (name, _css) in enumerate(TAGS)}


def parse_tags(raw: str) -> list[str]:
    """Découpe la valeur de l'attribut en tags uniques, dans l'ordre."""
    return list(dict.fromkeys(t.strip() for t in raw.split(",") if t.strip()))


def unescape_gio(raw: str) -> str:
    """Décode les octets `\\xNN` que Gio échappe dans les attributs étendus."""
    data = re.sub(
        rb"\\x([0-9a-fA-F]{2})",
        lambda m: bytes([int(m.group(1), 16)]),
        raw.encode("utf-8"),
    )
    return data.decode("utf-8", errors="replace")


def get_tags(path: str) -> list[str]:
    try:
        return parse_tags(os.getxattr(path, XATTR_NAME).decode("utf-8", errors="replace"))
    except OSError:
        return []


def set_tags(path: str, tags: Iterable[str]) -> list[str]:
    """Écrit les tags. Lève OSError avec un message clair si c'est impossible."""
    clean = parse_tags(",".join(tags))
    try:
        if clean:
            os.setxattr(path, XATTR_NAME, ",".join(clean).encode("utf-8"))
        else:
            try:
                os.removexattr(path, XATTR_NAME)
            except OSError as exc:
                if exc.errno != errno.ENODATA:
                    raise
    except OSError as exc:
        if exc.errno == errno.ENOTSUP:
            raise OSError(exc.errno, "Ce système de fichiers ne prend pas en charge les tags") from exc
        raise
    return clean


def toggle_tag_on_paths(paths: list[str], tag: str) -> bool:
    """Ajoute le tag à tous les chemins, ou le retire s'ils l'ont déjà tous."""
    current = {p: get_tags(p) for p in paths}
    add = not all(tag in tags for tags in current.values())
    for path, tags in current.items():
        if add and tag not in tags:
            set_tags(path, [*tags, tag])
        elif not add:
            set_tags(path, [t for t in tags if t != tag])
    return add


class TagIndex:
    """Chemins connus portant au moins un tag."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or INDEX_PATH
        self._known: set[str] = set()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._known = {p for p in raw if isinstance(p, str)}
        except (OSError, ValueError):
            pass

    def add(self, paths: Iterable[str]) -> None:
        new = set(paths) - self._known
        if new:
            self._known |= new
            self._save()

    def paths_for(self, tag: str) -> list[str]:
        """Chemins qui portent réellement ce tag (relu sur le disque)."""
        return sorted(p for p in list(self._known) if tag in get_tags(p))

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(sorted(self._known), ensure_ascii=False), encoding="utf-8")
        except (OSError, UnicodeError):
            pass
