"""
spotlight_window.py — Lanceur rapide flottant inspiré de macOS Spotlight.

Capacités :
- Fichiers de tout le PC via l'index sur disque (`file_index.py`) + anti-rebond (90 ms)
- Classement flou pondéré par la fréquence et la récence d'usage (`UsageStore`)
- Sections par catégorie : Calculs, Conversions, Commandes, Actions système, Applications,
  Dossiers, Fichiers
- Applications récentes affichées à l'ouverture (champ vide)
- Calculatrice sécurisée AST (`calculator.py`)
- Conversions d'unités exactes (`spotlight_index.convert_units`)
- Actions système avec confirmation explicite
- Extensions listées avec `>` (`spotlight_extensions.py`), dont un convertisseur par catégorie
- Commandes `> …` exécutées uniquement après validation explicite
- Résultats périmés jamais exécutables (jeton de génération)
- Sélection conservée lorsque les résultats de fichiers arrivent
- Aucune erreur avalée en silence
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from app_icons import app_icon_image
from app_settings import AppSettings
from calculator import safe_calculate
from clipboard_history import ClipboardHistory, one_line
from file_index import index_status, progress_text, search_index
from file_model import folder_icon_name
from file_ops import open_with_default_app, run_command_in_terminal
from finder_dialogs import MacDialog, push_button
from quicklook import QuickLookWindow
from spotlight_extensions import UNITS, Extension, find_categories, find_extensions, get_extension
from spotlight_index import (
    FileIndex,
    FolderEntry,
    UsageStore,
    display_path,
    display_text,
    fuzzy_score,
    list_folder_sync,
    match_path_entries,
    parse_path_query,
    relevant_score,
    split_hits,
)
from units import MONEY, category, convert, convert_units, find_unit, format_number, matching_units, split_measure
from web_answers import MoneyQuery, convert_money_sync, currency_code, define_sync, load_rates_sync, parse_definition, parse_money, word_url
from web_suggest import Suggestion, fetch_suggestions_sync, google_url
from x11_window import TOP_RATIO, position_window_top_center_x11

MAX_RESULTS = 11
MAX_LOCAL = 7  # applications, dossiers et fichiers ; le reste va au Web
MAX_SUGGESTIONS = 6
SUGGEST_DELAY = 0.15  # secondes : évite d'interroger Google à chaque lettre
FILES_WAIT = 0.015  # secondes
MAX_APPS = 3  # laisse de la place aux dossiers et aux fichiers
DEBOUNCE_MS = 90
INDEX_STATUS_MS = 3000


@dataclass
class DesktopApp:
    name: str
    comment: str
    icon_name: str
    desktop_path: str
    search_blob: str


@dataclass
class SpotlightResult:
    kind: str  # "calc" | "conv" | "cmd" | "system" | "app" | "file"
    category: str
    title: str
    subtitle: str
    badge: str
    icon_name: str
    payload: str
    usage_key: str = ""
    token: int = 0


def lock_command(desktop: Optional[str] = None) -> list[str]:
    """Commande de verrouillage adaptée au bureau."""
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP", "") if desktop is None else desktop).upper()
    if "GNOME" in desktop:
        return ["gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                "--object-path", "/org/gnome/ScreenSaver", "--method", "org.gnome.ScreenSaver.Lock"]
    if "XFCE" in desktop and shutil.which("xflock4"):
        return ["xflock4"]
    return ["loginctl", "lock-session"]


_SYSTEM_ACTIONS: list[tuple[str, str, str, list[str]]] = [
    ("Verrouiller l'écran", "Verrouille la session", "system-lock-screen-symbolic", lock_command()),
    ("Mettre en veille", "Suspendre l'ordinateur", "system-suspend-symbolic", ["systemctl", "suspend"]),
    ("Redémarrer", "Redémarrer le système", "system-reboot-symbolic", ["systemctl", "reboot"]),
    ("Éteindre", "Arrêter le système", "system-shutdown-symbolic", ["systemctl", "poweroff"]),
]


def _scan_desktop_apps() -> list[DesktopApp]:
    search_dirs = [
        Path.home() / ".local" / "share" / "applications",
        Path("/usr/share/applications"),
    ]
    seen_names: set[str] = set()
    apps: list[DesktopApp] = []

    for base in search_dirs:
        if not base.is_dir():
            continue
        try:
            entries = list(base.glob("*.desktop"))
        except PermissionError:
            continue
        for desktop_file in entries:
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read(desktop_file, encoding="utf-8")
            except Exception:
                continue
            if "Desktop Entry" not in parser:
                continue
            section = parser["Desktop Entry"]
            if section.get("NoDisplay", "").lower() == "true" or section.get("Hidden", "").lower() == "true":
                continue
            if section.get("Type", "Application") != "Application":
                continue
            name = section.get("Name[fr]") or section.get("Name")
            if not name:
                continue
            key = name.lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            comment = section.get("Comment[fr]") or section.get("Comment") or ""
            icon_name = section.get("Icon") or "application-x-executable"
            keywords = section.get("Keywords", "")
            apps.append(
                DesktopApp(
                    name=name,
                    comment=comment,
                    icon_name=icon_name,
                    desktop_path=str(desktop_file),
                    search_blob=f"{name} {comment} {keywords} {desktop_file.stem}".lower(),
                )
            )
    apps.sort(key=lambda a: a.name.lower())
    return apps


def _app_gicon(name: str) -> Gio.Icon:
    """Icône d'un fichier .desktop : nom dans le thème ou chemin absolu."""
    return Gio.FileIcon.new(Gio.File.new_for_path(name)) if name.startswith("/") else Gio.ThemedIcon.new(name)


def _file_icon(name: str) -> str:
    """Icône de type déduite du nom seul, sans accès au disque."""
    ctype, _uncertain = Gio.content_type_guess(display_text(name), None)
    return Gio.content_type_get_generic_icon_name(ctype) or "text-x-generic"


def list_folder_async(
    path: str, on_done: Callable[[list[FolderEntry], str], None], show_hidden: bool = False,
) -> None:
    """Liste un dossier en arrière-plan (il peut être sur un montage réseau lent)."""
    def worker() -> None:
        entries, err = list_folder_sync(path, show_hidden)
        GLib.idle_add(on_done, entries, err)

    threading.Thread(target=worker, daemon=True).start()


