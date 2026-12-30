"""
x11_window.py — Positionnement X11 de Spotlight (tiers supérieur centré façon macOS).

Utilise `python3-xlib` de façon optionnelle lorsque la session tourne sous X11 (Xfce).
Sous Wayland ou si `python3-xlib` est absent, retombe proprement sans erreur.

Prend en compte le moniteur actif (celui où est le pointeur de souris) via
Xinerama ou RandR si disponibles, sinon utilise les dimensions de l'écran entier.
"""

from __future__ import annotations

import os
from typing import Optional

try:
    from Xlib import display as xdisplay  # type: ignore
    from Xlib import X as xconst  # type: ignore
    HAS_XLIB = True
except ImportError:
    xdisplay = None
    xconst = None
    HAS_XLIB = False


# Haut de la barre Spotlight, en fraction de la hauteur de l'écran
TOP_RATIO = 0.18


def compute_spotlight_geometry(
    screen_w: int,
    screen_h: int,
    win_w: int,
    win_h: int,
) -> tuple[int, int]:
    """Calcule (x, y) centré horizontalement dans le tiers supérieur de l'écran."""
    x = max(0, (screen_w - win_w) // 2)
    y = max(24, int(screen_h * TOP_RATIO))
    return x, y


def is_x11_session() -> bool:
    """True si l'environnement utilise X11 (DISPLAY défini et pas uniquement Wayland)."""
    if not os.environ.get("DISPLAY"):
        return False
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session_type == "wayland":
        return False
    return True


def _get_active_monitor_geometry(dpy: object) -> tuple[int, int, int, int]:
    """Retourne (x, y, w, h) du moniteur contenant le pointeur de souris.

    Essaie Xinerama en premier, puis lit les dimensions de l'écran entier.
    Retourne (0, 0, screen_w, screen_h) si Xinerama est absent ou échoue.
    """
    screen = dpy.screen()  # type: ignore[attr-defined]
    root = screen.root
    sw = int(screen.width_in_pixels)
    sh = int(screen.height_in_pixels)

    # Position du pointeur sur le root
    try:
        ptr = root.query_pointer()
        px, py = int(ptr.root_x), int(ptr.root_y)
    except Exception:
        return 0, 0, sw, sh

    # Xinerama : liste des moniteurs physiques
    try:
        from Xlib.ext import xinerama  # type: ignore
        if dpy.has_extension("XINERAMA"):  # type: ignore[attr-defined]
            screens = xinerama.query_screens(dpy).screens  # type: ignore[attr-defined]
            for s in screens:
                mx, my, mw, mh = int(s.x), int(s.y), int(s.width), int(s.height)
                if mx <= px < mx + mw and my <= py < my + mh:
                    return mx, my, mw, mh
    except Exception:
        pass

    return 0, 0, sw, sh


def position_window_top_center_x11(title: str, win_w: int = 640, win_h: int = 90) -> tuple[bool, str]:
    """Déplace la fenêtre X11 nommée `title` dans le tiers supérieur centré
    du moniteur actif (celui où se trouve le pointeur)."""
    if not is_x11_session():
        return False, "Session non-X11 (Wayland) : placement délégué au compositeur."
    if not HAS_XLIB or xdisplay is None:
        return False, "python3-xlib absent : installez python3-xlib pour le centrage exact sous X11."

    try:
        dpy = xdisplay.Display()
        mon_x, mon_y, mon_w, mon_h = _get_active_monitor_geometry(dpy)
        rel_x, rel_y = compute_spotlight_geometry(mon_w, mon_h, win_w, win_h)
        abs_x = mon_x + rel_x
        abs_y = mon_y + rel_y

        screen = dpy.screen()
        root = screen.root
        win = _find_window_by_title(root, title)
        if win is None:
            dpy.close()
            return False, f"Fenêtre X11 « {title} » introuvable."

        win.configure(x=abs_x, y=abs_y)
        dpy.sync()
        dpy.close()
        return True, ""
    except Exception as exc:
        return False, f"Impossible de positionner Spotlight sous X11 : {exc}"


def _find_window_by_title(node: object, title: str, depth: int = 0) -> Optional[object]:
    if depth > 6:
        return None
    try:
        wm_name = node.get_wm_name()  # type: ignore[attr-defined]
        if wm_name == title:
            return node
        for child in node.query_tree().children:  # type: ignore[attr-defined]
            found = _find_window_by_title(child, title, depth + 1)
            if found is not None:
                return found
    except Exception:
        return None
    return None
