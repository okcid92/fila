"""
spotlight_window.py — Lanceur rapide flottant inspiré de macOS Spotlight.

Capacités en temps réel (limitées aux 8 meilleurs résultats) :
- Applications installées (.desktop dans /usr/share/applications et ~/.local/share/applications)
- Calculatrice sécurisée via le module `ast` (sans `eval()`)
- Recherche rapide de fichiers locaux dans ~ (ignore les dossiers cachés)
- Commandes rapides préfixées par `>` exécutées dans un terminal
"""

from __future__ import annotations

import ast
import configparser
import math
import operator
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from file_ops import open_with_default_app, run_command_in_terminal

MAX_RESULTS = 8
MAX_FILE_SCAN_DEPTH = 4
IGNORED_DIRS = {
    ".git",
    ".cache",
    ".config",
    ".local",
    ".mozilla",
    ".npm",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}

# Opérateurs autorisés pour la calculatrice AST sécurisée
_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_SAFE_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": round,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "floor": math.floor,
    "ceil": math.ceil,
}

_SAFE_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}

_MATH_HINT_RE = re.compile(r"^[\d\s+\-*/()%.,^a-zA-Z_]+$")


def safe_calculate(expression: str) -> Optional[str]:
    """Évalue une expression mathématique via AST de façon sécurisée."""
    raw = expression.strip()
    if not raw or len(raw) > 120:
        return None
    if not _MATH_HINT_RE.match(raw):
        return None
    # Éviter de considérer un simple mot ou un seul nombre comme un calcul
    if not any(ch in raw for ch in "+-*/%(") and not any(fn in raw for fn in _SAFE_FUNCS):
        return None

    normalized = raw.replace("^", "**").replace(",", ".")

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in _SAFE_CONSTS:
            return _SAFE_CONSTS[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("Exposant trop grand")
            return float(_BIN_OPS[type(node.op)](left, right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return float(_UNARY_OPS[type(node.op)](_eval(node.operand)))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _SAFE_FUNCS
            and not node.keywords
        ):
            args = [_eval(arg) for arg in node.args]
            return float(_SAFE_FUNCS[node.func.id](*args))
        raise ValueError("Expression non autorisée")

    try:
        tree = ast.parse(normalized, mode="eval")
        value = _eval(tree)
        if math.isnan(value) or math.isinf(value):
            return None
        if abs(value - round(value)) < 1e-12:
            return str(int(round(value)))
        return f"{value:.10g}"
    except Exception:
        return None


@dataclass
class DesktopApp:
    """Entrée d'application issue d'un fichier .desktop."""

    name: str
    comment: str
    icon_name: str
    desktop_path: str
    search_blob: str


@dataclass
class SpotlightResult:
    """Résultat unifié affiché dans la liste Spotlight."""

    kind: str  # "calc" | "cmd" | "app" | "file"
    title: str
    subtitle: str
    badge: str
    icon_name: str
    payload: str


def _scan_desktop_apps() -> list[DesktopApp]:
    """Scanne les fichiers .desktop système et utilisateur."""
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
            if section.get("NoDisplay", "").lower() == "true":
                continue
            if section.get("Hidden", "").lower() == "true":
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
            search_blob = f"{name} {comment} {keywords} {desktop_file.stem}".lower()

            apps.append(
                DesktopApp(
                    name=name,
                    comment=comment,
                    icon_name=icon_name,
                    desktop_path=str(desktop_file),
                    search_blob=search_blob,
                )
            )

    apps.sort(key=lambda a: a.name.lower())
    return apps


def _search_home_files(query: str, cancel_event: threading.Event, limit: int = MAX_RESULTS) -> list[SpotlightResult]:
    """Recherche rapide de fichiers dans ~ en ignorant les dossiers cachés."""
    q = query.lower()
    home = str(Path.home())
    results: list[SpotlightResult] = []
    home_depth = home.rstrip(os.sep).count(os.sep)

    for root, dirs, files in os.walk(home, topdown=True):
        if cancel_event.is_set():
            return []

        depth = root.rstrip(os.sep).count(os.sep) - home_depth
        if depth >= MAX_FILE_SCAN_DEPTH:
            dirs[:] = []
        else:
            # Ignorer dossiers cachés et dossiers lourds
            dirs[:] = [
                d for d in dirs if not d.startswith(".") and d not in IGNORED_DIRS
            ]

        for dname in dirs:
            if q in dname.lower():
                full = os.path.join(root, dname)
                results.append(
                    SpotlightResult(
                        kind="file",
                        title=dname,
                        subtitle=full.replace(home, "~", 1),
                        badge="Dossier",
                        icon_name="folder-symbolic",
                        payload=full,
                    )
                )
                if len(results) >= limit:
                    return results

        for fname in files:
            if fname.startswith("."):
                continue
            if q in fname.lower():
                full = os.path.join(root, fname)
                results.append(
                    SpotlightResult(
                        kind="file",
                        title=fname,
                        subtitle=full.replace(home, "~", 1),
                        badge="Fichier",
                        icon_name="text-x-generic-symbolic",
                        payload=full,
                    )
                )
                if len(results) >= limit:
                    return results

    return results


class SpotlightWindow(Gtk.ApplicationWindow):
    """Fenêtre flottante sans bordure inspirée de macOS Spotlight."""

    def __init__(
        self,
        app: Gtk.Application,
        dark_theme: bool = False,
        on_open_folder: Optional[Callable[[str], None]] = None,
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
        if dark_theme:
            self.add_css_class("dark-theme")

        self._on_open_folder = on_open_folder
        self._apps: list[DesktopApp] = []
        self._current_results: list[SpotlightResult] = []
        self._search_cancel = threading.Event()
        self._search_token = 0
        self._allow_focus_hide = False

        self._build_ui()
        self._bind_events()

        # Indexation initiale des applications .desktop en arrière-plan
        threading.Thread(target=self._load_apps_bg, daemon=True).start()

    def _build_ui(self) -> None:
        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        shell.add_css_class("spotlight-shell")
        shell.set_size_request(620, -1)
        self.set_child(shell)

        # Barre de saisie principale
        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        search_icon = Gtk.Image.new_from_icon_name("system-search-symbolic")
        search_icon.set_pixel_size(22)
        search_icon.set_margin_start(10)
        search_icon.set_opacity(0.65)
        entry_row.append(search_icon)

        self._entry = Gtk.SearchEntry()
        self._entry.add_css_class("spotlight-entry")
        self._entry.set_placeholder_text("Applications, fichiers, calculs ou > commande…")
        self._entry.set_hexpand(True)
        self._entry.connect("search-changed", self._on_search_changed)
        self._entry.connect("activate", self._on_entry_activate)
        entry_row.append(self._entry)

        shell.append(entry_row)

        # Séparateur + liste des résultats (masqués quand vide)
        self._sep = Gtk.Box()
        self._sep.add_css_class("spotlight-separator")
        self._sep.set_visible(False)
        shell.append(self._sep)

        self._results_list = Gtk.ListBox()
        self._results_list.add_css_class("spotlight-results")
        self._results_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._results_list.connect("row-activated", self._on_row_activated)
        self._results_list.set_visible(False)
        shell.append(self._results_list)

    def _bind_events(self) -> None:
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        # Masquer Spotlight en cas de perte de focus
        self.connect("notify::is-active", self._on_active_changed)

    def _load_apps_bg(self) -> None:
        apps = _scan_desktop_apps()
        GLib.idle_add(self._set_apps, apps)

    def _set_apps(self, apps: list[DesktopApp]) -> bool:
        self._apps = apps
        return False

    def show_spotlight(self) -> None:
        """Affiche Spotlight, réinitialise le champ et donne le focus."""
        self._allow_focus_hide = False
        self._entry.set_text("")
        self._clear_results()
        self.set_default_size(640, -1)
        self.present()
        self._entry.grab_focus()

        # Laisser le gestionnaire de fenêtres finir le focus avant d'activer l'auto-hide
        def enable_hide() -> bool:
            self._allow_focus_hide = True
            return False

        GLib.timeout_add(300, enable_hide)

    def toggle(self) -> None:
        if self.get_visible():
            self.set_visible(False)
        else:
            self.show_spotlight()

    def set_dark_theme(self, enabled: bool) -> None:
        if enabled:
            self.add_css_class("dark-theme")
        else:
            self.remove_css_class("dark-theme")

    def _on_active_changed(self, _win: Gtk.Window, _pspec: object) -> None:
        if self._allow_focus_hide and not self.is_active() and self.get_visible():
            self.set_visible(False)

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.set_visible(False)
            return True

        if keyval == Gdk.KEY_Down:
            self._move_selection(1)
            return True
        if keyval == Gdk.KEY_Up:
            self._move_selection(-1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._execute_selected()
            return True
        return False

    def _move_selection(self, delta: int) -> None:
        count = len(self._current_results)
        if count == 0:
            return
        selected = self._results_list.get_selected_row()
        if selected is None:
            idx = 0 if delta > 0 else count - 1
        else:
            idx = (selected.get_index() + delta) % count
        target = self._results_list.get_row_at_index(idx)
        if target is not None:
            self._results_list.select_row(target)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        self._search_cancel.set()
        self._search_token += 1
        token = self._search_token

        if not query:
            self._clear_results()
            return

        instant_results: list[SpotlightResult] = []

        # 1. Commande rapide préfixée par '>'
        if query.startswith(">"):
            cmd = query[1:].strip()
            if cmd:
                instant_results.append(
                    SpotlightResult(
                        kind="cmd",
                        title=f"Exécuter : {cmd}",
                        subtitle="Ouvrir dans le terminal",
                        badge="Commande",
                        icon_name="utilities-terminal-symbolic",
                        payload=cmd,
                    )
                )
            self._render_results(instant_results)
            return

        # 2. Calculatrice intégrée sécurisée (AST)
        calc_value = safe_calculate(query)
        if calc_value is not None:
            instant_results.append(
                SpotlightResult(
                    kind="calc",
                    title=f"= {calc_value}",
                    subtitle=f"{query}  •  Entrée pour copier le résultat",
                    badge="Calcul",
                    icon_name="accessories-calculator-symbolic",
                    payload=calc_value,
                )
            )

        # 3. Applications installées (.desktop)
        q_low = query.lower()
        app_matches: list[SpotlightResult] = []
        # Prioriser celles qui commencent par la requête
        starts = [a for a in self._apps if a.name.lower().startswith(q_low)]
        contains = [a for a in self._apps if a not in starts and q_low in a.search_blob]
        for app in (starts + contains)[:MAX_RESULTS]:
            app_matches.append(
                SpotlightResult(
                    kind="app",
                    title=app.name,
                    subtitle=app.comment or app.desktop_path,
                    badge="App",
                    icon_name=app.icon_name,
                    payload=app.desktop_path,
                )
            )

        combined = (instant_results + app_matches)[:MAX_RESULTS]
        self._render_results(combined)

        # 4. Recherche de fichiers locaux en arrière-plan (si au moins 2 caractères)
        if len(query) >= 2 and len(combined) < MAX_RESULTS:
            remaining = MAX_RESULTS - len(combined)
            cancel = threading.Event()
            self._search_cancel = cancel

            def file_worker() -> None:
                found = _search_home_files(query, cancel, limit=remaining)
                if not cancel.is_set() and found:
                    GLib.idle_add(self._append_file_results, token, combined, found)

            threading.Thread(target=file_worker, daemon=True).start()

    def _append_file_results(
        self,
        token: int,
        base_results: list[SpotlightResult],
        file_results: list[SpotlightResult],
    ) -> bool:
        if token != self._search_token:
            return False
        self._render_results((base_results + file_results)[:MAX_RESULTS])
        return False

    def _clear_results(self) -> None:
        self._current_results = []
        row = self._results_list.get_row_at_index(0)
        while row is not None:
            self._results_list.remove(row)
            row = self._results_list.get_row_at_index(0)
        self._sep.set_visible(False)
        self._results_list.set_visible(False)

    def _render_results(self, results: list[SpotlightResult]) -> None:
        self._current_results = results[:MAX_RESULTS]

        row = self._results_list.get_row_at_index(0)
        while row is not None:
            self._results_list.remove(row)
            row = self._results_list.get_row_at_index(0)

        if not self._current_results:
            self._sep.set_visible(False)
            self._results_list.set_visible(False)
            return

        for res in self._current_results:
            lrow = Gtk.ListBoxRow()
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

            icon = Gtk.Image.new_from_icon_name(res.icon_name)
            icon.set_pixel_size(24)
            hbox.append(icon)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            title_lbl = Gtk.Label(label=res.title, xalign=0)
            title_lbl.add_css_class("spotlight-result-title")
            title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            sub_lbl = Gtk.Label(label=res.subtitle, xalign=0)
            sub_lbl.add_css_class("spotlight-result-sub")
            sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            text_box.append(title_lbl)
            text_box.append(sub_lbl)
            hbox.append(text_box)

            badge_lbl = Gtk.Label(label=res.badge)
            badge_lbl.add_css_class("spotlight-badge")
            badge_lbl.set_valign(Gtk.Align.CENTER)
            hbox.append(badge_lbl)

            lrow.set_child(hbox)
            self._results_list.append(lrow)

        self._sep.set_visible(True)
        self._results_list.set_visible(True)

        first = self._results_list.get_row_at_index(0)
        if first is not None:
            self._results_list.select_row(first)

    def _on_entry_activate(self, _entry: Gtk.SearchEntry) -> None:
        self._execute_selected()

    def _on_row_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        idx = row.get_index()
        if 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx])

    def _execute_selected(self) -> None:
        if not self._current_results:
            return
        row = self._results_list.get_selected_row()
        idx = row.get_index() if row is not None else 0
        if 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx])

    def _run_result(self, res: SpotlightResult) -> None:
        self.set_visible(False)

        if res.kind == "calc":
            display = Gdk.Display.get_default()
            if display is not None:
                display.get_clipboard().set(res.payload)
        elif res.kind == "cmd":
            run_command_in_terminal(res.payload)
        elif res.kind == "app":
            try:
                app_info = Gio.DesktopAppInfo.new_from_filename(res.payload)
                if app_info is not None:
                    app_info.launch([], None)
            except Exception:
                pass
        elif res.kind == "file":
            if os.path.isdir(res.payload) and self._on_open_folder is not None:
                self._on_open_folder(res.payload)
            else:
                open_with_default_app(res.payload)
