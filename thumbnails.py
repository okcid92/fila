"""
thumbnails.py — Vignettes asynchrones (images, PDF, vidéos) avec cache mémoire.

Les demandes les plus récentes sont servies d'abord : quand on fait défiler un
grand dossier, les éléments visibles passent avant ceux déjà sortis de l'écran.
"""

from __future__ import annotations

import itertools
import os
import queue
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib

from file_model import FileItem
from gdrive_rclone import drive_root_of

MAX_SOURCE_BYTES = 60 * 1024 * 1024
# Google Drive : une vignette télécharge le fichier entier. Dans les listes, seules les
# petites images en ont une ; l'aperçu du fichier sélectionné (grande taille) reste complet.
DRIVE_MAX_BYTES = 2 * 1024 * 1024
PREVIEW_SIZE = 400
CACHE_ENTRIES = 400
WORKERS = 3

Key = tuple[str, float, int]
Callback = Callable[[Optional[Gdk.Texture]], None]

_cache: "OrderedDict[Key, Optional[Gdk.Texture]]" = OrderedDict()
_waiting: dict[Key, list[Callback]] = {}
_jobs: "queue.PriorityQueue[tuple[int, Key, str]]" = queue.PriorityQueue()
_order = itertools.count()
_started = False


def can_thumbnail(item: FileItem, size: int = PREVIEW_SIZE) -> bool:
    if item.is_dir or "://" in item.path or item.size == 0:
        return False
    mime = item.mime_type
    if size < PREVIEW_SIZE and drive_root_of(item.path):
        return mime.startswith("image/") and item.size <= DRIVE_MAX_BYTES
    if mime.startswith("image/"):
        return item.size <= MAX_SOURCE_BYTES
    if mime == "application/pdf":
        return shutil.which("pdftoppm") is not None
    if mime.startswith("video/"):
        return shutil.which("ffmpeg") is not None
    return False


def _texture(path: str, size: int) -> Gdk.Texture:
    pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
    pix = pix.apply_embedded_orientation() or pix
    fmt = Gdk.MemoryFormat.R8G8B8A8 if pix.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
    return Gdk.MemoryTexture.new(
        pix.get_width(), pix.get_height(), fmt, pix.read_pixel_bytes(), pix.get_rowstride()
    )


def _render(path: str, mime: str, size: int) -> Optional[Gdk.Texture]:
    try:
        if mime.startswith("image/"):
            return _texture(path, size)
        with tempfile.TemporaryDirectory(prefix="kms-thumb-") as tmp:
            out = os.path.join(tmp, "t")
            if mime == "application/pdf":
                cmd = ["pdftoppm", "-png", "-f", "1", "-l", "1", "-singlefile", "-scale-to", str(size), path, out]
            else:
                cmd = ["ffmpeg", "-v", "error", "-nostdin", "-i", f"file:{path}", "-frames:v", "1",
                       "-vf", "thumbnail=30", f"{out}.png"]
            subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=15, check=True)
            return _texture(f"{out}.png", size)
    except Exception:
        return None  # fichier illisible : l'icône du type reste affichée


def _worker() -> None:
    while True:
        _prio, key, mime = _jobs.get()
        texture = _render(key[0], mime, key[2])
        GLib.idle_add(_deliver, key, texture)


def _deliver(key: Key, texture: Optional[Gdk.Texture]) -> bool:
    _cache[key] = texture
    while len(_cache) > CACHE_ENTRIES:
        _cache.popitem(last=False)
    for callback in _waiting.pop(key, []):
        callback(texture)
    return False


def request(item: FileItem, size: int, callback: Callback) -> None:
    """Appelle `callback(texture | None)`, immédiatement si la vignette est en cache."""
    global _started
    if not can_thumbnail(item, size):
        callback(None)
        return
    key: Key = (item.path, item.mtime, size)
    if key in _cache:
        _cache.move_to_end(key)
        callback(_cache[key])
        return
    if key in _waiting:
        _waiting[key].append(callback)
        return
    _waiting[key] = [callback]
    if not _started:
        _started = True
        for _ in range(WORKERS):
            threading.Thread(target=_worker, daemon=True).start()
    _jobs.put((-next(_order), key, item.mime_type))