class SpotlightWindow(Gtk.ApplicationWindow):
    """Fenêtre flottante sans bordure inspirée de macOS Spotlight."""

    def __init__(
        self,
        app: Gtk.Application,
        on_open_folder: Optional[Callable[[str], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        settings: Optional[AppSettings] = None,
        clipboard: Optional[ClipboardHistory] = None,
    ) -> None:
        super().__init__(
            application=app,
            title="Spotlight",
            default_width=640,
            default_height=84,
            resizable=False,
        )
        self.set_decorated(False)
        self.set_hide_on_close(True)
        self.add_css_class("spotlight-window")

        self._on_open_folder = on_open_folder
        self._on_quit = on_quit
        self._settings = settings
        self._clipboard = clipboard
        self._quicklook: Optional[QuickLookWindow] = None

        self._apps: list[DesktopApp] = []
        self._apps_by_path: dict[str, DesktopApp] = {}
        self._file_index = FileIndex()
        self._usage = UsageStore()

        self._current_results: list[SpotlightResult] = []
        self._row_to_result_idx: dict[int, int] = {}
        self._search_token = 0
        self._debounce_id = 0
        self._index_timer = 0
        self._last_click = 0  # heure du dernier clic sur un résultat (µs)
        self._allow_focus_hide = False
        self._confirm_open = False
        # Texte de recherche ayant produit les résultats affichés
        self._results_query = ""
        # Navigation dossier (Tab/→ pour entrer, ←/Backspace pour remonter, Échap pour quitter)
        self._browse_path: Optional[str] = None
        self._browse_entries: Optional[list[FolderEntry]] = None  # None : chargement en cours
        self._browse_error = ""
        self._browse_token = 0
        self._browse_origin_query = ""
        # Extension ouverte (« > »), et texte à rétablir en la quittant
        self._extension: Optional[Extension] = None
        self._ext_origin = ""
        # Dernier dossier listé pour un chemin saisi : (dossier, cachés) -> (éléments, erreur)
        self._path_key: Optional[tuple[str, bool]] = None
        self._path_listing: Optional[tuple[list[FolderEntry], str]] = None  # None : en cours

        self._build_ui()
        self._bind_events()

        # Indexation initiale en arrière-plan (apps + fichiers locaux)
        threading.Thread(target=self._load_apps_bg, daemon=True).start()
        if index_status() is None:  # sans le service d'indexation : petit index en mémoire
            self._file_index.rebuild_async()

    def _build_ui(self) -> None:
        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        shell.add_css_class("spotlight-shell")
        shell.set_size_request(620, -1)
        shell.set_valign(Gtk.Align.START)
        self._shell = shell
        self._backdrop = Gtk.Box()
        self._backdrop.append(shell)
        self.set_child(self._backdrop)
        # La zone transparente autour de la barre se comporte comme l'extérieur de la fenêtre
        outside = Gtk.GestureClick()
        outside.connect("pressed", self._on_backdrop_pressed)
        self._backdrop.add_controller(outside)

        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._entry = Gtk.SearchEntry()
        self._entry.add_css_class("spotlight-entry")
        self._entry.set_placeholder_text("Recherche Spotlight")
        self._entry.set_hexpand(True)
        self._entry.connect("search-changed", self._on_search_changed)
        self._entry.connect("activate", self._on_entry_activate)
        entry_row.append(self._entry)
        shell.append(entry_row)

        self._sep = Gtk.Box()
        self._sep.add_css_class("spotlight-separator")
        self._sep.set_visible(False)
        shell.append(self._sep)

        # Breadcrumb de navigation dossier (visible uniquement en mode browse)
        self._browse_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._browse_bar.add_css_class("spotlight-browse")
        self._browse_lbl = Gtk.Label(label="", xalign=0, hexpand=True)
        self._browse_lbl.add_css_class("meta-dim")
        self._browse_lbl.set_ellipsize(3)
        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text("Remonter (← ou Retour arrière)")
        back_btn.set_focus_on_click(False)
        back_btn.connect("clicked", lambda _b: self._go_up())
        self._browse_bar.append(back_btn)
        self._browse_bar.append(self._browse_lbl)
        self._browse_bar.set_visible(False)
        shell.append(self._browse_bar)

        self._results_list = Gtk.ListBox()
        self._results_list.add_css_class("spotlight-results")
        self._results_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._results_list.set_activate_on_single_click(True)
        self._results_list.connect("row-activated", self._on_row_activated)
        self._results_list.set_visible(False)
        shell.append(self._results_list)

        # Rappel discret tant que tous les fichiers ne sont pas indexés
        self._index_bar = Gtk.Box(spacing=8, visible=False)
        self._index_bar.add_css_class("spotlight-index")
        self._index_bar.append(Gtk.Spinner(spinning=True))
        self._index_label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self._index_bar.append(self._index_label)
        shell.append(self._index_bar)

        self._error_label = Gtk.Label(label="", xalign=0, wrap=True)
        self._error_label.add_css_class("permission-error-label")
        self._error_label.set_margin_start(12)
        self._error_label.set_margin_end(12)
        self._error_label.set_margin_top(6)
        self._error_label.set_margin_bottom(4)
        self._error_label.set_visible(False)
        shell.append(self._error_label)

    def _bind_events(self) -> None:
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)
        self.connect("notify::is-active", self._on_active_changed)

    def _watch_index(self) -> bool:
        """Relit l'avancement de l'index, dans un thread, tant que Spotlight est affiché."""
        if not self.get_visible():
            self._index_timer = 0
            return False

        def worker() -> None:
            status = index_status()
            ready = status is None and self._file_index.ready  # petit index en mémoire terminé
            GLib.idle_add(self._set_index_text, "" if ready else progress_text(status))

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _set_index_text(self, text: str) -> bool:
        self._index_label.set_text(text)
        self._sync_index_bar()
        return False

    def _sync_index_bar(self) -> None:
        self._index_bar.set_visible(bool(
            self._index_label.get_text() and self._extension is None and self._entry.get_text().strip(" >")
        ))

    def _load_apps_bg(self) -> None:
        apps = _scan_desktop_apps()
        GLib.idle_add(self._set_apps, apps)

    def _set_apps(self, apps: list[DesktopApp]) -> bool:
        self._apps = apps
        self._apps_by_path = {a.desktop_path: a for a in apps}
        return False

    def _on_backdrop_pressed(self, _gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        target = self._backdrop.pick(x, y, Gtk.PickFlags.DEFAULT)
        if target is None or target is self._backdrop:
            self.set_visible(False)

    def _position_near_top(self) -> None:
        """Place la barre vers le haut de l'écran."""
        self.set_default_size(640, -1)
        display = self.get_display()
        if "Wayland" in type(display).__name__:
            # Wayland interdit de se placer soi-même et le bureau centre la fenêtre : une
            # fenêtre transparente plus haute amène la barre, calée en haut, à TOP_RATIO.
            surface = self.get_surface()
            monitor = display.get_monitor_at_surface(surface) if surface is not None else None
            monitor = monitor or display.get_monitors().get_item(0)
            if monitor is not None:
                self._backdrop.set_size_request(-1, int(monitor.get_geometry().height * (1 - 2 * TOP_RATIO)))
            return

        def apply_x11() -> bool:
            if self.get_visible():
                position_window_top_center_x11("Spotlight", 640, 90)
            return False

        GLib.timeout_add(30, apply_x11)

    def show_spotlight(self) -> None:
        self._allow_focus_hide = False
        self._confirm_open = False
        self._clear_error()
        self._reset_browse()
        self._reset_extension()
        self._path_key = None
        self._entry.set_text("")
        self._show_recent_apps()
        self._position_near_top()
        self.present()
        self._entry.grab_focus()
        if not self._index_timer:
            self._watch_index()
            self._index_timer = GLib.timeout_add(INDEX_STATUS_MS, self._watch_index)

        def enable_hide() -> bool:
            self._allow_focus_hide = True
            return False

        GLib.timeout_add(300, enable_hide)

    def toggle(self) -> None:
        if self.get_visible():
            self.set_visible(False)
        else:
            self.show_spotlight()

    def _on_active_changed(self, _win: Gtk.Window, _pspec: object) -> None:
        if self._previewing():
            return
        if self._allow_focus_hide and not self._confirm_open and not self.is_active() and self.get_visible():
            self.set_visible(False)

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl and keyval in (Gdk.KEY_q, Gdk.KEY_Q) and self._on_quit:
            self._on_quit()
            return True
        if keyval == Gdk.KEY_Escape:
            if self._extension is not None:
                self._leave_extension()
            elif self._browse_path is not None:
                self._exit_browse()
            else:
                self.set_visible(False)
            return True
        if keyval == Gdk.KEY_Down:
            self._move_selection(1)
            return True
        if keyval == Gdk.KEY_Up:
            self._move_selection(-1)
            return True
        # Ctrl+Entrée : ouvrir dans le Finder
        if ctrl and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._execute_selected(open_in_finder=True)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._execute_selected()
            return True
        if ctrl and keyval in (Gdk.KEY_y, Gdk.KEY_Y):
            self._preview_selected()
            return True
        # Tab ou → : entrer dans le dossier sélectionné (→ seulement en fin de texte)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Tab and not ctrl:
            return self._browse_into_selected() or self._preview_selected()
        if keyval == Gdk.KEY_Right and not ctrl and not shift and self._cursor_at_end():
            return self._browse_into_selected()
        # ← ou Backspace (champ vide) : remonter d'un niveau
        if (
            keyval in (Gdk.KEY_Left, Gdk.KEY_BackSpace)
            and (self._browse_path is not None or self._extension is not None)
            and not self._entry.get_text()
        ):
            self._go_up()
            return True
        return False

    # -- Aperçu (coup d'œil) -------------------------------------------------

    def _previewing(self) -> bool:
        return self._quicklook is not None and self._quicklook.get_visible()

    def _selected_result(self) -> Optional[SpotlightResult]:
        row = self._results_list.get_selected_row()
        idx = self._row_to_result_idx.get(row.get_index()) if row is not None else None
        return self._current_results[idx] if idx is not None and idx < len(self._current_results) else None

    def _preview_selected(self) -> bool:
        """Montre l'élément sélectionné sans l'ouvrir. False si ce n'est pas un fichier."""
        self._sync_results_with_entry()
        res = self._selected_result()
        if res is None or res.kind not in ("file", "path") or res.token != self._search_token:
            return False
        if self._quicklook is None:
            self._quicklook = QuickLookWindow(parent=self, on_navigate=self._preview_step)
            self._quicklook.connect("notify::visible", self._on_preview_visible)
            self._quicklook.connect("notify::is-active", self._on_preview_active)
        self._quicklook.preview_path(res.payload)
        return True

    def _preview_step(self, delta: int) -> None:
        """Flèches dans l'aperçu : fichier suivant ou précédent, en sautant les autres résultats."""
        for _ in self._current_results:
            self._move_selection(delta)
            res = self._selected_result()
            if res is not None and res.kind in ("file", "path"):
                self._quicklook.preview_path(res.payload, present=False)
                return

    def _on_preview_visible(self, win: Gtk.Window, _pspec: object) -> None:
        if not win.get_visible() and self.get_visible():
            self.present()
            self._entry.grab_focus()
            self._entry.set_position(-1)

    def _on_preview_active(self, _win: Gtk.Window, _pspec: object) -> None:
        def check() -> bool:
            # Clic dans une autre application : tout refermer, comme Spotlight seul
            if self._previewing() and not self._quicklook.is_active() and not self.is_active():
                self.set_visible(False)
                self._quicklook.close()
            return False

        GLib.timeout_add(250, check)

    def _cursor_at_end(self) -> bool:
        if self._entry.get_selection_bounds():
            return False
        return self._entry.get_position() >= len(self._entry.get_text())

    def _move_selection(self, delta: int) -> None:
        selectable_rows = sorted(self._row_to_result_idx.keys())
        if not selectable_rows:
            return
        selected = self._results_list.get_selected_row()
        if selected is None or selected.get_index() not in self._row_to_result_idx:
            target_row_idx = selectable_rows[0] if delta > 0 else selectable_rows[-1]
        else:
            pos = selectable_rows.index(selected.get_index())
            target_row_idx = selectable_rows[(pos + delta) % len(selectable_rows)]
        target = self._results_list.get_row_at_index(target_row_idx)
        if target is not None:
            self._results_list.select_row(target)

    # ------------------------------------------------------------------
    # Recherche avec anti-rebond et résultats par catégorie
    # ------------------------------------------------------------------

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._clear_error()
        self._sync_index_bar()
        token = self._new_search()
        query = entry.get_text().strip()

        # Filtre de dossier, chemin, champ vide et commandes sont instantanés ; les extensions
        # qui interrogent Internet attendent la fin de la frappe
        online = self._extension is not None and self._extension.key in ("dico", "web") and query
        if (self._extension is not None and not online) or self._browse_path is not None or not query or query.startswith(">") or (
            self._extension is None and parse_path_query(query)
        ):
            self._search_now(query, token)
            return

        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._run_debounced_search, query, token)

    def _new_search(self) -> int:
        """Périme les résultats affichés et annule la recherche en attente."""
        self._search_token += 1
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0
        return self._search_token

    def _search_now(self, query: str, token: int) -> None:
        if self._extension is not None:
            self._render_extension(query, token)
            return
        path_query = parse_path_query(query)
        if self._browse_path is not None and not query.startswith(("/", "~")):
            self._render_browse(query, token)
        elif path_query is not None:
            if self._browse_path is not None:
                self._reset_browse()
            self._search_path(query, *path_query)
        elif not query:
            self._show_recent_apps()
        else:
            self._run_search(query, token)

    def _sync_results_with_entry(self) -> None:
        """Relance la recherche si le texte a changé depuis les résultats affichés.

        `search-changed` est émis en différé : sans cela, Entrée juste après la
        frappe exécuterait un résultat de l'ancienne recherche.
        """
        query = self._entry.get_text().strip()
        if query != self._results_query:
            self._search_now(query, self._new_search())

    def _run_debounced_search(self, query: str, token: int) -> bool:
        self._debounce_id = 0
        if token != self._search_token:
            return False
        self._search_now(query, token)
        return False

    def _render_browse(self, query: str, token: int) -> None:
        """Affiche le contenu (déjà chargé) du dossier courant, filtré par la requête."""
        self._results_query = query
        path = self._browse_path
        if path is None:
            return
        results: list[SpotlightResult] = []
        if self._browse_error:
            results.append(SpotlightResult(
                kind="file",
                category="Erreur",
                title=self._browse_error,
                subtitle=display_path(path),
                badge="Erreur",
                icon_name="dialog-error-symbolic",
                payload=path,
                token=token,
            ))
        q = query.lower()
        for entry in self._browse_entries or []:
            if q not in entry.name.lower():
                continue
            results.append(SpotlightResult(
                kind="file",
                category="Contenu du dossier",
                title=display_text(entry.name),
                subtitle=display_path(entry.path),
                badge="Dossier" if entry.is_dir else "Fichier",
                icon_name=folder_icon_name(entry.path) if entry.is_dir else _file_icon(entry.name),
                payload=entry.path,
                usage_key=f"file:{entry.path}",
                token=token,
            ))
            if len(results) >= MAX_RESULTS:
                break
        self._render_results(results)

    # -- Chemin saisi ------------------------------------------------------

    def _search_path(self, query: str, folder: str, name: str) -> None:
        """Complète un chemin saisi, en ne listant le dossier qu'une fois."""
        key = (folder, name.startswith("."))
        if key != self._path_key:
            self._path_key = key
            self._path_listing = None

            def on_listed(entries: list[FolderEntry], err: str) -> bool:
                if key == self._path_key:
                    self._path_listing = (entries, err)
                    current = self._entry.get_text().strip()
                    parsed = parse_path_query(current)
                    if self._browse_path is None and parsed is not None and (parsed[0], parsed[1].startswith(".")) == key:
                        self._render_path(current, *parsed)
                return False

            list_folder_async(folder, on_listed, show_hidden=key[1])
        self._render_path(query, folder, name)

    def _render_path(self, query: str, folder: str, name: str) -> None:
        self._results_query = query
        token = self._new_search()
        if self._path_listing is None:
            self._render_results([])
            return
        entries, err = self._path_listing
        found = match_path_entries(entries, name)
        if not name and not err:
            found = [FolderEntry(os.path.basename(folder) or "/", folder, True), *found]
        results = [
            SpotlightResult(
                kind="path",
                category="Chemin",
                title=display_text(entry.name),
                subtitle=display_path(entry.path),
                badge="Dossier" if entry.is_dir else "Fichier",
                icon_name=folder_icon_name(entry.path) if entry.is_dir else _file_icon(entry.name),
                payload=entry.path,
                usage_key=f"file:{entry.path}",
                token=token,
            )
            for entry in found[:MAX_RESULTS]
        ]
        self._render_results(results or [self._web_result(query, token)])

    def _open_path(self, path: str) -> None:
        """Ouvre un dossier dans le Finder, ou un fichier avec son application."""
        if os.path.isdir(path) and self._on_open_folder is not None:
            self.set_visible(False)
            self._on_open_folder(path)
            return
        ok, err = open_with_default_app(path)
        if ok:
            self.set_visible(False)
        else:
            self._show_error(err)

    def _complete_path(self, res: SpotlightResult) -> bool:
        """Tab ou → : remplace le texte par le chemin choisi, comme dans un terminal."""
        is_dir = res.badge == "Dossier"
        text = display_path(res.payload).rstrip("/") + ("/" if is_dir else "")
        if text == self._entry.get_text():
            # Dossier déjà complété : passer à son premier élément
            if len(self._current_results) > 1 and res is self._current_results[0]:
                return self._complete_path(self._current_results[1])
            return True
        self._entry.set_text(text)
        self._entry.set_position(-1)
        self._sync_results_with_entry()
        return True

    @staticmethod
    def _web_result(query: str, token: int) -> SpotlightResult:
        return SpotlightResult(
            kind="web",
            category="Web",
            title=f"Rechercher « {query} » sur Google",
            subtitle="Ouvre le navigateur par défaut",
            badge="Google",
            icon_name="web-browser",
            payload=google_url(query),
            token=token,
        )

    def _show_recent_apps(self) -> None:
        self._search_token += 1
        token = self._search_token
        self._results_query = ""
        recent_keys = self._usage.recent_keys(prefix="app:", limit=5)
        recents: list[SpotlightResult] = []
        for key in recent_keys:
            path = key[4:]
            app = self._apps_by_path.get(path)
            if app is not None:
                recents.append(
                    SpotlightResult(
                        kind="app",
                        category="Applications récentes",
                        title=app.name,
                        subtitle=app.comment or app.desktop_path,
                        badge="Récent",
                        icon_name=app.icon_name,
                        payload=app.desktop_path,
                        usage_key=key,
                        token=token,
                    )
                )
        self._render_results(recents)

    def _run_search(self, query: str, token: int) -> None:
        if token != self._search_token:
            return
        self._results_query = query

        results: list[SpotlightResult] = []

        # 1. Commande shell (nécessite confirmation explicite)
        if query.startswith(">"):
            cmd = query[1:].strip()
            results = [self._extension_result(e, token) for e in find_extensions(cmd)]
            if cmd:
                results.append(self._command_result(cmd, token))
            self._render_results(results)
            return

        # 2. Calculatrice sécurisée AST
        calc_value = safe_calculate(query)
        if calc_value is not None:
            results.append(
                SpotlightResult(
                    kind="calc",
                    category="Calculs",
                    title=f"= {calc_value}",
                    subtitle=f"{query}  •  Entrée pour copier",
                    badge="Calcul",
                    icon_name="accessories-calculator-symbolic",
                    payload=calc_value,
                    token=token,
                )
            )

        # 3. Conversions d'unités
        conv_value = convert_units(query)
        if conv_value is not None:
            results.append(
                SpotlightResult(
                    kind="conv",
                    category="Conversions",
                    title=f"= {conv_value}",
                    subtitle=f"{query}  •  Entrée pour copier",
                    badge="Conversion",
                    icon_name="accessories-calculator-symbolic",
                    payload=conv_value,
                    token=token,
                )
            )

        # Devises et définitions : réponse seule, rien n'est envoyé à Google
        money, word = parse_money(query), parse_definition(query)
        if money is not None or word is not None:
            self._answer(query, token, money, word)
            return

        # 4. Extensions, puis actions système (confirmation explicite)
        results += [self._extension_result(e, token) for e in find_extensions(query, min_length=4)[:2]]
        results += [r for r in self._system_results(token) if fuzzy_score(query, r.title) >= 250]

        # 5. Applications classées par pertinence floue + fréquence d'usage
        scored_apps: list[tuple[int, DesktopApp]] = []
        for app in self._apps:
            s_name = relevant_score(query, app.name)
            s_blob = relevant_score(query, app.search_blob) // 2
            score = max(s_name, s_blob)
            if score > 0:
                score += self._usage.bonus(f"app:{app.desktop_path}")
                scored_apps.append((score, app))
        scored_apps.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
        for _, app in scored_apps[:MAX_APPS]:
            results.append(
                SpotlightResult(
                    kind="app",
                    category="Applications",
                    title=app.name,
                    subtitle=app.comment or app.desktop_path,
                    badge="App",
                    icon_name=app.icon_name,
                    payload=app.desktop_path,
                    usage_key=f"app:{app.desktop_path}",
                    token=token,
                )
            )

        # 6. Fichiers, cherchés hors du thread GTK, puis le Web en dernier
        suggestions: list[Suggestion] = []

        def show(hits: list) -> None:
            groups = split_hits(hits, max(0, MAX_LOCAL - len(results)))
            if hits and not hits[0].is_dir:  # la section du meilleur résultat passe en premier
                groups = groups[::-1]
            files = [self._file_result(hit, token) for group in groups for hit in group]
            shown = [*results, *files][:MAX_LOCAL]
            web = [self._web_result(query, token), *(self._suggestion_result(s, token) for s in suggestions[:MAX_SUGGESTIONS])]
            self._render_results([*shown, *web])

        if len(query) < 2:
            show([])
            return
        found: list[list] = []
        done = threading.Event()
        rendered = False

        def deliver() -> bool:
            if not rendered and token == self._search_token:
                show(found[0])
            return False

        def worker() -> None:
            found.append(self._find_files(query) if token == self._search_token else [])
            done.set()
            GLib.idle_add(deliver)

        threading.Thread(target=worker, daemon=True).start()
        if calc_value is None and conv_value is None:
            self._suggest(query, token, lambda new: (suggestions.extend(new), show(found[0]) if found else None))
        # L'index répond d'ordinaire en quelques millisecondes : l'attendre évite un affichage en deux temps
        if done.wait(FILES_WAIT):
            rendered = True
            show(found[0])
        elif results:
            self._render_results(results)

    # -- Extensions (« > ») ---------------------------------------------------

    @staticmethod
    def _extension_result(extension: Extension, token: int, category_name: str = "Extensions", badge: str = "Extension") -> SpotlightResult:
        return SpotlightResult(kind="ext", category=category_name, title=extension.label, subtitle=extension.description,
                               badge=badge, icon_name=extension.icon, payload=extension.key, token=token)

    @staticmethod
    def _command_result(cmd: str, token: int) -> SpotlightResult:
        return SpotlightResult(kind="cmd", category="Commandes", title=f"Exécuter : {cmd}",
                               subtitle="Confirmation demandée avant lancement dans le terminal", badge="Commande",
                               icon_name="utilities-terminal-symbolic", payload=cmd, token=token)

    @staticmethod
    def _system_results(token: int) -> list[SpotlightResult]:
        return [
            SpotlightResult(kind="system", category="Actions système", title=label, subtitle=desc, badge="Système",
                            icon_name=icon_name, payload="|".join(cmd), token=token)
            for label, desc, icon_name, cmd in _SYSTEM_ACTIONS
        ]

    def _enter_extension(self, key: str, text: str = "") -> None:
        if self._extension is None:
            self._ext_origin = self._entry.get_text()
        self._reset_browse()
        self._extension = extension = get_extension(key)
        parent = f"{get_extension(UNITS).label}  ›  " if key.startswith(f"{UNITS}:") else ""
        self._browse_lbl.set_text(f"{parent}{extension.label}")
        self._browse_bar.set_visible(True)
        self._entry.set_placeholder_text(extension.placeholder)
        self._set_query(text)

    def _set_query(self, text: str) -> None:
        self._entry.set_text(text)
        self._entry.grab_focus()
        self._entry.set_position(-1)
        self._sync_index_bar()
        self._search_now(text.strip(), self._new_search())

    def _reset_extension(self) -> None:
        self._extension = None
        self._browse_bar.set_visible(False)
        self._entry.set_placeholder_text("Recherche Spotlight")

    def _leave_extension(self) -> None:
        """Revient au convertisseur depuis une catégorie, sinon à la recherche de départ."""
        if self._extension is not None and self._extension.key.startswith(f"{UNITS}:"):
            self._enter_extension(UNITS)
            return
        self._reset_extension()
        self._clear_error()
        self._set_query(self._ext_origin)

    def _go_up(self) -> None:
        if self._extension is not None:
            self._leave_extension()
        else:
            self._browse_up()

    def _render_extension(self, query: str, token: int) -> None:
        self._results_query = query
        extension = self._extension
        key, label = extension.key, extension.label
        hint = [self._info(label, extension.placeholder, extension.description, token)]
        if key == "presse":
            results = self._clipboard_results(query, token)
        elif key == UNITS:
            results = [self._extension_result(e, token, "Que convertir ?", "Choisir") for e in find_categories(query)]
            results = results or [self._info(label, "Aucune catégorie de ce nom", "Effacez le texte pour voir la liste", token)]
        elif key.startswith(f"{UNITS}:"):
            self._render_units(key.partition(":")[2], query, token)
            return
        elif key == "systeme":
            results = [r for r in self._system_results(token) if not query or fuzzy_score(query, r.title) > 0]
        elif not query:
            results = hint
        elif key == "calcul":
            value = safe_calculate(query)
            results = hint if value is None else [self._copy_result("calc", label, value, f"{query}  •  Entrée pour copier", token)]
        elif key == "terminal":
            results = [self._command_result(query, token)]
        elif key == "dico":
            self._answer(query, token, None, query)
            return
        else:
            results = [self._web_result(query, token)]
            self._suggest(query, token, lambda found: self._render_results(
                [self._web_result(query, token), *(self._suggestion_result(s, token) for s in found[: MAX_RESULTS - 1])]))
        self._render_results(results)

    @staticmethod
    def _copy_result(kind: str, category_name: str, text: str, subtitle: str, token: int) -> SpotlightResult:
        return SpotlightResult(kind=kind, category=category_name, title=f"= {text}" if kind == "calc" else text, subtitle=subtitle,
                               badge="Copier", icon_name="accessories-calculator-symbolic", payload=text, token=token)

    def _render_units(self, key: str, query: str, token: int) -> None:
        """Convertisseur : choix de l'unité de départ, puis la valeur dans toutes les autres."""
        group = category(key)
        measure = split_measure(query)
        value, unit_text, target_text = measure or (1.0, query, "")
        if key == MONEY:
            code = currency_code(unit_text)
            source = code and next((u for u in group.units if currency_code(u.symbol) == code), None)
        else:
            code, source = None, find_unit(group.units, unit_text)
        if measure is None or not (source or code):
            # Pas encore d'unité complète : proposer celles qui correspondent
            results = [
                SpotlightResult(kind="unit", category=f"{group.label} — unité de départ", title=f"{unit.name} ({unit.symbol})",
                                subtitle=f"Convertir {format_number(value)} {unit.symbol}", badge="Choisir", icon_name=group.icon,
                                payload=f"{format_number(value)} {unit.symbol}", token=token)
                for unit in matching_units(group.units, unit_text)
            ]
            self._render_results(results or [self._info(group.label, "Unité inconnue", f"Exemple : {group.example}", token)])
            return

        targets = [u for u in group.units if u != source]
        if target_text:
            exact = find_unit(group.units, target_text)
            targets = [exact] if exact is not None else matching_units(tuple(targets), target_text)
        heading = f"{format_number(value)} {source.symbol if source else code} ="
        if key != MONEY:
            results = [
                self._copy_result("unit-value", heading, f"{format_number(convert(value, source, unit))} {unit.symbol}", unit.name, token)
                for unit in targets
            ]
            self._render_results(results or [self._info(group.label, "Unité inconnue", f"Exemple : {group.example}", token)])
            return

        wanted = [(currency_code(u.symbol), u.name) for u in targets]
        other = currency_code(target_text) if target_text else None
        if other is not None:  # devise précise, même absente de la liste
            wanted = [(other, next((u.name for u in group.units if currency_code(u.symbol) == other), other))]
        self._render_results([self._info(group.label, "Recherche des taux…", heading, token)])

        def work() -> list[SpotlightResult]:
            results = []
            rates = load_rates_sync()
            for target, name in wanted:
                answer = convert_money_sync(MoneyQuery(value, code, target), rates=rates) if rates else None
                if answer is None:
                    return [self._info(group.label, "Taux de change indisponible", "Vérifiez la connexion à Internet", token)]
                results.append(self._copy_result("unit-value", heading, answer[0], f"{name}  •  {answer[1]}", token))
            return results or [self._info(group.label, "Devise inconnue", f"Exemple : {group.example}", token)]

        def deliver(results: list[SpotlightResult]) -> bool:
            if token == self._search_token:
                self._render_results(results)
            return False

        threading.Thread(target=lambda: GLib.idle_add(deliver, work()), daemon=True).start()

    @staticmethod
    def _info(category: str, title: str, subtitle: str, token: int) -> SpotlightResult:
        return SpotlightResult(kind="info", category=category, title=title, subtitle=subtitle, badge="",
                               icon_name="dialog-information-symbolic", payload="", token=token)

    def _clipboard_results(self, words: str, token: int) -> list[SpotlightResult]:
        category = "Presse-papiers"
        if not self._settings["clipboard_history"]:
            return [self._info(category, "L'historique est désactivé", "À activer dans Réglages › Recherche", token)]
        found = self._clipboard.search(words)
        if not found:
            hint = "Aucun texte copié ne correspond" if words else "Aucun texte copié depuis l'ouverture de Fila"
            return [self._info(category, hint, "Copiez du texte dans n'importe quelle application", token)]
        shown = [
            SpotlightResult(kind="copy", category=category, title=one_line(text), subtitle="Entrée pour copier à nouveau",
                            badge="Texte", icon_name="edit-paste-symbolic", payload=text, token=token)
            for text in found[: MAX_RESULTS - 1]
        ]
        shown.append(SpotlightResult(
            kind="clear-copies", category="Historique", title="Effacer l'historique", subtitle="Oublie tous les textes copiés",
            badge="", icon_name="edit-clear-all-symbolic", payload="", token=token))
        return shown

    def _answer(self, query: str, token: int, money: Optional[MoneyQuery], word: Optional[str]) -> None:
        """Taux de change ou définition, demandés dans un thread."""
        category = "Conversions" if money is not None else "Définition"
        self._render_results([self._info(category, "Recherche…", query, token), self._web_result(query, token)])

        def work() -> list[SpotlightResult]:
            if money is not None:
                answer = convert_money_sync(money)
                if answer is None:
                    return [self._info(category, "Taux de change indisponible", "Vérifiez la connexion à Internet", token)]
                return [SpotlightResult(kind="conv", category=category, title=f"= {answer[0]}", subtitle=f"{answer[1]}  •  Entrée pour copier",
                                        badge="Devise", icon_name="accessories-calculator-symbolic", payload=answer[0], token=token)]
            senses = define_sync(word)
            if senses is None:
                return [self._info(category, "Dictionnaire indisponible", "Vérifiez la connexion à Internet", token)]
            if not senses:
                return [self._info(category, f"Aucune définition pour « {word} »", "Vérifiez l'orthographe", token)]
            return [SpotlightResult(kind="def", category=category, title=f"{word} — {part.lower()}", subtitle=sense, badge="Wiktionnaire",
                                    icon_name="accessories-dictionary-symbolic", payload=word_url(word), token=token)
                    for part, sense in senses]

        def deliver(results: list[SpotlightResult]) -> bool:
            if token == self._search_token:
                self._render_results([*results, self._web_result(query, token)])
            return False

        threading.Thread(target=lambda: GLib.idle_add(deliver, work()), daemon=True).start()

    def _suggest(self, query: str, token: int, on_ready: Callable[[list[Suggestion]], object]) -> None:
        """Demande des suggestions à Google, sauf si le réglage est coupé."""
        if self._settings is None or not self._settings["web_suggestions"]:
            return

        def deliver(found: list[Suggestion]) -> bool:
            if found and token == self._search_token:
                on_ready(found)
            return False

        def worker() -> None:
            time.sleep(SUGGEST_DELAY)
            if token == self._search_token:
                GLib.idle_add(deliver, fetch_suggestions_sync(query))

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _suggestion_result(suggestion: Suggestion, token: int) -> SpotlightResult:
        return SpotlightResult(
            kind="web",
            category="Web",
            title=suggestion.text,
            subtitle="Ouvrir le site" if suggestion.url else "Recherche Google",
            badge="Site" if suggestion.url else "Google",
            icon_name="web-browser" if suggestion.url else "system-search-symbolic",
            payload=suggestion.url or google_url(suggestion.text),
            token=token,
        )

    def _find_files(self, query: str) -> list:
        """Dossiers et fichiers correspondants, les plus utilisés d'abord. Exécuté dans un thread."""
        limit, hidden = 60, query.startswith(".")
        hits = search_index(query, limit=limit, show_hidden=hidden)
        if hits is None:  # pas encore d'index sur disque
            hits = self._file_index.search(query, limit=limit) if self._file_index.ready else []
        elif len(hits) >= limit:  # liste tronquée : un genre a pu évincer l'autre
            for only_dirs in (True, False):
                if sum(hit.is_dir == only_dirs for hit in hits) < MAX_RESULTS:
                    known = {hit.path for hit in hits}
                    more = search_index(query, limit=MAX_RESULTS, show_hidden=hidden, only_dirs=only_dirs) or []
                    hits += [hit for hit in more if hit.path not in known]
        hits.sort(key=lambda hit: -self._usage.bonus(f"file:{hit.path}"))
        return hits

    @staticmethod
    def _file_result(hit, token: int) -> SpotlightResult:
        return SpotlightResult(
            kind="file",
            category="Dossiers" if hit.is_dir else "Fichiers",
            title=display_text(hit.name),
            subtitle=display_path(hit.path),
            badge="Dossier" if hit.is_dir else "Fichier",
            icon_name=folder_icon_name(hit.path) if hit.is_dir else _file_icon(hit.name),
            payload=hit.path,
            usage_key=f"file:{hit.path}",
            token=token,
        )

    def _render_results(self, results: list[SpotlightResult]) -> None:
        # Préserver la sélection courante si l'élément est toujours présent
        prev_key: Optional[tuple[str, str]] = None
        selected = self._results_list.get_selected_row()
        if selected is not None:
            prev_idx = self._row_to_result_idx.get(selected.get_index())
            if prev_idx is not None and 0 <= prev_idx < len(self._current_results):
                pr = self._current_results[prev_idx]
                prev_key = (pr.kind, pr.payload)

        self._current_results = results[:MAX_RESULTS]
        self._row_to_result_idx.clear()

        row = self._results_list.get_row_at_index(0)
        while row is not None:
            self._results_list.remove(row)
            row = self._results_list.get_row_at_index(0)

        if not self._current_results:
            self._sep.set_visible(False)
            self._results_list.set_visible(False)
            return

        last_category: Optional[str] = None
        row_idx = 0
        target_row_idx: Optional[int] = None

        for res_idx, res in enumerate(self._current_results):
            if res.category != last_category:
                last_category = res.category
                hdr_row = Gtk.ListBoxRow()
                hdr_row.set_selectable(False)
                hdr_row.set_activatable(False)
                hdr_row.add_css_class("spotlight-section-row")
                hdr_lbl = Gtk.Label(label=res.category, xalign=0)
                hdr_lbl.add_css_class("spotlight-section-title")
                hdr_row.set_child(hdr_lbl)
                self._results_list.append(hdr_row)
                row_idx += 1

            lrow = Gtk.ListBoxRow()
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            if res.kind == "app":
                icon = app_icon_image(_app_gicon(res.icon_name), 24)
            else:
                icon = Gtk.Image(icon_name=res.icon_name, pixel_size=24)
            hbox.append(icon)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            title_lbl = Gtk.Label(label=res.title, xalign=0)
            title_lbl.add_css_class("spotlight-answer" if res.kind in ("calc", "conv") else "spotlight-result-title")
            title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            sub_lbl = Gtk.Label(label=res.subtitle, xalign=0)
            sub_lbl.add_css_class("spotlight-result-sub")
            sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            if res.kind == "def":
                sub_lbl.set_wrap(True)
                sub_lbl.set_lines(3)
                sub_lbl.set_max_width_chars(60)
            text_box.append(title_lbl)
            text_box.append(sub_lbl)
            hbox.append(text_box)

            badge_lbl = Gtk.Label(label=res.badge)
            badge_lbl.add_css_class("spotlight-badge")
            badge_lbl.set_valign(Gtk.Align.CENTER)
            hbox.append(badge_lbl)
            if res.kind == "file" and res.badge == "Fichier":
                eye = Gtk.Button(icon_name="view-reveal-symbolic", tooltip_text="Aperçu (Tab)", valign=Gtk.Align.CENTER, focus_on_click=False)
                eye.add_css_class("flat")
                eye.connect("clicked", lambda _b, r=lrow: (self._results_list.select_row(r), self._preview_selected()))
                hbox.append(eye)

            lrow.set_child(hbox)
            self._results_list.append(lrow)
            self._row_to_result_idx[row_idx] = res_idx
            if target_row_idx is None:
                target_row_idx = row_idx
            if prev_key is not None and (res.kind, res.payload) == prev_key:
                target_row_idx = row_idx
            row_idx += 1

        self._sep.set_visible(True)
        self._results_list.set_visible(True)

        if target_row_idx is not None:
            target_row = self._results_list.get_row_at_index(target_row_idx)
            if target_row is not None:
                self._results_list.select_row(target_row)

    # ------------------------------------------------------------------
    # Exécution & confirmations explicites
    # ------------------------------------------------------------------

    def _show_error(self, message: str) -> None:
        self._error_label.set_text(message)
        self._error_label.set_visible(True)
        self.present()

    def _clear_error(self) -> None:
        self._error_label.set_text("")
        self._error_label.set_visible(False)

    def _on_entry_activate(self, _entry: Gtk.SearchEntry) -> None:
        self._execute_selected()

    def _on_row_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        """Clic sur un résultat : même effet qu'Entrée."""
        # Le clic a pris le focus : le rendre au champ pour pouvoir continuer à taper
        self._entry.get_delegate().grab_focus_without_selecting()
        # Le second clic d'un double-clic toucherait la liste que le premier vient d'afficher
        now = GLib.get_monotonic_time()
        elapsed, self._last_click = now - self._last_click, now
        if elapsed < self.get_settings().get_property("gtk-double-click-time") * 1000:
            return
        idx = self._row_to_result_idx.get(row.get_index())
        if idx is not None and 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx])

    def _execute_selected(self, open_in_finder: bool = False) -> None:
        self._sync_results_with_entry()
        if not self._current_results:
            typed = parse_path_query(self._entry.get_text())
            if self._browse_path is None and typed is not None:
                # Entrée avant la fin du listage : ouvrir le chemin tel qu'il est écrit
                self._open_path(os.path.join(*typed) if typed[1] else typed[0])
                return
            # Dossier vide : Entrée ouvre le dossier parcouru lui-même
            if (
                self._browse_path is not None
                and self._browse_entries is not None
                and not self._results_query
                and self._on_open_folder is not None
            ):
                path = self._browse_path
                self.set_visible(False)
                self._on_open_folder(path)
            return
        selected = self._results_list.get_selected_row()
        if selected is None:
            idx = 0
        else:
            idx = self._row_to_result_idx.get(selected.get_index(), 0)
        if 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx], open_in_finder=open_in_finder)

    def _browse_into_selected(self) -> bool:
        """Entre dans le dossier sélectionné (Tab / →). False si ce n'est pas un dossier."""
        self._sync_results_with_entry()
        selected = self._results_list.get_selected_row()
        if selected is None:
            return False
        idx = self._row_to_result_idx.get(selected.get_index())
        if idx is None or idx >= len(self._current_results):
            return False
        res = self._current_results[idx]
        if res.kind in ("ext", "unit"):
            self._run_result(res)
            return True
        if res.kind == "path":
            return self._complete_path(res)
        if res.kind != "file" or res.payload == self._browse_path or not os.path.isdir(res.payload):
            return False
        self._enter_browse(res.payload)
        return True

    def _enter_browse(self, path: str) -> None:
        """Active le mode navigation sur le dossier `path`."""
        if self._browse_path is None:
            self._browse_origin_query = self._entry.get_text()
        self._browse_path = path
        self._browse_entries = None
        self._browse_error = ""
        self._browse_token += 1
        browse_token = self._browse_token
        self._browse_lbl.set_text(f"📁  {display_path(path)}")
        self._browse_bar.set_visible(True)
        self._entry.set_text("")
        self._entry.grab_focus()
        self._render_browse("", self._new_search())

        def on_listed(entries: list[FolderEntry], err: str) -> bool:
            # Ignorer un dossier quitté pendant son chargement
            if browse_token == self._browse_token:
                self._browse_entries = entries
                self._browse_error = err
                self._render_browse(self._entry.get_text().strip(), self._new_search())
            return False

        list_folder_async(path, on_listed)

    def _browse_up(self) -> None:
        """Remonte d'un niveau dans la navigation."""
        if self._browse_path is None:
            return
        parent = os.path.dirname(self._browse_path)
        if parent == self._browse_path or not parent:
            self._exit_browse()
            return
        self._enter_browse(parent)

    def _reset_browse(self) -> None:
        self._browse_path = None
        self._browse_entries = None
        self._browse_error = ""
        self._browse_token += 1
        self._browse_bar.set_visible(False)

    def _exit_browse(self) -> None:
        """Quitte la navigation et rétablit la recherche de départ."""
        self._reset_browse()
        self._clear_error()
        self._entry.set_text(self._browse_origin_query)
        self._entry.grab_focus()
        self._entry.set_position(-1)
        self._search_now(self._browse_origin_query.strip(), self._new_search())

    def _confirm_action(self, title: str, message: str, confirm_label: str, on_confirm: Callable[[], None]) -> None:
        self._confirm_open = True
        dialog = MacDialog(self, title, 400)
        dialog.connect("close-request", lambda _w: (setattr(self, "_confirm_open", False), False)[1])
        dialog.body.append(Gtk.Label(label=message, xalign=0, wrap=True))
        dialog.add_buttons(
            push_button("Annuler", dialog.close),
            push_button(confirm_label, lambda: (dialog.close(), on_confirm()), "suggested-action"),
        )
        dialog.present()

    def _run_result(self, res: SpotlightResult, open_in_finder: bool = False) -> None:
        # Ne jamais exécuter un résultat périmé
        if res.token != self._search_token:
            return
        self._clear_error()

        if res.kind == "info":
            return
        if res.kind == "clear-copies":
            self._clipboard.clear()
            self._search_now(self._entry.get_text().strip(), self._new_search())
            return
        if res.kind == "ext":
            self._enter_extension(res.payload)
            return
        if res.kind == "unit":
            self._set_query(res.payload)
            # La valeur reste sélectionnée : taper un autre nombre la remplace
            self._entry.select_region(0, res.payload.rfind(" "))
            return
        if res.kind in ("calc", "conv", "copy", "unit-value"):
            display = Gdk.Display.get_default()
            if display is not None:
                display.get_clipboard().set(res.payload)
                self.set_visible(False)
            else:
                self._show_error("Impossible d'accéder au presse-papiers système.")
        elif res.kind == "cmd":
            self._confirm_action(
                title="Exécuter une commande",
                message=f"Voulez-vous exécuter cette commande dans un terminal ?\n\n{res.payload}",
                confirm_label="Exécuter",
                on_confirm=lambda: self._launch_cmd(res.payload),
            )
        elif res.kind == "system":
            cmd_parts = res.payload.split("|")
            self._confirm_action(
                title=res.title,
                message=f"Confirmer l'action système : {res.title} ?",
                confirm_label="Confirmer",
                on_confirm=lambda: self._launch_system(cmd_parts, res.title),
            )
        elif res.kind == "path":
            if res.usage_key:
                self._usage.record(res.usage_key)
            self._open_path(os.path.dirname(res.payload) if open_in_finder and not os.path.isdir(res.payload) else res.payload)
        elif res.kind in ("web", "def"):
            try:
                Gio.AppInfo.launch_default_for_uri(res.payload, None)
                self.set_visible(False)
            except GLib.Error as exc:
                self._show_error(f"Impossible d'ouvrir le navigateur : {exc.message}")
        elif res.kind == "app":
            try:
                app_info = Gio.DesktopAppInfo.new_from_filename(res.payload)
                if app_info is None:
                    self._show_error(f"Application invalide : {res.title}")
                    return
                app_info.launch([], None)
                if res.usage_key:
                    self._usage.record(res.usage_key)
                self.set_visible(False)
            except Exception as exc:
                self._show_error(f"Échec du lancement de {res.title} : {exc}")
        elif res.kind == "file":
            if res.usage_key:
                self._usage.record(res.usage_key)
            if open_in_finder:
                # Ctrl+Entrée : ouvrir dans le Finder
                target = res.payload if os.path.isdir(res.payload) else os.path.dirname(res.payload)
                self.set_visible(False)
                if self._on_open_folder is not None:
                    self._on_open_folder(target)
                return
            if os.path.isdir(res.payload) and self._browse_path is None:
                # Entrée sur un dossier hors mode browse → entrer dedans
                self._enter_browse(res.payload)
            elif os.path.isdir(res.payload) and self._on_open_folder is not None:
                # En mode browse, Entrée sur un dossier → ouvrir dans le Finder
                self.set_visible(False)
                self._on_open_folder(res.payload)
            else:
                ok, err = open_with_default_app(res.payload)
                if ok:
                    self.set_visible(False)
                else:
                    self._show_error(err)

    def _launch_cmd(self, cmd: str) -> None:
        ok, err = run_command_in_terminal(cmd)
        if ok:
            self.set_visible(False)
        else:
            self._show_error(err)

    def _launch_system(self, cmd_parts: list[str], label: str) -> None:
        try:
            subprocess.Popen(cmd_parts, start_new_session=True)
            self.set_visible(False)
        except Exception as exc:
            self._show_error(f"Impossible d'exécuter « {label} » : {exc}")
