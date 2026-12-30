"""
finder_window.py — Gestionnaire de fichiers GTK4 inspiré du Finder de macOS.

Fonctionnalités MVP :
- Barre latérale d'accès rapide (Accueil, Bureau, Documents, Téléchargements, Images, /)
- HeaderBar avec Précédent/Suivant, fil d'Ariane cliquable, sélecteur Colonnes/Liste,
  recherche locale en temps réel et bascule de thème clair/sombre.
- Vue en colonnes (Miller Columns) en cascade avec panneau de métadonnées fichier.
- Vue liste épurée.
- Quick Look (touche Espace), double-clic/Entrée pour ouvrir, menu contextuel complet.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from file_ops import (
    clipboard,
    create_folder_async,
    format_mtime,
    format_permissions,
    format_size,
    get_file_gicon,
    get_mime_type,
    open_terminal_in,
    open_with_default_app,
    paste_clipboard_async,
    rename_item_async,
    trash_item_async,
)
from quicklook import QuickLookWindow


@dataclass
class DirEntryInfo:
    """Métadonnées légères d'une entrée de dossier pour l'affichage rapide."""

    name: str
    path: str
    is_dir: bool
    is_symlink: bool
    size: int
    mtime: float
    mode: int
    error: Optional[str] = None


def _get_sidebar_places() -> list[tuple[str, str, str]]:
    """Retourne la liste (libellé, icône, chemin) des raccourcis de la barre latérale."""
    home = str(Path.home())

    def xdg_or_fallback(user_dir_enum: GLib.UserDirectory, fallback_name: str) -> str:
        resolved = GLib.get_user_special_dir(user_dir_enum)
        if resolved and os.path.isdir(resolved):
            return resolved
        candidate = os.path.join(home, fallback_name)
        return candidate if os.path.isdir(candidate) else home

    return [
        ("Accueil", "user-home-symbolic", home),
        ("Bureau", "user-desktop-symbolic", xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DESKTOP, "Desktop")),
        ("Documents", "folder-documents-symbolic", xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DOCUMENTS, "Documents")),
        ("Téléchargements", "folder-download-symbolic", xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DOWNLOAD, "Downloads")),
        ("Images", "folder-pictures-symbolic", xdg_or_fallback(GLib.UserDirectory.DIRECTORY_PICTURES, "Pictures")),
        ("Système /", "drive-harddisk-symbolic", "/"),
    ]


def _scan_directory(path: str) -> tuple[list[DirEntryInfo], Optional[str]]:
    """Lit le contenu d'un dossier en triant dossiers puis fichiers (gère PermissionError)."""
    entries: list[DirEntryInfo] = []
    try:
        with os.scandir(path) as it:
            for de in it:
                name = de.name
                # Masquer les fichiers cachés par défaut sauf recherche
                if name.startswith("."):
                    continue
                try:
                    is_sym = de.is_symlink()
                    is_dir = de.is_dir(follow_symlinks=True)
                    st = de.stat(follow_symlinks=True)
                    entries.append(
                        DirEntryInfo(
                            name=name,
                            path=de.path,
                            is_dir=is_dir,
                            is_symlink=is_sym,
                            size=st.st_size,
                            mtime=st.st_mtime,
                            mode=st.st_mode,
                        )
                    )
                except (PermissionError, OSError):
                    entries.append(
                        DirEntryInfo(
                            name=name,
                            path=de.path,
                            is_dir=False,
                            is_symlink=False,
                            size=0,
                            mtime=0.0,
                            mode=0,
                            error="Inaccessible",
                        )
                    )
    except PermissionError:
        return [], "Permission refusée pour ouvrir ce dossier."
    except FileNotFoundError:
        return [], "Dossier introuvable."
    except OSError as exc:
        return [], f"Erreur de lecture : {exc.strerror or exc}"

    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return entries, None


