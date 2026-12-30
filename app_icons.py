"""
app_icons.py — Icônes d'applications, converties en images hors du thread GTK.

GTK dessine lui-même les icônes SVG, et certaines (dégradés et masques imbriqués, comme
celle de clang sur Kali) bloquent toute l'interface pendant 30 secondes. Une icône
fournie par une application n'est donc jamais donnée telle quelle à un widget.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

FALLBACK_ICON = "application-x-executable"

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="icones")
_cache: dict[tuple[str, int], Optional[Gdk.Texture]] = {}
_waiting: dict[tuple[str, int], list[Gtk.Image]] = {}


def render_icon_sync(path: str, pixels: int) -> Optional[Gdk.Texture]:
    """Image de l'icône, ou None si le fichier est illisible."""
    try:
        pix = GdkPixbuf.Pixbuf.new_from_file_at_size(path, pixels, pixels)
    except GLib.Error:
        return None
    fmt = Gdk.MemoryFormat.R8G8B8A8 if pix.get_has_alpha() else Gdk.MemoryFormat.R8G8B8
    return Gdk.MemoryTexture.new(pix.get_width(), pix.get_height(), fmt, pix.read_pixel_bytes(), pix.get_rowstride())


def _icon_file(widget: Gtk.Widget, icon: Gio.Icon, size: int) -> Optional[str]:
    if isinstance(icon, Gio.FileIcon):
        return icon.get_file().get_path()
    theme = Gtk.IconTheme.get_for_display(widget.get_display())
    if not theme.has_gicon(icon):
        return None
    file = theme.lookup_by_gicon(icon, size, 2, Gtk.TextDirection.NONE, 0).get_file()
    return file.get_path() if file is not None else None


def app_icon_image(icon: Optional[Gio.Icon], size: int) -> Gtk.Image:
    """Gtk.Image d'une application : icône générique, remplacée par la vraie dès qu'elle est prête."""
    image = Gtk.Image(icon_name=FALLBACK_ICON, pixel_size=size)
    path = _icon_file(image, icon, size) if icon is not None else None
    if path is None:
        return image
    key = (path, size * 2)  # résolution doublée : net sur écran dense
    if key in _cache:
        if _cache[key] is not None:
            image.set_from_paintable(_cache[key])
    elif key in _waiting:
        _waiting[key].append(image)
    else:
        _waiting[key] = [image]
        _pool.submit(lambda: GLib.idle_add(_deliver, key, render_icon_sync(*key)))
    return image


def _deliver(key: tuple[str, int], texture: Optional[Gdk.Texture]) -> bool:
    _cache[key] = texture
    for image in _waiting.pop(key, []):
        if texture is not None:
            image.set_from_paintable(texture)
    return False
