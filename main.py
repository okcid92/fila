#!/usr/bin/env python3
"""
main.py — Point d'entrée principal de Fila (Finder + Quick Look + Spotlight).

Instance unique (Gio.ApplicationFlags.HANDLES_COMMAND_LINE) :
    python3 main.py              # Lance Finder + Spotlight prêt en arrière-plan
    python3 main.py --finder     # Ouvre / focus le Finder (avec --path optionnel)
    python3 main.py --spotlight  # Affiche / bascule Spotlight
    python3 main.py --resident   # Garde l'application résidente après fermeture du Finder
    python3 main.py --background # Se prépare sans rien afficher (ouverture de session)
    python3 main.py --quit       # Quitte proprement l'instance en cours
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

import gi
from gi.repository import Gio, GLib

APP_ID = "org.kali.Fila"  # aussi le nom du .desktop et de l'icône


def forward_to_running() -> Optional[int]:
    """Transmet la commande à l'instance en cours, ou None s'il n'y en a pas.

    Appelé avant de charger GTK, pour que les raccourcis clavier répondent vite.
    """
    app = Gio.Application(
        application_id=APP_ID,
        flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE | Gio.ApplicationFlags.IS_LAUNCHER,
    )
    try:
        app.register(None)
    except GLib.Error:
        return None
    return app.run(sys.argv)


if __name__ == "__main__" and not {"-h", "--help"} & set(sys.argv[1:]):
    _status = forward_to_running()
    if _status is not None:
        raise SystemExit(_status)

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gtk

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import theme
from app_paths import migrate_config
from app_settings import AppSettings
from file_manager_service import FileManagerService, group_targets, resolve_target
from clipboard_history import ClipboardHistory, watch_clipboard
from finder_window import FinderWindow
from spotlight_window import SpotlightWindow



def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="fila",
        description="Fila : Finder (Miller Columns + Quick Look) et Spotlight",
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
        "--background",
        action="store_true",
        help="Rester prêt en arrière-plan sans ouvrir de fenêtre",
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
    parser.add_argument(
        "--service",
        action="store_true",
        help=argparse.SUPPRESS,  # lancé par D-Bus pour répondre à org.freedesktop.FileManager1
    )
    parser.add_argument(
        "emplacements",
        nargs="*",
        help="Dossiers ou fichiers (chemins ou URI) à montrer dans le Finder",
    )
    return parser.parse_args(argv)


def _warn(command_line: Gio.ApplicationCommandLine, text: str) -> None:
    """Écrit sur l'erreur standard du terminal appelant, y compris celui d'une autre instance."""
    # PyGObject n'expose pas toujours printerr() ; printerr_literal() date de GLib 2.80
    write = getattr(command_line, "printerr_literal", None)
    if write is not None:
        write(text)
    else:
        sys.stderr.write(text)


class FilaApp(Gtk.Application):
    """Application GTK4 unique pilotant Finder et Spotlight."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._finder: Optional[FinderWindow] = None
        self._spotlight: Optional[SpotlightWindow] = None
        self._settings = AppSettings()
        self._clipboard = ClipboardHistory()
        self._system_dark = False
        self._applying_theme = False
        self._resident = False
        self._holding = False
        self._file_manager = FileManagerService(self._on_file_manager_call)

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)
        # Action globale pour quitter proprement (Ctrl+Q)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda _a, _p: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        # Appelées par le lanceur (gapplication action) quand Fila tourne déjà
        for name, handler in (("spotlight", self._show_spotlight), ("finder", self._show_finder)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, h=handler: h())
            self.add_action(action)

        # « Afficher dans le dossier » : seulement si Fila est le gestionnaire par défaut
        default = Gio.AppInfo.get_default_for_type("inode/directory", False)
        if default is not None and default.get_id() == f"{APP_ID}.desktop":
            self._file_manager.start()

        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            self._system_dark = self._detect_dark(gtk_settings)
            for prop in ("gtk-application-prefer-dark-theme", "gtk-theme-name"):
                gtk_settings.connect(f"notify::{prop}", self._on_system_theme_changed)
        self._settings.connect(lambda key, _v: self._apply_theme() if key in ("appearance", "accent", "reduce_transparency") else None)
        self._apply_theme()

        watch_clipboard(self._clipboard.add, lambda: self._settings["clipboard_history"])
        self._settings.connect(lambda key, on: self._clipboard.clear() if key == "clipboard_history" and not on else None)

    @staticmethod
    def _detect_dark(gtk_settings: Gtk.Settings) -> bool:
        """True si le système demande une apparence sombre."""
        name = (gtk_settings.get_property("gtk-theme-name") or "").lower()
        return bool(gtk_settings.get_property("gtk-application-prefer-dark-theme")) or "dark" in name

    def _on_system_theme_changed(self, gtk_settings: Gtk.Settings, _pspec: object) -> None:
        if not self._applying_theme:  # ignorer le changement que l'on vient de faire
            self._system_dark = self._detect_dark(gtk_settings)
            self._apply_theme()

    def _apply_theme(self) -> None:
        choice = self._settings["appearance"]
        dark = self._system_dark if choice == "auto" else choice == "dark"
        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            self._applying_theme = True
            gtk_settings.set_property("gtk-application-prefer-dark-theme", dark)
            self._applying_theme = False
        theme.apply(dark, self._settings["accent"], self._settings["reduce_transparency"])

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
                settings=self._settings,
                clipboard=self._clipboard,
                on_open_folder=self._open_folder_in_finder,
                on_quit=self.quit,
            )
        return self._spotlight

    def _ensure_finder(self, initial_path: Optional[str] = None) -> FinderWindow:
        if self._finder is None:
            self._finder = FinderWindow(
                app=self,
                settings=self._settings,
                initial_path=initial_path,
                on_toggle_spotlight=self._toggle_spotlight,
            )
            self._finder.connect("close-request", self._on_finder_closed)
        elif initial_path and os.path.isdir(initial_path):
            self._finder._navigate_to(initial_path)
        return self._finder

    def _on_finder_closed(self, finder: FinderWindow) -> bool:
        """Oublie la fenêtre fermée : la réafficher la rendrait impossible à refermer."""
        self._finder = None
        if not self._quit_if_idle(finder):
            GLib.timeout_add(300, lambda: not self._quit_if_idle(finder))
        return False

    def _quit_if_idle(self, closed: FinderWindow) -> bool:
        """Quitte après la fermeture du Finder ; False s'il faut attendre la fin d'une opération."""
        if closed.is_working:
            return False
        if self._finder is None and not self._resident:
            self.quit()
        return True

    def _open_folder_in_finder(self, path: str) -> None:
        finder = self._ensure_finder()
        finder._navigate_to(path)
        finder.present()

    def _open_targets(self, targets: list[tuple[str, list[str]]]) -> None:
        """Montre chaque emplacement dans le Finder, un onglet par dossier."""
        for folder, selection in group_targets(targets):
            finder = self._finder or self._ensure_finder(initial_path=folder)
            finder.open_location(folder, selection)
        if self._finder is not None:
            self._raise_finder(self._finder)

    def _on_file_manager_call(self, method: str, uris: list[str]) -> None:
        files = [Gio.File.new_for_uri(uri) for uri in uris]
        found = [resolve_target(f, reveal=method != "ShowFolders") for f in files]
        self._open_targets([t for t in found if t is not None])
        if method == "ShowItemProperties" and self._finder is not None:
            for target in found[:8]:
                for path in target[1] if target else []:
                    self._finder._show_info_for(path)

    @staticmethod
    def _raise_finder(finder: FinderWindow) -> None:
        """Amène le Finder au premier plan, même depuis un raccourci clavier global.

        Sous Wayland, GNOME refuse le focus à une fenêtre déjà ouverte si la commande
        n'a pas de jeton d'activation (une notification s'affiche à la place) ; une
        fenêtre réaffichée, elle, l'obtient.
        """
        wayland = "Wayland" in type(finder.get_display()).__name__
        if wayland and finder.get_visible() and not finder.is_active():
            finder.set_visible(False)
        finder.present()

    def _toggle_spotlight(self) -> None:
        self._ensure_spotlight().toggle()

    def _show_spotlight(self) -> None:
        """--spotlight : bascule Spotlight et reste résident jusqu'à --quit."""
        self._resident = True
        self._set_holding(True)
        self._toggle_spotlight()

    def _show_finder(self, initial_path: Optional[str] = None) -> None:
        self._raise_finder(self._ensure_finder(initial_path=initial_path))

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

        if args.resident or args.background:
            self._resident = True
            self._set_holding(True)

        if args.background:
            # Créer la surface d'avance : la première ouverture est alors aussi rapide que les autres
            self._ensure_spotlight().realize()
            return 0

        if args.service:
            # Laisser le temps à l'appel D-Bus d'arriver, puis s'arrêter si rien ne s'ouvre
            self._file_manager.start()
            self.hold()
            GLib.timeout_add_seconds(10, lambda: (self.release(), False)[1])
            return 0

        if args.emplacements:
            targets = []
            for arg in args.emplacements:
                target = resolve_target(command_line.create_file_for_arg(arg))
                if target is None:
                    _warn(command_line, f"Avertissement : élément introuvable : {arg}\n")
                else:
                    targets.append(target)
            self._open_targets(targets or [(os.path.expanduser("~"), [])])
            return 0

        initial_path: Optional[str] = None
        if args.path:
            candidate = os.path.expanduser(args.path)
            if os.path.isdir(candidate):
                initial_path = candidate
            else:
                _warn(command_line, f"Avertissement : dossier introuvable : {args.path}\n")

        if args.spotlight:
            self._show_spotlight()
            return 0

        if args.finder:
            self._show_finder(initial_path)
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
    migrate_config()
    app = FilaApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
