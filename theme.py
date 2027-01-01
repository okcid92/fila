"""
theme.py — Apparence : palette claire/sombre, couleur d'accent et icônes maison.

`style.css` ne contient que des noms de couleurs (`@fg`, `@accent`…). Leur valeur
vient d'un second fournisseur CSS, régénéré ici quand l'apparence change : aucune
règle n'a donc besoin d'une variante sombre.
"""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

try:
    # Dès l'import : un écran déjà manipulé par Python n'aurait pas les méthodes Wayland
    gi.require_version("GdkWayland", "4.0")
    from gi.repository import GdkWayland
except (ImportError, ValueError):  # GTK compilé sans Wayland
    GdkWayland = None

APP_DIR = Path(__file__).resolve().parent

# clé -> (libellé, clair, sombre)
ACCENTS: dict[str, tuple[str, str, str]] = {
    "blue": ("Bleu", "#007aff", "#0a84ff"),
    "purple": ("Violet", "#a550a7", "#bf5af2"),
    "pink": ("Rose", "#f74f9e", "#ff5fa8"),
    "red": ("Rouge", "#e0383e", "#ff5257"),
    "orange": ("Orange", "#e8730c", "#f7821b"),
    "yellow": ("Jaune", "#d79a00", "#ffc600"),
    "green": ("Vert", "#4f9a35", "#62ba46"),
    "graphite": ("Graphite", "#7a7a7f", "#8c8c8c"),
}

# nom -> (clair, sombre)
PALETTE: dict[str, tuple[str, str]] = {
    "bg_window": ("#f5f5f7", "#28282a"),
    "bg_toolbar": ("#fbfbfc", "#323234"),
    "bg_sidebar": ("#e7e8ec", "#2a2a2d"),
    "bg_content": ("#ffffff", "#1e1e1f"),
    "bg_stripe": ("#f5f5f6", "#262627"),
    "bg_panel": ("#fafafb", "#242426"),
    "bg_menu": ("#f8f8fa", "#333336"),
    "bg_field": ("#ffffff", "#3a3a3d"),
    "fill": ("rgba(0,0,0,0.055)", "rgba(255,255,255,0.09)"),
    "fill_strong": ("rgba(0,0,0,0.10)", "rgba(255,255,255,0.16)"),
    "segment": ("#ffffff", "#66666a"),
    "line": ("rgba(0,0,0,0.10)", "rgba(255,255,255,0.10)"),
    "line_strong": ("rgba(0,0,0,0.18)", "rgba(255,255,255,0.20)"),
    "fg": ("#1d1d1f", "#f2f2f4"),
    "fg_dim": ("#6b6b70", "#a1a1a6"),
    # Reflets du verre : surface d'une capsule, arête éclairée, contour
    "glass": ("rgba(255,255,255,0.55)", "rgba(255,255,255,0.09)"),
    "glass_hover": ("rgba(0,0,0,0.07)", "rgba(255,255,255,0.14)"),
    "glass_shine": ("rgba(255,255,255,0.95)", "rgba(255,255,255,0.30)"),
    "glass_edge": ("rgba(0,0,0,0.09)", "rgba(255,255,255,0.10)"),
    "glass_shadow": ("rgba(0,0,0,0.10)", "rgba(0,0,0,0.28)"),
    "danger": ("#d9281e", "#ff5f57"),
    "spotlight_bg": ("rgba(246,246,248,0.97)", "rgba(44,44,47,0.97)"),
}

# Liquid Glass : valeurs translucides, utilisées seulement si le bureau sait flouter
# l'arrière-plan (sans flou, le texte serait illisible sur le fond d'écran).
GLASS: dict[str, tuple[str, str]] = {
    "bg_window": ("rgba(240,241,246,0.66)", "rgba(28,28,33,0.72)"),
    "bg_sidebar": ("rgba(255,255,255,0.40)", "rgba(255,255,255,0.065)"),
    "bg_content": ("rgba(255,255,255,0.74)", "rgba(18,18,21,0.52)"),
    "bg_stripe": ("rgba(0,0,0,0.03)", "rgba(255,255,255,0.035)"),
    "bg_menu": ("rgba(248,248,252,0.72)", "rgba(40,40,46,0.68)"),
    "bg_field": ("rgba(255,255,255,0.60)", "rgba(255,255,255,0.10)"),
    "segment": ("rgba(255,255,255,0.90)", "rgba(255,255,255,0.22)"),
    "fg_dim": ("#55555b", "#b9b9c0"),
    "spotlight_bg": ("rgba(246,246,250,0.78)", "rgba(34,34,40,0.76)"),
}

# Hors de style.css : les versions de GTK sans backdrop-filter signaleraient une erreur
GLASS_CSS = """
window.mac-window, window.quicklook-window { backdrop-filter: blur(36px); }
popover > contents, .spotlight-shell { backdrop-filter: blur(30px); }
"""

_palette_provider = Gtk.CssProvider()
_installed = False


def _load(provider: Gtk.CssProvider, css: str) -> None:
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(css)
    else:  # GTK < 4.12
        provider.load_from_data(css, -1)


def install() -> None:
    """Charge style.css et les icônes de l'application (une seule fois)."""
    global _installed
    display = Gdk.Display.get_default()
    if display is None or _installed:
        return
    base = Gtk.CssProvider()
    base.load_from_path(str(APP_DIR / "style.css"))
    prio = Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    Gtk.StyleContext.add_provider_for_display(display, base, prio)
    Gtk.StyleContext.add_provider_for_display(display, _palette_provider, prio + 1)
    Gtk.IconTheme.get_for_display(display).add_search_path(str(APP_DIR / "icons"))
    _installed = True


def glass_supported() -> bool:
    """True si GTK et le compositeur Wayland savent flouter ce qui est derrière la fenêtre."""
    if GdkWayland is None or Gtk.check_version(4, 24, 0) is not None:
        return False
    display = Gdk.Display.get_default()
    return isinstance(display, GdkWayland.WaylandDisplay) and display.query_registry("ext_background_effect_manager_v1")


def palette_css(dark: bool, accent: str, glass: bool = False) -> str:
    idx = 1 if dark else 0
    _label, light_hex, dark_hex = ACCENTS.get(accent, ACCENTS["blue"])
    colors = {name: pair[idx] for name, pair in {**PALETTE, **(GLASS if glass else {})}.items()}
    colors["accent"] = dark_hex if dark else light_hex
    css = "\n".join(f"@define-color {name} {value};" for name, value in colors.items())
    return css + GLASS_CSS if glass else css


def apply(dark: bool, accent: str, reduce_transparency: bool = False) -> None:
    install()
    _load(_palette_provider, palette_css(dark, accent, not reduce_transparency and glass_supported()))