class FinderWindow(Gtk.ApplicationWindow):
    """Fenêtre principale du gestionnaire de fichiers Finder."""

    def __init__(
        self,
        app: Gtk.Application,
        initial_path: Optional[str] = None,
        on_toggle_spotlight: Optional[Callable[[], None]] = None,
        dark_theme: bool = False,
    ) -> None:
        super().__init__(
            application=app,
            title="Finder — Kali macOS Suite",
            default_width=1160,
            default_height=700,
        )
        self.add_css_class("mac-window")
        self._dark_theme = dark_theme
        if dark_theme:
            self.add_css_class("dark-theme")

        self._on_toggle_spotlight = on_toggle_spotlight
        self._quicklook: Optional[QuickLookWindow] = None

        self._current_dir: str = str(Path(initial_path or Path.home()).resolve())
        self._selected_path: Optional[str] = None
        self._view_mode: str = "columns"  # "columns" | "list"
        self._search_query: str = ""

        # Historique de navigation Précédent / Suivant
        self._history: list[str] = [self._current_dir]
        self._history_index: int = 0

        # État des colonnes Miller : liste de (dir_path, column_widget, list_box)
        self._miller_columns: list[tuple[str, Gtk.Widget, Gtk.ListBox]] = []
        self._preview_widget: Optional[Gtk.Widget] = None

        # Protection contre les courses asynchrones
        self._dir_load_token = 0

        # Popover contextuel réutilisable
        self._active_popover: Optional[Gtk.Popover] = None

        self._build_headerbar()
        self._build_body()
        self._bind_keyboard_shortcuts()

        # Chargement initial
        self._navigate_to(self._current_dir, push_history=False)

    # ------------------------------------------------------------------
    # Construction de l'interface
    # ------------------------------------------------------------------

    def _build_headerbar(self) -> None:
        header = Gtk.HeaderBar()
        header.add_css_class("mac-headerbar")
        header.set_show_title_buttons(True)
        self.set_titlebar(header)

        # Navigation Précédent / Suivant
        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self._back_btn.set_tooltip_text("Précédent")
        self._back_btn.connect("clicked", self._on_back_clicked)
        nav_box.append(self._back_btn)

        self._fwd_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        self._fwd_btn.set_tooltip_text("Suivant")
        self._fwd_btn.connect("clicked", self._on_forward_clicked)
        nav_box.append(self._fwd_btn)
        header.pack_start(nav_box)

        # Fil d'Ariane cliquable (centré en zone titre)
        breadcrumb_scroll = Gtk.ScrolledWindow()
        breadcrumb_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        breadcrumb_scroll.set_hexpand(True)
        breadcrumb_scroll.set_min_content_width(240)
        self._breadcrumb_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._breadcrumb_box.add_css_class("breadcrumb-bar")
        self._breadcrumb_box.set_valign(Gtk.Align.CENTER)
        breadcrumb_scroll.set_child(self._breadcrumb_box)
        header.set_title_widget(breadcrumb_scroll)

        # Contrôles à droite : sélecteur de vue, recherche, thème, spotlight
        right_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        view_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        view_box.add_css_class("linked")

        self._cols_btn = Gtk.ToggleButton()
        self._cols_btn.set_child(Gtk.Image.new_from_icon_name("view-column-symbolic"))
        self._cols_btn.set_tooltip_text("Vue en colonnes (Miller Columns)")
        self._cols_btn.set_active(True)
        self._cols_btn.connect("toggled", self._on_view_toggle, "columns")
        view_box.append(self._cols_btn)

        self._list_btn = Gtk.ToggleButton()
        self._list_btn.set_child(Gtk.Image.new_from_icon_name("view-list-symbolic"))
        self._list_btn.set_tooltip_text("Vue en liste")
        self._list_btn.set_group(self._cols_btn)
        self._list_btn.connect("toggled", self._on_view_toggle, "list")
        view_box.append(self._list_btn)

        right_box.append(view_box)

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.add_css_class("mac-search")
        self._search_entry.set_placeholder_text("Filtrer ce dossier…")
        self._search_entry.set_width_chars(18)
        self._search_entry.connect("search-changed", self._on_search_changed)
        right_box.append(self._search_entry)

        new_folder_btn = Gtk.Button.new_from_icon_name("folder-new-symbolic")
        new_folder_btn.set_tooltip_text("Nouveau dossier (Ctrl+Shift+N)")
        new_folder_btn.connect("clicked", lambda _b: self._prompt_new_folder(self._current_dir))
        right_box.append(new_folder_btn)

        if self._on_toggle_spotlight is not None:
            spot_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
            spot_btn.set_tooltip_text("Ouvrir Spotlight (Ctrl+Espace)")
            spot_btn.connect("clicked", lambda _b: self._on_toggle_spotlight())
            right_box.append(spot_btn)

        self._theme_btn = Gtk.Button.new_from_icon_name(
            "weather-clear-symbolic" if self._dark_theme else "weather-clear-night-symbolic"
        )
        self._theme_btn.set_tooltip_text("Basculer thème clair / sombre")
        self._theme_btn.connect("clicked", self._on_toggle_theme)
        right_box.append(self._theme_btn)

        header.pack_end(right_box)

    def _build_body(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(outer)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True, hexpand=True)
        paned.set_position(210)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)
        outer.append(paned)

        # ---- Barre latérale ----
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar.add_css_class("mac-sidebar")
        sidebar.set_size_request(190, -1)

        fav_lbl = Gtk.Label(label="Favoris", xalign=0)
        fav_lbl.add_css_class("sidebar-section-title")
        sidebar.append(fav_lbl)

        self._sidebar_list = Gtk.ListBox()
        self._sidebar_list.add_css_class("sidebar-list")
        self._sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._sidebar_rows: dict[str, Gtk.ListBoxRow] = {}

        for label, icon_name, path in _get_sidebar_places():
            row = Gtk.ListBoxRow()
            row.target_path = path  # type: ignore[attr-defined]
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            img = Gtk.Image.new_from_icon_name(icon_name)
            img.set_pixel_size(16)
            lbl = Gtk.Label(label=label, xalign=0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            box.append(img)
            box.append(lbl)
            row.set_child(box)
            self._sidebar_list.append(row)
            self._sidebar_rows[path] = row

        self._sidebar_list.connect("row-selected", self._on_sidebar_row_selected)
        sidebar.append(self._sidebar_list)
        paned.set_start_child(sidebar)

        # ---- Zone principale (Stack : Colonnes / Liste) ----
        self._content_stack = Gtk.Stack(vexpand=True, hexpand=True)
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content_stack.set_transition_duration(120)

        # Vue Miller Columns
        self._miller_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._miller_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._miller_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0, vexpand=True)
        self._miller_box.add_css_class("miller-columns-container")
        self._miller_scroll.set_child(self._miller_box)
        self._content_stack.add_named(self._miller_scroll, "columns")

        # Vue Liste
        list_wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0, vexpand=True, hexpand=True)
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header_row.add_css_class("list-header-bar")
        col_name = Gtk.Label(label="Nom", xalign=0, hexpand=True)
        col_mod = Gtk.Label(label="Modifié", xalign=0)
        col_mod.set_size_request(140, -1)
        col_size = Gtk.Label(label="Taille", xalign=1)
        col_size.set_size_request(95, -1)
        col_type = Gtk.Label(label="Type", xalign=0)
        col_type.set_size_request(130, -1)
        for w in (col_name, col_mod, col_size, col_type):
            header_row.append(w)
        list_wrapper.append(header_row)

        list_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        list_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._list_box = Gtk.ListBox()
        self._list_box.add_css_class("finder-list-view")
        self._list_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._list_box.connect("row-selected", self._on_list_row_selected)
        self._list_box.connect("row-activated", self._on_list_row_activated)
        list_scroll.set_child(self._list_box)
        list_wrapper.append(list_scroll)

        # Clic droit sur la zone vide de la vue liste
        bg_click = Gtk.GestureClick(button=3)
        bg_click.connect("pressed", self._on_background_right_click)
        list_scroll.add_controller(bg_click)

        self._content_stack.add_named(list_wrapper, "list")
        paned.set_end_child(self._content_stack)

        # ---- Barre d'état ----
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        status_bar.add_css_class("status-bar")
        self._status_label = Gtk.Label(label="", xalign=0, hexpand=True)
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        status_bar.append(self._status_label)

        hint_lbl = Gtk.Label(label="Espace : Quick Look  •  Entrée : Ouvrir  •  Clic droit : Actions", xalign=1)
        status_bar.append(hint_lbl)
        outer.append(status_bar)

    def _bind_keyboard_shortcuts(self) -> None:
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    # ------------------------------------------------------------------
    # Thème & raccourcis clavier
    # ------------------------------------------------------------------

    def _on_toggle_theme(self, _btn: Gtk.Button) -> None:
        self._dark_theme = not self._dark_theme
        if self._dark_theme:
            self.add_css_class("dark-theme")
            self._theme_btn.set_icon_name("weather-clear-symbolic")
        else:
            self.remove_css_class("dark-theme")
            self._theme_btn.set_icon_name("weather-clear-night-symbolic")
        if self._quicklook is not None:
            self._quicklook.set_dark_theme(self._dark_theme)

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)

        # Ctrl+Espace : déclencher Spotlight
        if ctrl and keyval == Gdk.KEY_space and self._on_toggle_spotlight:
            self._on_toggle_spotlight()
            return True

        # Ne pas intercepter les touches quand l'utilisateur tape dans la recherche
        focus = self.get_focus()
        if focus is self._search_entry or (isinstance(focus, Gtk.Text) and focus.get_parent() is self._search_entry):
            if keyval == Gdk.KEY_Escape:
                self._search_entry.set_text("")
                self.set_focus(None)
                return True
            return False

        if keyval == Gdk.KEY_space:
            self._toggle_quicklook()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self._selected_path:
                self._activate_path(self._selected_path)
                return True
        if ctrl and shift and keyval in (Gdk.KEY_N, Gdk.KEY_n):
            self._prompt_new_folder(self._current_dir)
            return True
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self._search_entry.grab_focus()
            return True
        if ctrl and keyval in (Gdk.KEY_c, Gdk.KEY_C) and self._selected_path:
            clipboard.set_copy([self._selected_path])
            self._set_status(f"Copié : {Path(self._selected_path).name}")
            return True
        if ctrl and keyval in (Gdk.KEY_x, Gdk.KEY_X) and self._selected_path:
            clipboard.set_cut([self._selected_path])
            self._set_status(f"Coupé : {Path(self._selected_path).name}")
            return True
        if ctrl and keyval in (Gdk.KEY_v, Gdk.KEY_V) and clipboard.has_items():
            self._paste_into(self._current_dir)
            return True
        if keyval == Gdk.KEY_Delete and self._selected_path:
            self._trash_target(self._selected_path)
            return True
        if keyval == Gdk.KEY_F2 and self._selected_path:
            self._prompt_rename(self._selected_path)
            return True
        if keyval == Gdk.KEY_F5:
            self._refresh_current_view()
            return True
        return False

    # ------------------------------------------------------------------
    # Navigation & Fil d'Ariane
    # ------------------------------------------------------------------

    def _update_nav_buttons(self) -> None:
        self._back_btn.set_sensitive(self._history_index > 0)
        self._fwd_btn.set_sensitive(self._history_index < len(self._history) - 1)

    def _on_back_clicked(self, _btn: Gtk.Button) -> None:
        if self._history_index > 0:
            self._history_index -= 1
            self._navigate_to(self._history[self._history_index], push_history=False)

    def _on_forward_clicked(self, _btn: Gtk.Button) -> None:
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            self._navigate_to(self._history[self._history_index], push_history=False)

    def _on_sidebar_row_selected(
        self,
        _listbox: Gtk.ListBox,
        row: Optional[Gtk.ListBoxRow],
    ) -> None:
        if row is None:
            return
        target = getattr(row, "target_path", None)
        if target and os.path.abspath(target) != os.path.abspath(self._current_dir):
            self._navigate_to(target, push_history=True)

    def _sync_sidebar_selection(self, path: str) -> None:
        norm = os.path.abspath(path)
        for sidebar_path, row in self._sidebar_rows.items():
            if os.path.abspath(sidebar_path) == norm:
                self._sidebar_list.select_row(row)
                return
        self._sidebar_list.unselect_all()

    def _update_breadcrumb(self, path: str) -> None:
        child = self._breadcrumb_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._breadcrumb_box.remove(child)
            child = nxt

        p = Path(os.path.abspath(path))
        parts = p.parts
        accum = Path("/")

        for idx, part in enumerate(parts):
            if idx == 0:
                accum = Path("/")
                label = "/"
            else:
                accum = accum / part
                label = part

            btn = Gtk.Button(label=label)
            btn.add_css_class("breadcrumb-segment")
            if idx == len(parts) - 1:
                btn.add_css_class("current")
            target_str = str(accum)
            btn.connect("clicked", lambda _b, t=target_str: self._navigate_to(t, push_history=True))
            self._breadcrumb_box.append(btn)

            if idx < len(parts) - 1:
                sep = Gtk.Label(label="›")
                sep.add_css_class("breadcrumb-sep")
                self._breadcrumb_box.append(sep)

    def _on_view_toggle(self, btn: Gtk.ToggleButton, mode: str) -> None:
        if not btn.get_active():
            return
        self._view_mode = mode
        self._content_stack.set_visible_child_name(mode)
        self._refresh_current_view()

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        self._search_query = entry.get_text().strip().lower()
        self._refresh_current_view()

    def _navigate_to(self, path: str, push_history: bool = True) -> None:
        abs_path = os.path.abspath(path)
        self._current_dir = abs_path
        self._selected_path = None

        if push_history:
            # Tronquer le futur si on navigue depuis le milieu de l'historique
            self._history = self._history[: self._history_index + 1]
            if not self._history or self._history[-1] != abs_path:
                self._history.append(abs_path)
                self._history_index = len(self._history) - 1

        self._update_nav_buttons()
        self._update_breadcrumb(abs_path)
        self._sync_sidebar_selection(abs_path)
        self._set_status(abs_path)
        self._refresh_current_view()

    def _refresh_current_view(self) -> None:
        if self._view_mode == "columns":
            self._rebuild_miller_from_path(self._current_dir)
        else:
            self._load_list_view(self._current_dir)

    def _set_status(self, text: str) -> None:
        self._status_label.set_text(text)

    # ------------------------------------------------------------------
    # Vue en Colonnes (Miller Columns)
    # ------------------------------------------------------------------

    def _clear_miller_columns_from(self, index: int) -> None:
        while len(self._miller_columns) > index:
            _, widget, _ = self._miller_columns.pop()
            self._miller_box.remove(widget)
        self._remove_preview_column()

    def _remove_preview_column(self) -> None:
        if self._preview_widget is not None:
            self._miller_box.remove(self._preview_widget)
            self._preview_widget = None

    def _rebuild_miller_from_path(self, target_dir: str) -> None:
        """Construit les colonnes Miller en partant d'une racine logique (Accueil ou /)."""
        self._dir_load_token += 1
        token = self._dir_load_token
        self._clear_miller_columns_from(0)

        abs_target = os.path.abspath(target_dir)
        home = os.path.abspath(str(Path.home()))

        chain: list[str] = []
        if abs_target == home:
            chain = [home]
        elif abs_target.startswith(home + os.sep):
            chain = [home]
            rel_parts = Path(abs_target).relative_to(home).parts
            cur = Path(home)
            for part in rel_parts:
                cur = cur / part
                chain.append(str(cur))
        else:
            p = Path(abs_target)
            cur = Path("/")
            chain.append("/")
            for part in p.parts[1:]:
                cur = cur / part
                chain.append(str(cur))

        for idx, col_path in enumerate(chain):
            highlight = chain[idx + 1] if idx + 1 < len(chain) else None
            self._append_miller_column(col_path, highlight_path=highlight, token=token)

        self._scroll_miller_right()

    def _append_miller_column(
        self,
        dir_path: str,
        highlight_path: Optional[str] = None,
        token: Optional[int] = None,
    ) -> None:
        col_index = len(self._miller_columns)

        col_scroll = Gtk.ScrolledWindow(vexpand=True)
        col_scroll.add_css_class("miller-column")
        col_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        col_scroll.set_min_content_width(235)
        col_scroll.set_size_request(235, -1)

        listbox = Gtk.ListBox()
        listbox.add_css_class("miller-list")
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.col_index = col_index  # type: ignore[attr-defined]
        listbox.dir_path = dir_path  # type: ignore[attr-defined]

        placeholder = Gtk.Label(label="Chargement…")
        placeholder.add_css_class("empty-state-label")
        placeholder.set_margin_top(24)
        listbox.append(placeholder)

        col_scroll.set_child(listbox)

        # Clic droit sur le fond de la colonne
        bg_click = Gtk.GestureClick(button=3)
        bg_click.connect("pressed", lambda g, n, x, y, d=dir_path: self._show_context_menu(col_scroll, x, y, None, d))
        col_scroll.add_controller(bg_click)

        self._miller_box.append(col_scroll)
        self._miller_columns.append((dir_path, col_scroll, listbox))

        expected_token = token if token is not None else self._dir_load_token
        search_q = self._search_query if os.path.abspath(dir_path) == os.path.abspath(self._current_dir) else ""

        def loader() -> None:
            entries, err = _scan_directory(dir_path)
            GLib.idle_add(
                self._populate_miller_column,
                expected_token,
                listbox,
                dir_path,
                entries,
                err,
                highlight_path,
                search_q,
            )

        threading.Thread(target=loader, daemon=True).start()

    def _populate_miller_column(
        self,
        token: int,
        listbox: Gtk.ListBox,
        dir_path: str,
        entries: list[DirEntryInfo],
        error: Optional[str],
        highlight_path: Optional[str],
        search_q: str,
    ) -> bool:
        if token != self._dir_load_token:
            return False

        # Vider le placeholder
        row = listbox.get_row_at_index(0)
        while row is not None:
            listbox.remove(row)
            row = listbox.get_row_at_index(0)

        if error:
            err_lbl = Gtk.Label(label=error, wrap=True, xalign=0.5)
            err_lbl.add_css_class("permission-error-label")
            err_lbl.set_margin_top(20)
            err_lbl.set_margin_start(12)
            err_lbl.set_margin_end(12)
            listbox.append(err_lbl)
            return False

        filtered = [e for e in entries if search_q in e.name.lower()] if search_q else entries

        if os.path.abspath(dir_path) == os.path.abspath(self._current_dir):
            suffix = f" (filtre : « {search_q} »)" if search_q else ""
            self._set_status(f"{len(filtered)} élément(s) dans {dir_path}{suffix}")

        if not filtered:
            empty_lbl = Gtk.Label(label="Dossier vide" if not search_q else "Aucun résultat")
            empty_lbl.add_css_class("empty-state-label")
            empty_lbl.set_margin_top(24)
            listbox.append(empty_lbl)
            return False

        row_to_select: Optional[Gtk.ListBoxRow] = None
        for entry in filtered:
            lrow = self._create_miller_row(entry, dir_path)
            listbox.append(lrow)
            if highlight_path and os.path.abspath(entry.path) == os.path.abspath(highlight_path):
                row_to_select = lrow

        # Connecter les signaux après le remplissage pour éviter les déclenchements intempestifs
        listbox.connect("row-selected", self._on_miller_row_selected)
        listbox.connect("row-activated", self._on_miller_row_activated)

        if row_to_select is not None:
            listbox.select_row(row_to_select)

        return False

    def _create_miller_row(self, entry: DirEntryInfo, parent_dir: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.entry = entry  # type: ignore[attr-defined]
        row.parent_dir = parent_dir  # type: ignore[attr-defined]

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon = Gtk.Image.new_from_gicon(get_file_gicon(entry.path))
        icon.set_pixel_size(16)
        box.append(icon)

        name_lbl = Gtk.Label(label=entry.name, xalign=0, hexpand=True)
        name_lbl.add_css_class("miller-row-name")
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(name_lbl)

        if entry.is_dir:
            chev = Gtk.Image.new_from_icon_name("pan-end-symbolic")
            chev.add_css_class("miller-row-chevron")
            chev.set_pixel_size(14)
            box.append(chev)

        row.set_child(box)

        # Clic droit sur la ligne
        rclick = Gtk.GestureClick(button=3)
        rclick.connect(
            "pressed",
            lambda _g, _n, x, y, r=row, e=entry, pd=parent_dir: self._on_row_right_click(r, x, y, e, pd),
        )
        row.add_controller(rclick)

        # Double-clic sur fichier/dossier
        dclick = Gtk.GestureClick(button=1)
        dclick.connect(
            "pressed",
            lambda _g, n_press, _x, _y, e=entry: self._activate_path(e.path) if n_press == 2 else None,
        )
        row.add_controller(dclick)

        return row

    def _on_miller_row_selected(
        self,
        listbox: Gtk.ListBox,
        row: Optional[Gtk.ListBoxRow],
    ) -> None:
        if row is None or not hasattr(row, "entry"):
            return
        entry: DirEntryInfo = row.entry  # type: ignore[attr-defined]
        col_index: int = listbox.col_index  # type: ignore[attr-defined]

        self._selected_path = entry.path
        self._clear_miller_columns_from(col_index + 1)

        if entry.is_dir:
            self._current_dir = os.path.abspath(entry.path)
            self._update_breadcrumb(self._current_dir)
            self._sync_sidebar_selection(self._current_dir)
            self._append_miller_column(entry.path, token=self._dir_load_token)
        else:
            self._current_dir = os.path.abspath(os.path.dirname(entry.path))
            self._update_breadcrumb(self._current_dir)
            self._show_metadata_column(entry)

        self._scroll_miller_right()

    def _on_miller_row_activated(
        self,
        _listbox: Gtk.ListBox,
        row: Gtk.ListBoxRow,
    ) -> None:
        if hasattr(row, "entry"):
            self._activate_path(row.entry.path)  # type: ignore[attr-defined]

    def _show_metadata_column(self, entry: DirEntryInfo) -> None:
        """Affiche les métadonnées d'un fichier dans la colonne de droite."""
        self._remove_preview_column()

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        panel.add_css_class("preview-column")
        panel.set_size_request(270, -1)

        icon = Gtk.Image.new_from_gicon(get_file_gicon(entry.path))
        icon.set_pixel_size(72)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_margin_top(12)
        panel.append(icon)

        name_lbl = Gtk.Label(label=entry.name, wrap=True, justify=Gtk.Justification.CENTER)
        name_lbl.add_css_class("preview-filename")
        panel.append(name_lbl)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        panel.append(sep)

        mime = get_mime_type(entry.path)
        grid = Gtk.Grid(column_spacing=12, row_spacing=7)
        rows = [
            ("Taille", format_size(entry.size) if not entry.error else entry.error),
            ("Modifié", format_mtime(entry.mtime) if entry.mtime else "—"),
            ("Type MIME", mime),
            ("Permissions", format_permissions(entry.mode) if entry.mode else "—"),
        ]
        for idx, (k, v) in enumerate(rows):
            kl = Gtk.Label(label=k, xalign=1)
            kl.add_css_class("preview-key")
            vl = Gtk.Label(label=v, xalign=0, wrap=True)
            vl.add_css_class("preview-val")
            vl.set_selectable(True)
            grid.attach(kl, 0, idx, 1, 1)
            grid.attach(vl, 1, idx, 1, 1)
        panel.append(grid)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        actions.set_margin_top(14)

        ql_btn = Gtk.Button(label="Aperçu")
        ql_btn.set_tooltip_text("Ouvrir Quick Look (Espace)")
        ql_btn.connect("clicked", lambda _b, p=entry.path: self._open_quicklook(p))
        actions.append(ql_btn)

        open_btn = Gtk.Button(label="Ouvrir")
        open_btn.set_tooltip_text("Ouvrir avec l'application par défaut")
        open_btn.connect("clicked", lambda _b, p=entry.path: self._activate_path(p))
        actions.append(open_btn)
        panel.append(actions)

        self._preview_widget = panel
        self._miller_box.append(panel)

    def _scroll_miller_right(self) -> None:
        def do_scroll() -> bool:
            adj = self._miller_scroll.get_hadjustment()
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
            return False

        GLib.timeout_add(60, do_scroll)

    # ------------------------------------------------------------------
    # Vue Liste
    # ------------------------------------------------------------------

    def _load_list_view(self, dir_path: str) -> None:
        self._dir_load_token += 1
        token = self._dir_load_token
        search_q = self._search_query

        row = self._list_box.get_row_at_index(0)
        while row is not None:
            self._list_box.remove(row)
            row = self._list_box.get_row_at_index(0)

        def loader() -> None:
            entries, err = _scan_directory(dir_path)
            GLib.idle_add(self._populate_list_view, token, dir_path, entries, err, search_q)

        threading.Thread(target=loader, daemon=True).start()

    def _populate_list_view(
        self,
        token: int,
        dir_path: str,
        entries: list[DirEntryInfo],
        error: Optional[str],
        search_q: str,
    ) -> bool:
        if token != self._dir_load_token:
            return False

        row = self._list_box.get_row_at_index(0)
        while row is not None:
            self._list_box.remove(row)
            row = self._list_box.get_row_at_index(0)

        if error:
            err_lbl = Gtk.Label(label=error, wrap=True)
            err_lbl.add_css_class("permission-error-label")
            err_lbl.set_margin_top(24)
            self._list_box.append(err_lbl)
            return False

        filtered = [e for e in entries if search_q in e.name.lower()] if search_q else entries
        self._set_status(f"{len(filtered)} élément(s) dans {dir_path}")

        if not filtered:
            empty_lbl = Gtk.Label(label="Dossier vide" if not search_q else "Aucun résultat")
            empty_lbl.add_css_class("empty-state-label")
            empty_lbl.set_margin_top(24)
            self._list_box.append(empty_lbl)
            return False

        for entry in filtered:
            lrow = Gtk.ListBoxRow()
            lrow.entry = entry  # type: ignore[attr-defined]

            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

            name_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, hexpand=True)
            icon = Gtk.Image.new_from_gicon(get_file_gicon(entry.path))
            icon.set_pixel_size(18)
            name_lbl = Gtk.Label(label=entry.name, xalign=0, hexpand=True)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            name_box.append(icon)
            name_box.append(name_lbl)
            hbox.append(name_box)

            mod_lbl = Gtk.Label(label=format_mtime(entry.mtime) if entry.mtime else "—", xalign=0)
            mod_lbl.add_css_class("meta-dim")
            mod_lbl.set_size_request(140, -1)
            hbox.append(mod_lbl)

            size_txt = "—" if entry.is_dir else (entry.error or format_size(entry.size))
            size_lbl = Gtk.Label(label=size_txt, xalign=1)
            size_lbl.add_css_class("meta-dim")
            size_lbl.set_size_request(95, -1)
            hbox.append(size_lbl)

            type_txt = "Dossier" if entry.is_dir else get_mime_type(entry.path).split("/")[-1]
            type_lbl = Gtk.Label(label=type_txt, xalign=0)
            type_lbl.add_css_class("meta-dim")
            type_lbl.set_size_request(130, -1)
            type_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            hbox.append(type_lbl)

            lrow.set_child(hbox)

            rclick = Gtk.GestureClick(button=3)
            rclick.connect(
                "pressed",
                lambda _g, _n, x, y, r=lrow, e=entry, pd=dir_path: self._on_row_right_click(r, x, y, e, pd),
            )
            lrow.add_controller(rclick)

            dclick = Gtk.GestureClick(button=1)
            dclick.connect(
                "pressed",
                lambda _g, n_press, _x, _y, e=entry: self._activate_path(e.path) if n_press == 2 else None,
            )
            lrow.add_controller(dclick)

            self._list_box.append(lrow)

        return False

    def _on_list_row_selected(
        self,
        _listbox: Gtk.ListBox,
        row: Optional[Gtk.ListBoxRow],
    ) -> None:
        if row is not None and hasattr(row, "entry"):
            self._selected_path = row.entry.path  # type: ignore[attr-defined]

    def _on_list_row_activated(
        self,
        _listbox: Gtk.ListBox,
        row: Gtk.ListBoxRow,
    ) -> None:
        if hasattr(row, "entry"):
            self._activate_path(row.entry.path)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Actions fichiers, Quick Look & Menu contextuel
    # ------------------------------------------------------------------

    def _activate_path(self, path: str) -> None:
        if os.path.isdir(path):
            self._navigate_to(path, push_history=True)
        else:
            ok, err = open_with_default_app(path)
            if not ok:
                self._set_status(err)

    def _toggle_quicklook(self) -> None:
        if self._quicklook is not None and self._quicklook.get_visible():
            if self._selected_path and self._quicklook.current_path != self._selected_path:
                self._quicklook.preview_path(self._selected_path)
            else:
                self._quicklook.set_visible(False)
            return

        if not self._selected_path:
            return
        self._open_quicklook(self._selected_path)

    def _open_quicklook(self, path: str) -> None:
        if self._quicklook is None:
            self._quicklook = QuickLookWindow(parent=self, dark_theme=self._dark_theme)
        self._quicklook.preview_path(path)

    def _on_row_right_click(
        self,
        row: Gtk.ListBoxRow,
        x: float,
        y: float,
        entry: DirEntryInfo,
        parent_dir: str,
    ) -> None:
        parent_list = row.get_parent()
        if isinstance(parent_list, Gtk.ListBox):
            parent_list.select_row(row)
        self._selected_path = entry.path
        self._show_context_menu(row, x, y, entry, parent_dir)

    def _on_background_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        widget = gesture.get_widget()
        if widget is not None:
            self._show_context_menu(widget, x, y, None, self._current_dir)

    def _show_context_menu(
        self,
        anchor: Gtk.Widget,
        x: float,
        y: float,
        entry: Optional[DirEntryInfo],
        target_dir: str,
    ) -> None:
        if self._active_popover is not None:
            self._active_popover.popdown()
            self._active_popover.unparent()
            self._active_popover = None

        popover = Gtk.Popover()
        popover.set_has_arrow(False)
        popover.set_parent(anchor)

        rect = Gdk.Rectangle()
        rect.x = int(x)
        rect.y = int(y)
        rect.width = 1
        rect.height = 1
        popover.set_pointing_to(rect)

        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        menu_box.add_css_class("context-menu-box")

        def add_item(
            label: str,
            callback: Callable[[], None],
            sensitive: bool = True,
            destructive: bool = False,
        ) -> None:
            btn = Gtk.Button(label=label)
            btn.set_halign(Gtk.Align.FILL)
            lbl = btn.get_child()
            if isinstance(lbl, Gtk.Label):
                lbl.set_xalign(0)
            btn.set_sensitive(sensitive)
            if destructive:
                btn.add_css_class("destructive")

            def on_click(_b: Gtk.Button) -> None:
                popover.popdown()
                callback()

            btn.connect("clicked", on_click)
            menu_box.append(btn)

        paste_dir = entry.path if (entry and entry.is_dir) else target_dir

        if entry is not None:
            add_item("Ouvrir", lambda: self._activate_path(entry.path))
            add_item("Aperçu rapide (Espace)", lambda: self._open_quicklook(entry.path))
            menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        add_item("Ouvrir un terminal ici", lambda: self._open_terminal(paste_dir))
        add_item("Nouveau dossier…", lambda: self._prompt_new_folder(paste_dir))
        menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        if entry is not None:
            add_item(
                "Copier",
                lambda: (clipboard.set_copy([entry.path]), self._set_status(f"Copié : {entry.name}")),
            )
            add_item(
                "Couper",
                lambda: (clipboard.set_cut([entry.path]), self._set_status(f"Coupé : {entry.name}")),
            )

        add_item(
            "Coller",
            lambda: self._paste_into(paste_dir),
            sensitive=clipboard.has_items(),
        )

        if entry is not None:
            menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            add_item("Renommer…", lambda: self._prompt_rename(entry.path))
            add_item("Mettre à la corbeille", lambda: self._trash_target(entry.path), destructive=True)

        popover.set_child(menu_box)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()

    def _on_popover_closed(self, popover: Gtk.Popover) -> None:
        if popover is self._active_popover:
            GLib.idle_add(self._cleanup_popover, popover)

    def _cleanup_popover(self, popover: Gtk.Popover) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        if popover is self._active_popover:
            self._active_popover = None
        return False

    def _open_terminal(self, directory: str) -> None:
        ok, err = open_terminal_in(directory)
        if not ok:
            self._set_status(err)
        else:
            self._set_status(f"Terminal ouvert dans {directory}")

    def _paste_into(self, dest_dir: str) -> None:
        self._set_status("Collage en cours…")
        paste_clipboard_async(
            dest_dir,
            on_success=lambda _res: (self._set_status(f"Collé dans {dest_dir}"), self._refresh_current_view()),
            on_error=lambda err: self._set_status(f"Erreur : {err}"),
        )

    def _trash_target(self, target_path: str) -> None:
        name = Path(target_path).name
        trash_item_async(
            target_path,
            on_success=lambda _res: (
                self._set_status(f"« {name} » déplacé vers la corbeille."),
                setattr(self, "_selected_path", None),
                self._refresh_current_view(),
            ),
            on_error=lambda err: self._set_status(f"Erreur : {err}"),
        )

    # ------------------------------------------------------------------
    # Boîtes de dialogue (Nouveau dossier / Renommer)
    # ------------------------------------------------------------------

    def _show_name_dialog(
        self,
        title: str,
        prompt: str,
        initial_value: str,
        confirm_label: str,
        on_confirm: Callable[[str], None],
    ) -> None:
        dialog = Gtk.Window(
            title=title,
            transient_for=self,
            modal=True,
            default_width=380,
            resizable=False,
        )
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)

        lbl = Gtk.Label(label=prompt, xalign=0)
        box.append(lbl)

        entry = Gtk.Entry()
        entry.set_text(initial_value)
        entry.select_region(0, len(Path(initial_value).stem) if "." in initial_value else len(initial_value))
        box.append(entry)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Annuler")
        cancel_btn.connect("clicked", lambda _b: dialog.close())
        ok_btn = Gtk.Button(label=confirm_label)
        ok_btn.add_css_class("suggested-action")

        def submit(*_args: object) -> None:
            value = entry.get_text().strip()
            if value:
                dialog.close()
                on_confirm(value)

        ok_btn.connect("clicked", submit)
        entry.connect("activate", submit)

        btn_box.append(cancel_btn)
        btn_box.append(ok_btn)
        box.append(btn_box)

        dialog.set_child(box)
        dialog.present()
        entry.grab_focus()

    def _prompt_new_folder(self, parent_dir: str) -> None:
        self._show_name_dialog(
            title="Nouveau dossier",
            prompt="Nom du nouveau dossier :",
            initial_value="Nouveau dossier",
            confirm_label="Créer",
            on_confirm=lambda name: create_folder_async(
                parent_dir,
                name,
                on_success=lambda _res: (
                    self._set_status(f"Dossier « {name} » créé."),
                    self._refresh_current_view(),
                ),
                on_error=lambda err: self._set_status(f"Erreur : {err}"),
            ),
        )

    def _prompt_rename(self, src_path: str) -> None:
        current_name = Path(src_path).name
        self._show_name_dialog(
            title="Renommer",
            prompt=f"Nouveau nom pour « {current_name} » :",
            initial_value=current_name,
            confirm_label="Renommer",
            on_confirm=lambda new_name: rename_item_async(
                src_path,
                new_name,
                on_success=lambda _res: (
                    self._set_status(f"Renommé en « {new_name} »."),
                    self._refresh_current_view(),
                ),
                on_error=lambda err: self._set_status(f"Erreur : {err}"),
            ),
        )
