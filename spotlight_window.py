"""
spotlight_window.py — Lanceur rapide flottant inspiré de macOS Spotlight.

Capacités :
- Index de fichiers locaux en arrière-plan (`FileIndex`) + anti-rebond (90 ms)
- Classement flou pondéré par la fréquence et la récence d'usage (`UsageStore`)
- Sections par catégorie : Calculs, Conversions, Commandes, Actions système, Applications, Fichiers
- Applications récentes affichées à l'ouverture (champ vide)
- Calculatrice sécurisée AST (`calculator.py`)
- Conversions d'unités exactes (`spotlight_index.convert_units`)
- Actions système avec confirmation explicite
- Commandes `>` exécutées uniquement après validation explicite
- Résultats périmés jamais exécutables (jeton de génération)
- Sélection conservée lorsque les résultats de fichiers arrivent
- Aucune erreur avalée en silence
"""

from __future__ import annotations

import configparser
import os
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from calculator import safe_calculate
from file_ops import open_with_default_app, run_command_in_terminal
from spotlight_index import FileIndex, UsageStore, convert_units, fuzzy_score
from x11_window import position_window_top_center_x11

MAX_RESULTS = 8
DEBOUNCE_MS = 90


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


_SYSTEM_ACTIONS: list[tuple[str, str, str, list[str]]] = [
    ("Verrouiller l'écran", "Verrouille la session Xfce", "system-lock-screen-symbolic", ["xflock4"]),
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


class SpotlightWindow(Gtk.ApplicationWindow):
    """Fenêtre flottante sans bordure inspirée de macOS Spotlight."""

    def __init__(
        self,
        app: Gtk.Application,
        dark_theme: bool = False,
        on_open_folder: Optional[Callable[[str], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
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
        self._on_quit = on_quit
        self._dark_theme = dark_theme

        self._apps: list[DesktopApp] = []
        self._apps_by_path: dict[str, DesktopApp] = {}
        self._file_index = FileIndex()
        self._usage = UsageStore()

        self._current_results: list[SpotlightResult] = []
        self._row_to_result_idx: dict[int, int] = {}
        self._search_token = 0
        self._debounce_id = 0
        self._allow_focus_hide = False
        self._confirm_open = False
        # Navigation dossier (Tab/→ pour entrer, ←/Backspace pour remonter)
        self._browse_path: Optional[str] = None

        self._build_ui()
        self._bind_events()

        # Indexation initiale en arrière-plan (apps + fichiers locaux)
        threading.Thread(target=self._load_apps_bg, daemon=True).start()
        self._file_index.rebuild_async()

    def _build_ui(self) -> None:
        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        shell.add_css_class("spotlight-shell")
        shell.set_size_request(620, -1)
        self.set_child(shell)

        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        search_icon = Gtk.Image.new_from_icon_name("system-search-symbolic")
        search_icon.set_pixel_size(22)
        search_icon.set_margin_start(10)
        search_icon.set_opacity(0.65)
        entry_row.append(search_icon)

        self._entry = Gtk.SearchEntry()
        self._entry.add_css_class("spotlight-entry")
        self._entry.set_placeholder_text("Applications, fichiers, calculs, conversions ou > commande…")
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
        self._browse_bar.add_css_class("spotlight-separator")
        self._browse_bar.set_margin_start(10)
        self._browse_bar.set_margin_end(10)
        self._browse_bar.set_margin_top(4)
        self._browse_bar.set_margin_bottom(2)
        self._browse_lbl = Gtk.Label(label="", xalign=0, hexpand=True)
        self._browse_lbl.add_css_class("meta-dim")
        self._browse_lbl.set_ellipsize(3)
        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text("Remonter (← ou Retour arrière)")
        back_btn.connect("clicked", lambda _b: self._browse_up())
        self._browse_bar.append(back_btn)
        self._browse_bar.append(self._browse_lbl)
        self._browse_bar.set_visible(False)
        shell.append(self._browse_bar)

        self._results_list = Gtk.ListBox()
        self._results_list.add_css_class("spotlight-results")
        self._results_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._results_list.set_activate_on_single_click(False)
        self._results_list.connect("row-activated", self._on_row_activated)
        self._results_list.set_visible(False)
        shell.append(self._results_list)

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

    def _load_apps_bg(self) -> None:
        apps = _scan_desktop_apps()
        GLib.idle_add(self._set_apps, apps)

    def _set_apps(self, apps: list[DesktopApp]) -> bool:
        self._apps = apps
        self._apps_by_path = {a.desktop_path: a for a in apps}
        return False

    def _position_top_center(self) -> None:
        """Applique le centrage X11 (python3-xlib) après mapping de la fenêtre."""
        self.set_default_size(640, -1)

        def apply_x11() -> bool:
            if self.get_visible():
                position_window_top_center_x11("Spotlight", 640, 90)
            return False

        GLib.timeout_add(30, apply_x11)

    def show_spotlight(self) -> None:
        self._allow_focus_hide = False
        self._confirm_open = False
        self._clear_error()
        self._browse_path = None
        self._browse_bar.set_visible(False)
        self._entry.set_text("")
        self._show_recent_apps()
        self._position_top_center()
        self.present()
        self._entry.grab_focus()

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
        self._dark_theme = enabled
        if enabled:
            self.add_css_class("dark-theme")
        else:
            self.remove_css_class("dark-theme")

    def _on_active_changed(self, _win: Gtk.Window, _pspec: object) -> None:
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
            if self._browse_path is not None:
                self._browse_up()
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
        # Tab ou → : entrer dans le dossier sélectionné
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_Right):
            self._browse_into_selected()
            return True
        # ← ou Backspace (hors saisie) : remonter d'un niveau
        if keyval in (Gdk.KEY_Left, Gdk.KEY_BackSpace) and self._browse_path is not None:
            self._browse_up()
            return True
        return False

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
        self._search_token += 1
        token = self._search_token

        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = 0

        query = entry.get_text().strip()

        # En mode navigation : filtrer le contenu du dossier courant
        if self._browse_path is not None:
            if not query:
                self._show_browse_contents(self._browse_path, token)
            else:
                self._run_browse_search(query, token)
            return

        if not query:
            self._show_recent_apps()
            return

        # Les commandes, calculs et conversions sont instantanés
        if query.startswith(">"):
            self._run_search(query, token)
            return

        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._run_debounced_search, query, token)

    def _run_debounced_search(self, query: str, token: int) -> bool:
        self._debounce_id = 0
        if token != self._search_token:
            return False
        self._run_search(query, token)
        return False

    def _run_browse_search(self, query: str, token: int) -> None:
        """Filtre le contenu du dossier courant selon la requête."""
        if self._browse_path is None:
            return
        results: list[SpotlightResult] = []
        q = query.lower()
        try:
            entries = sorted(os.scandir(self._browse_path), key=lambda e: (not e.is_dir(), e.name.lower()))
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if q and q not in entry.name.lower():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                results.append(SpotlightResult(
                    kind="file",
                    category="Contenu du dossier",
                    title=entry.name,
                    subtitle=entry.path.replace(str(Path.home()), "~", 1),
                    badge="Dossier" if is_dir else "Fichier",
                    icon_name="folder-symbolic" if is_dir else "text-x-generic-symbolic",
                    payload=entry.path,
                    usage_key=f"file:{entry.path}",
                    token=token,
                ))
                if len(results) >= MAX_RESULTS:
                    break
        except PermissionError:
            pass
        self._render_results(results)

    def _show_recent_apps(self) -> None:
        self._search_token += 1
        token = self._search_token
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

        results: list[SpotlightResult] = []

        # 1. Commande shell (nécessite confirmation explicite)
        if query.startswith(">"):
            cmd = query[1:].strip()
            if cmd:
                results.append(
                    SpotlightResult(
                        kind="cmd",
                        category="Commandes",
                        title=f"Exécuter : {cmd}",
                        subtitle="Confirmation demandée avant lancement dans le terminal",
                        badge="Commande",
                        icon_name="utilities-terminal-symbolic",
                        payload=cmd,
                        token=token,
                    )
                )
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

        # 4. Actions système (confirmation explicite)
        for label, desc, icon_name, cmd in _SYSTEM_ACTIONS:
            score = fuzzy_score(query, label)
            if score >= 250:
                results.append(
                    SpotlightResult(
                        kind="system",
                        category="Actions système",
                        title=label,
                        subtitle=desc,
                        badge="Système",
                        icon_name=icon_name,
                        payload="|".join(cmd),
                        token=token,
                    )
                )

        # 5. Applications classées par pertinence floue + fréquence d'usage
        scored_apps: list[tuple[int, DesktopApp]] = []
        for app in self._apps:
            s_name = fuzzy_score(query, app.name)
            s_blob = fuzzy_score(query, app.search_blob) // 2
            score = max(s_name, s_blob)
            if score > 0:
                score += self._usage.bonus(f"app:{app.desktop_path}")
                scored_apps.append((score, app))
        scored_apps.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
        for _, app in scored_apps[:MAX_RESULTS]:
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

        # 6. Fichiers depuis l'index en mémoire (instantané, non bloquant)
        remaining = max(0, MAX_RESULTS - len(results))
        if len(query) >= 2 and remaining > 0 and self._file_index.ready:
            home = str(Path.home())
            for fitem in self._file_index.search(query, limit=remaining, usage=self._usage):
                results.append(
                    SpotlightResult(
                        kind="file",
                        category="Fichiers",
                        title=fitem.name,
                        subtitle=fitem.path.replace(home, "~", 1),
                        badge="Dossier" if fitem.is_dir else "Fichier",
                        icon_name="folder-symbolic" if fitem.is_dir else "text-x-generic-symbolic",
                        payload=fitem.path,
                        usage_key=f"file:{fitem.path}",
                        token=token,
                    )
                )

        self._render_results(results[:MAX_RESULTS])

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
                hdr_lbl = Gtk.Label(label=res.category.upper(), xalign=0)
                hdr_lbl.add_css_class("spotlight-section-title")
                hdr_row.set_child(hdr_lbl)
                self._results_list.append(hdr_row)
                row_idx += 1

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
        idx = self._row_to_result_idx.get(row.get_index())
        if idx is not None and 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx])

    def _execute_selected(self, open_in_finder: bool = False) -> None:
        if not self._current_results:
            return
        selected = self._results_list.get_selected_row()
        if selected is None:
            idx = 0
        else:
            idx = self._row_to_result_idx.get(selected.get_index(), 0)
        if 0 <= idx < len(self._current_results):
            self._run_result(self._current_results[idx], open_in_finder=open_in_finder)

    def _browse_into_selected(self) -> None:
        """Entre dans le dossier sélectionné (Tab / →)."""
        if not self._current_results:
            return
        selected = self._results_list.get_selected_row()
        if selected is None:
            return
        idx = self._row_to_result_idx.get(selected.get_index())
        if idx is None or idx >= len(self._current_results):
            return
        res = self._current_results[idx]
        if res.kind == "file" and os.path.isdir(res.payload):
            self._enter_browse(res.payload)

    def _enter_browse(self, path: str) -> None:
        """Active le mode navigation sur le dossier `path`."""
        self._browse_path = path
        home = str(Path.home())
        display = path.replace(home, "~", 1)
        self._browse_lbl.set_text(f"📁  {display}")
        self._browse_bar.set_visible(True)
        self._entry.set_text("")
        self._search_token += 1
        self._show_browse_contents(path, self._search_token)

    def _browse_up(self) -> None:
        """Remonte d'un niveau dans la navigation."""
        if self._browse_path is None:
            return
        parent = os.path.dirname(self._browse_path)
        if parent == self._browse_path or not parent:
            self._browse_path = None
            self._browse_bar.set_visible(False)
            self._show_recent_apps()
            return
        self._enter_browse(parent)

    def _show_browse_contents(self, path: str, token: int) -> None:
        """Affiche le contenu d'un dossier dans la liste Spotlight."""
        results: list[SpotlightResult] = []
        try:
            entries = sorted(os.scandir(path), key=lambda e: (not e.is_dir(), e.name.lower()))
            for entry in entries[:MAX_RESULTS]:
                if entry.name.startswith("."):
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
                results.append(SpotlightResult(
                    kind="file",
                    category="Contenu du dossier",
                    title=entry.name,
                    subtitle=entry.path.replace(str(Path.home()), "~", 1),
                    badge="Dossier" if is_dir else "Fichier",
                    icon_name="folder-symbolic" if is_dir else "text-x-generic-symbolic",
                    payload=entry.path,
                    usage_key=f"file:{entry.path}",
                    token=token,
                ))
        except PermissionError:
            results.append(SpotlightResult(
                kind="file",
                category="Erreur",
                title="Permission refusée",
                subtitle=path,
                badge="Erreur",
                icon_name="dialog-error-symbolic",
                payload=path,
                token=token,
            ))
        self._render_results(results)

    def _confirm_action(self, title: str, message: str, confirm_label: str, on_confirm: Callable[[], None]) -> None:
        self._confirm_open = True
        dialog = Gtk.Window(title=title, transient_for=self, modal=True, default_width=400, resizable=False)
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)
        box.append(Gtk.Label(label=message, xalign=0, wrap=True))

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Annuler")
        ok_btn = Gtk.Button(label=confirm_label)
        ok_btn.add_css_class("suggested-action")

        def close_dlg() -> None:
            self._confirm_open = False
            dialog.close()

        cancel_btn.connect("clicked", lambda _b: close_dlg())
        ok_btn.connect("clicked", lambda _b: (close_dlg(), on_confirm()))
        dialog.connect("close-request", lambda _w: (setattr(self, "_confirm_open", False), False)[1])

        btns.append(cancel_btn)
        btns.append(ok_btn)
        box.append(btns)
        dialog.set_child(box)
        dialog.present()

    def _run_result(self, res: SpotlightResult, open_in_finder: bool = False) -> None:
        # Ne jamais exécuter un résultat périmé
        if res.token != self._search_token:
            return
        self._clear_error()

        if res.kind in ("calc", "conv"):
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
