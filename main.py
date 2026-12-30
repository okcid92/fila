#!/usr/bin/env python3
"""
main.py — Point d'entrée principal de Kali macOS Suite (Finder + Quick Look + Spotlight).

Utilisation :
    python3 main.py              # Lance Finder + Spotlight en arrière-plan
    python3 main.py --finder     # Lance uniquement le Finder
    python3 main.py --spotlight  # Affiche / bascule uniquement Spotlight
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, Gtk

# Permettre les imports locaux quel que soit le répertoire courant
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from finder_window import FinderWindow
from spotlight_window import SpotlightWindow

APP_ID = "org.kali.MacosSuite"


def _load_css() -> None:
    """Charge la feuille de style GTK4 personnalisée (style.css)."""
    css_path = APP_DIR / "style.css"
    if not css_path.exists():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_path))
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )


def _detect_dark_theme() -> bool:
    """Détecte si le thème système GTK préfère le mode sombre."""
    settings = Gtk.Settings.get_default()
    if settings is None:
        return False
    prefer_dark = settings.get_property("gtk-application-prefer-dark-theme")
    theme_name = (settings.get_property("gtk-theme-name") or "").lower()
    return bool(prefer_dark) or "dark" in theme_name


class KaliMacosApp(Gtk.Application):
    """Application GTK4 unifiée pilotant Finder et Spotlight."""

    def __init__(self, mode: str, initial_path: Optional[str] = None) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        self._mode = mode  # "both" | "finder" | "spotlight"
        self._initial_path = initial_path
        self._finder: Optional[FinderWindow] = None
        self._spotlight: Optional[SpotlightWindow] = None
        self._dark_theme = False
        self._css_loaded = False

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        if not self._css_loaded:
            _load_css()
            self._css_loaded = True
        self._dark_theme = _detect_dark_theme()

    def _ensure_spotlight(self) -> SpotlightWindow:
        if self._spotlight is None:
            self._spotlight = SpotlightWindow(
                app=self,
                dark_theme=self._dark_theme,
                on_open_folder=self._open_folder_in_finder,
            )
        return self._spotlight

    def _ensure_finder(self) -> FinderWindow:
        if self._finder is None:
            toggle_cb = self._toggle_spotlight if self._mode in ("both", "spotlight") else None
            self._finder = FinderWindow(
                app=self,
                initial_path=self._initial_path,
                on_toggle_spotlight=toggle_cb,
                dark_theme=self._dark_theme,
            )
        return self._finder

    def _open_folder_in_finder(self, path: str) -> None:
        finder = self._ensure_finder()
        finder._navigate_to(path, push_history=True)
        finder.present()

    def _toggle_spotlight(self) -> None:
        spotlight = self._ensure_spotlight()
        spotlight.toggle()

    def do_activate(self) -> None:
        if self._mode == "spotlight":
            spotlight = self._ensure_spotlight()
            spotlight.show_spotlight()
            return

        if self._mode == "finder":
            finder = self._ensure_finder()
            finder.present()
            return

        # Mode par défaut : Finder visible + Spotlight prêt en arrière-plan
        self._ensure_spotlight()
        finder = self._ensure_finder()
        finder.present()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Kali macOS Suite : Finder (Miller Columns + Quick Look) et Spotlight",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--finder",
        action="store_true",
        help="Lancer uniquement le gestionnaire de fichiers Finder",
    )
    group.add_argument(
        "--spotlight",
        action="store_true",
        help="Lancer uniquement le lanceur rapide Spotlight",
    )
    parser.add_argument(
        "--path",
        type=str,
        default=None,
        help="Dossier initial à ouvrir dans le Finder",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args(sys.argv[1:])
    if args.finder:
        mode = "finder"
    elif args.spotlight:
        mode = "spotlight"
    else:
        mode = "both"

    initial_path = args.path
    if initial_path and not os.path.isdir(initial_path):
        initial_path = None

    app = KaliMacosApp(mode=mode, initial_path=initial_path)
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
