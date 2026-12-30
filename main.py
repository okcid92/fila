#!/usr/bin/env python3
"""
main.py — Point d'entrée principal de Kali macOS Suite (Finder + Quick Look + Spotlight).

Instance unique (Gio.ApplicationFlags.HANDLES_COMMAND_LINE) :
    python3 main.py              # Lance Finder + Spotlight prêt en arrière-plan
    python3 main.py --finder     # Ouvre / focus le Finder (avec --path optionnel)
    python3 main.py --spotlight  # Affiche / bascule Spotlight
    python3 main.py --resident   # Garde l'application résidente après fermeture du Finder
    python3 main.py --quit       # Quitte proprement l'instance en cours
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
from gi.repository import Gdk, Gio, GLib, Gtk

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


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="kali-macos-suite",
        description="Kali macOS Suite : Finder (Miller Columns + Quick Look) et Spotlight",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--finder",
        action="store_true",
        help="Ouvrir ou mettre au premier plan le gestionnaire de fichiers Finder",
    )
    group.add_argument(
        "--spotlight",
        action="store_true",
        help="Afficher ou masquer Spotlight (bascule si l'application tourne déjà)",
    )
    group.add_argument(
        "--quit",
        action="store_true",
        help="Quitter proprement l'instance en cours",
    )
    parser.add_argument(
        "--path",
        type=str,
        default=None,
        help="Dossier à ouvrir dans le Finder",
    )
    parser.add_argument(
        "--resident",
        action="store_true",
        help="Rester en arrière-plan même après la fermeture du Finder",
    )
    return parser.parse_args(argv)


class KaliMacosApp(Gtk.Application):
    """Application GTK4 unique pilotant Finder et Spotlight."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._finder: Optional[FinderWindow] = None
        self._spotlight: Optional[SpotlightWindow] = None
        self._dark_theme = False
        self._css_loaded = False
        self._resident = False
        self._holding = False

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        if not self._css_loaded:
            _load_css()
            self._css_loaded = True
        self._dark_theme = _detect_dark_theme()

        # Action globale pour quitter proprement (Ctrl+Q)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda _a, _p: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

        # Suivre dynamiquement les changements du thème système
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.connect("notify::gtk-application-prefer-dark-theme", self._on_system_theme_changed)
            settings.connect("notify::gtk-theme-name", self._on_system_theme_changed)

    def _on_system_theme_changed(self, *_args: object) -> None:
        self._set_dark_theme(_detect_dark_theme())

    def _set_dark_theme(self, enabled: bool) -> None:
        self._dark_theme = enabled
        if self._finder is not None:
            self._finder.set_dark_theme(enabled)
        if self._spotlight is not None:
            self._spotlight.set_dark_theme(enabled)

    def _set_holding(self, should_hold: bool) -> None:
        if should_hold and not self._holding:
            self.hold()
            self._holding = True
        elif not should_hold and self._holding:
            self.release()
            self._holding = False

    def _ensure_spotlight(self) -> SpotlightWindow:
        if self._spotlight is None:
            self._spotlight = SpotlightWindow(
                app=self,
                dark_theme=self._dark_theme,
                on_open_folder=self._open_folder_in_finder,
                on_quit=self.quit,
            )
        return self._spotlight

    def _ensure_finder(self, initial_path: Optional[str] = None) -> FinderWindow:
        if self._finder is None:
            self._finder = FinderWindow(
                app=self,
                initial_path=initial_path,
                on_toggle_spotlight=self._toggle_spotlight,
                on_theme_changed=self._set_dark_theme,
                dark_theme=self._dark_theme,
            )
            self._finder.connect("destroy", self._on_finder_destroyed)
        elif initial_path and os.path.isdir(initial_path):
            self._finder._navigate_to(initial_path, push_history=True)
        return self._finder

    def _on_finder_destroyed(self, _win: Gtk.Widget) -> None:
        self._finder = None
        if not self._resident:
            self.quit()

    def _open_folder_in_finder(self, path: str) -> None:
        finder = self._ensure_finder()
        finder._navigate_to(path, push_history=True)
        finder.present()

    def _toggle_spotlight(self) -> None:
        self._ensure_spotlight().toggle()

    def do_activate(self) -> None:
        self._ensure_spotlight()
        finder = self._ensure_finder()
        finder.present()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        raw_args = command_line.get_arguments()[1:]
        try:
            args = parse_args(raw_args)
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 1

        if args.quit:
            self.quit()
            return 0

        if args.resident:
            self._resident = True
            self._set_holding(True)

        initial_path: Optional[str] = None
        if args.path:
            candidate = os.path.expanduser(args.path)
            if os.path.isdir(candidate):
                initial_path = candidate
            else:
                command_line.printerr(f"Avertissement : dossier introuvable : {args.path}\n")

        if args.spotlight:
            # En mode spotlight seul, rester résident tant que l'utilisateur ne lance pas --quit
            self._resident = True
            self._set_holding(True)
            self._ensure_spotlight().toggle()
            return 0

        if args.finder:
            finder = self._ensure_finder(initial_path=initial_path)
            finder.present()
            return 0

        # Mode par défaut : Finder ouvert + Spotlight prêt en arrière-plan
        self._ensure_spotlight()
        finder = self._ensure_finder(initial_path=initial_path)
        finder.present()
        return 0


def main() -> int:
    # Traiter -h / --help avant d'initialiser GTK (évite tout avertissement en CI headless)
    if any(arg in ("-h", "--help") for arg in sys.argv[1:]):
        parse_args(sys.argv[1:])
        return 0
    app = KaliMacosApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
