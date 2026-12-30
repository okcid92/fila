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
    "danger": ("#d9281e", "#ff5f57"),
    "spotlight_bg": ("rgba(246,246,248,0.97)", "rgba(44,44,47,0.97)"),
}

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


def palette_css(dark: bool, accent: str) -> str:
    idx = 1 if dark else 0
    _label, light_hex, dark_hex = ACCENTS.get(accent, ACCENTS["blue"])
    colors = {name: pair[idx] for name, pair in PALETTE.items()}
    colors["accent"] = dark_hex if dark else light_hex
    return "\n".join(f"@define-color {name} {value};" for name, value in colors.items())


def apply(dark: bool, accent: str) -> None:
    install()
    _load(_palette_provider, palette_css(dark, accent))
