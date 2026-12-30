"""
x11_window.py — Positionnement X11 de Spotlight (tiers supérieur centré façon macOS).

Utilise `python3-xlib` de façon optionnelle lorsque la session tourne sous X11 (Xfce).
Sous Wayland ou si `python3-xlib` est absent, retombe proprement sans erreur.
"""

from __future__ import annotations

import os
from typing import Optional

try:
    from Xlib import display as xdisplay  # type: ignore

    HAS_XLIB = True
except ImportError:
    xdisplay = None
    HAS_XLIB = False


def compute_spotlight_geometry(
    screen_w: int,
    screen_h: int,
    win_w: int,
    win_h: int,
) -> tuple[int, int]:
    """Calcule (x, y) centré horizontalement dans le tiers supérieur de l'écran."""
    x = max(0, (screen_w - win_w) // 2)
    y = max(24, (screen_h // 3) - (win_h // 2))
    return x, y


def is_x11_session() -> bool:
    """True si l'environnement utilise X11 (DISPLAY défini et pas uniquement Wayland)."""
    if not os.environ.get("DISPLAY"):
        return False
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session_type == "wayland":
        return False
    return True


def position_window_top_center_x11(title: str, win_w: int = 640, win_h: int = 90) -> tuple[bool, str]:
    """Déplace la fenêtre X11 nommée `title` dans le tiers supérieur centré."""
    if not is_x11_session():
        return False, "Session non-X11 (Wayland) : placement délégué au compositeur."
    if not HAS_XLIB or xdisplay is None:
        return False, "python3-xlib absent : installez python3-xlib pour le centrage exact sous X11."

    try:
        dpy = xdisplay.Display()
        screen = dpy.screen()
        root = screen.root
        target_x, target_y = compute_spotlight_geometry(
            int(screen.width_in_pixels),
            int(screen.height_in_pixels),
            win_w,
            win_h,
        )

        win = _find_window_by_title(root, title)
        if win is None:
            dpy.close()
            return False, f"Fenêtre X11 « {title} » introuvable."

        win.configure(x=target_x, y=target_y)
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
