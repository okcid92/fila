"""
finder_window.py — Fenêtre principale Finder (GTK4, architecture modulaire).

Fonctionnalités :
- Vues virtualisées Gtk.ListView (Colonnes Miller) et Gtk.ColumnView (Liste triable,
  sélection multiple, glisser-déposer).
- Énumération Gio asynchrone/annulable + surveillance live Gio.FileMonitor.
- Actions Gio.SimpleAction & raccourcis clavier complets :
  Ctrl+H (cachés), Ctrl+L (chemin éditable), Ctrl+Z (annuler), Ctrl+C/X/V,
  Ctrl+Shift+N (nouveau dossier), F2 (renommer), Suppr (corbeille), Espace (Quick Look),
  flèches gauche/droite (navigation colonnes), Retour arrière (dossier parent).
- Favoris modifiables persistés (~/.config/kali-macos-suite/favorites.json).
- Barre de progression / annulation des lots, « Ouvrir avec… », résolution de conflits.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from file_model import (
    DirectoryMonitor,
    FavoritesStore,
    FileItem,
    UndoEntry,
    UndoStack,
    enumerate_directory_async,
)
from file_ops import (
    clipboard,
    create_folder_async,
    open_terminal_in,
    open_with_default_app,
    paste_batch_sync,
    path_lexists,
    rename_item_async,
    trash_item_async,
)
from finder_views import FileListView, MetadataPreviewPanel, MillerColumn
from gdrive_rclone import (
    RcloneStatus,
    get_mountpoint,
    is_mounted,
    list_drive_remotes_async,
    lsjson_remote_async,
    mount_remote_async,
    setup_instructions,
    unmount_remote_async,
)
from gio_location import is_remote_location, normalize_location, parent_location, split_breadcrumbs
from git_integration import GitStatus, get_git_status_async, switch_branch_async
from network_gvfs import mount_network_uri_async, normalize_network_uri, unmount_uri_async
from quicklook import QuickLookWindow


class FinderWindow(Gtk.ApplicationWindow):
    """Fenêtre principale du gestionnaire de fichiers Finder."""

    def __init__(
        self,
        app: Gtk.Application,
        initial_path: Optional[str] = None,
        on_toggle_spotlight: Optional[Callable[[], None]] = None,
        on_theme_changed: Optional[Callable[[bool], None]] = None,
        dark_theme: bool = False,
    ) -> None:
        super().__init__(
            application=app,
            title="Finder — Kali macOS Suite",
            default_width=1180,
            default_height=720,
        )
        self.add_css_class("mac-window")
        self._dark_theme = dark_theme
        if dark_theme:
            self.add_css_class("dark-theme")

        self._on_toggle_spotlight = on_toggle_spotlight
        self._on_theme_changed = on_theme_changed
        self._quicklook: Optional[QuickLookWindow] = None

        self._current_dir: str = str(Path(initial_path or Path.home()).resolve())
        self._selected_items: list[FileItem] = []
        self._selected_path: Optional[str] = None
        self._pending_select_path: Optional[str] = None
        self._view_mode: str = "columns"  # "columns" | "list"
        self._search_query: str = ""
        self._show_hidden: bool = False
        self._editing_path: bool = False

        # Historique de navigation
        self._history: list[str] = [self._current_dir]
        self._history_index: int = 0

        # État des colonnes Miller & annulation Gio
        self._miller_columns: list[MillerColumn] = []
        self._preview_widget: Optional[Gtk.Widget] = None
        self._active_cancellables: list[Gio.Cancellable] = []
        self._dir_load_token = 0
        self._monitor: Optional[DirectoryMonitor] = None
        # True pendant _rebuild_miller_from_path : bloque le push d'historique
        # depuis _on_miller_item_selected (sélections programmatiques).
        self._rebuilding_miller: bool = False
        # Guard contre les doubles activations (race Entrée + double-clic).
        self._activating: bool = False

        # Favoris persistés & pile d'annulation
        self._favorites = FavoritesStore()
        self._undo = UndoStack()

        # Popover contextuel actif
        self._active_popover: Optional[Gtk.Popover] = None
        # Annulation de copie en cours
        self._batch_cancel: Optional[threading.Event] = None

        self._register_actions()
        self._build_headerbar()
        self._build_body()
        self._bind_keyboard_shortcuts()

        self.connect("destroy", self._on_destroy)
        self._navigate_to(self._current_dir, push_history=False)

    # ------------------------------------------------------------------
    # Actions Gio.SimpleAction
    # ------------------------------------------------------------------

    def _register_actions(self) -> None:
        actions: list[tuple[str, Callable[[], None]]] = [
            ("back", self._on_back_clicked),
            ("forward", self._on_forward_clicked),
            ("parent", self._go_parent),
            ("refresh", lambda: self._refresh_current_view()),
            ("toggle-hidden", self._toggle_hidden),
            ("edit-path", self._show_path_entry),
            ("focus-search", lambda: self._search_entry.grab_focus()),
            ("new-folder", lambda: self._prompt_new_folder(self._current_dir)),
            ("undo", self._perform_undo),
            ("copy", self._copy_selection),
            ("cut", self._cut_selection),
            ("paste", lambda: self._paste_into(self._current_dir)),
            ("trash", self._trash_selection),
            ("rename", self._rename_selection),
            ("quicklook", self._toggle_quicklook),
            ("open-terminal", lambda: self._open_terminal(self._current_dir)),
            ("toggle-theme", self._on_toggle_theme),
        ]
        for name, handler in actions:
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda _a, _p, h=handler: h())
            self.add_action(act)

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
        self._back_btn.set_tooltip_text("Précédent (Alt+←)")
        self._back_btn.connect("clicked", lambda _b: self._on_back_clicked())
        nav_box.append(self._back_btn)

        self._fwd_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        self._fwd_btn.set_tooltip_text("Suivant (Alt+→)")
        self._fwd_btn.connect("clicked", lambda _b: self._on_forward_clicked())
        nav_box.append(self._fwd_btn)
        header.pack_start(nav_box)

        # Zone centrale : Fil d'Ariane cliquable OU barre de chemin éditable (Ctrl+L)
        self._path_stack = Gtk.Stack(hexpand=True)
        self._path_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._path_stack.set_transition_duration(100)

        bc_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4, hexpand=True)
        breadcrumb_scroll = Gtk.ScrolledWindow(hexpand=True)
        breadcrumb_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        breadcrumb_scroll.set_min_content_width(220)
        self._breadcrumb_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self._breadcrumb_box.add_css_class("breadcrumb-bar")
        self._breadcrumb_box.set_valign(Gtk.Align.CENTER)
        breadcrumb_scroll.set_child(self._breadcrumb_box)
        bc_wrap.append(breadcrumb_scroll)

        edit_path_btn = Gtk.Button.new_from_icon_name("document-edit-symbolic")
        edit_path_btn.set_tooltip_text("Saisir un chemin (Ctrl+L)")
        edit_path_btn.connect("clicked", lambda _b: self._show_path_entry())
        bc_wrap.append(edit_path_btn)
        self._path_stack.add_named(bc_wrap, "breadcrumb")

        self._path_entry = Gtk.Entry()
        self._path_entry.add_css_class("mac-search")
        self._path_entry.set_placeholder_text("/chemin/du/dossier")
        self._path_entry.connect("activate", self._on_path_entry_activate)
        self._path_stack.add_named(self._path_entry, "entry")

        self._path_stack.set_visible_child_name("breadcrumb")
        header.set_title_widget(self._path_stack)

        # Contrôles à droite
        right_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)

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
        self._list_btn.set_tooltip_text("Vue en liste triable")
        self._list_btn.set_group(self._cols_btn)
        self._list_btn.connect("toggled", self._on_view_toggle, "list")
        view_box.append(self._list_btn)
        right_box.append(view_box)

        self._hidden_btn = Gtk.ToggleButton()
        self._hidden_btn.set_child(Gtk.Image.new_from_icon_name("view-reveal-symbolic"))
        self._hidden_btn.set_tooltip_text("Afficher les fichiers cachés (Ctrl+H)")
        self._hidden_btn.connect("toggled", self._on_hidden_toggled)
        right_box.append(self._hidden_btn)

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.add_css_class("mac-search")
        self._search_entry.set_placeholder_text("Filtrer…")
        self._search_entry.set_width_chars(15)
        self._search_entry.connect("search-changed", self._on_search_changed)
        right_box.append(self._search_entry)

        new_folder_btn = Gtk.Button.new_from_icon_name("folder-new-symbolic")
        new_folder_btn.set_tooltip_text("Nouveau dossier (Ctrl+Shift+N)")
        new_folder_btn.connect("clicked", lambda _b: self._prompt_new_folder(self._current_dir))
        right_box.append(new_folder_btn)

        if self._on_toggle_spotlight is not None:
            spot_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
            spot_btn.set_tooltip_text("Spotlight (Ctrl+Espace)")
            spot_btn.connect("clicked", lambda _b: self._on_toggle_spotlight())
            right_box.append(spot_btn)

        self._theme_btn = Gtk.Button.new_from_icon_name(
            "weather-clear-symbolic" if self._dark_theme else "weather-clear-night-symbolic"
        )
        self._theme_btn.set_tooltip_text("Basculer thème clair / sombre")
        self._theme_btn.connect("clicked", lambda _b: self._on_toggle_theme())
        right_box.append(self._theme_btn)

        header.pack_end(right_box)

    def _build_body(self) -> None:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(outer)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True, hexpand=True)
        paned.set_position(215)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)
        outer.append(paned)

        # ---- Barre latérale (Favoris persistés & modifiables) ----
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar.add_css_class("mac-sidebar")
        sidebar.set_size_request(195, -1)

        # ── Section Favoris ──────────────────────────────────────────
        fav_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        fav_lbl = Gtk.Label(label="Favoris", xalign=0, hexpand=True)
        fav_lbl.add_css_class("sidebar-section-title")
        fav_header.append(fav_lbl)

        add_fav_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        add_fav_btn.add_css_class("flat")
        add_fav_btn.set_tooltip_text("Ajouter le dossier actuel aux favoris")
        add_fav_btn.connect("clicked", lambda _b: self._add_favorite(self._current_dir))
        fav_header.append(add_fav_btn)
        sidebar.append(fav_header)

        self._sidebar_list = Gtk.ListBox()
        self._sidebar_list.add_css_class("sidebar-list")
        self._sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._sidebar_list.connect("row-selected", self._on_sidebar_row_selected)
        self._sidebar_rows: dict[str, Gtk.ListBoxRow] = {}
        sidebar.append(self._sidebar_list)

        # ── Section Réseau & Cloud ───────────────────────────────────
        net_section_lbl = Gtk.Label(label="Réseau & Cloud", xalign=0)
        net_section_lbl.add_css_class("sidebar-section-title")
        net_section_lbl.set_margin_top(12)
        sidebar.append(net_section_lbl)

        # Liste des remotes persistés (sftp/smb)
        self._network_list = Gtk.ListBox()
        self._network_list.add_css_class("sidebar-list")
        self._network_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._network_list.connect("row-selected", self._on_sidebar_row_selected)
        self._network_rows: dict[str, Gtk.ListBoxRow] = {}
        sidebar.append(self._network_list)

        net_btn = Gtk.Button()
        net_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        net_box.append(Gtk.Image.new_from_icon_name("network-server-symbolic"))
        net_box.append(Gtk.Label(label="Se connecter au serveur…", xalign=0))
        net_btn.set_child(net_box)
        net_btn.add_css_class("flat")
        net_btn.connect("clicked", lambda _b: self._prompt_network_connect())
        sidebar.append(net_btn)

        gdrive_btn = Gtk.Button()
        gd_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        gd_box.append(Gtk.Image.new_from_icon_name("folder-remote-symbolic"))
        gd_box.append(Gtk.Label(label="Google Drive", xalign=0))
        gdrive_btn.set_child(gd_box)
        gdrive_btn.add_css_class("flat")
        gdrive_btn.connect("clicked", lambda _b: self._open_google_drive())
        sidebar.append(gdrive_btn)

        self._rebuild_sidebar()

        paned.set_start_child(sidebar)

        # ---- Zone principale (Stack : Colonnes / Liste) ----
        self._content_stack = Gtk.Stack(vexpand=True, hexpand=True)
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content_stack.set_transition_duration(120)

        self._miller_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._miller_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._miller_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0, vexpand=True)
        self._miller_box.add_css_class("miller-columns-container")
        self._miller_scroll.set_child(self._miller_box)
        self._content_stack.add_named(self._miller_scroll, "columns")

        self._list_view = FileListView(
            on_selection_change=self._on_list_selection_changed,
            on_activate=self._on_item_activated,
            on_right_click=lambda w, x, y, it: self._show_context_menu(w, x, y, it, self._current_dir),
            on_drop_paths=lambda paths, is_move: self._handle_drop(paths, self._current_dir, is_move),
        )
        self._content_stack.add_named(self._list_view, "list")
        paned.set_end_child(self._content_stack)

        # ---- Barre de progression (cachée hors opérations de lot) ----
        self._progress_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._progress_box.add_css_class("progress-bar-strip")
        self._progress_label = Gtk.Label(label="", xalign=0, hexpand=True)
        self._progress_bar = Gtk.ProgressBar(hexpand=True)
        self._cancel_batch_btn = Gtk.Button(label="Annuler")
        self._cancel_batch_btn.connect("clicked", self._on_cancel_batch)
        self._progress_box.append(self._progress_label)
        self._progress_box.append(self._progress_bar)
        self._progress_box.append(self._cancel_batch_btn)
        self._progress_box.set_visible(False)
        outer.append(self._progress_box)

        # ---- Barre d'état ----
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        status_bar.add_css_class("status-bar")
        self._status_label = Gtk.Label(label="", xalign=0, hexpand=True)
        self._status_label.set_ellipsize(Pango.EllipsizeMode.END)
        status_bar.append(self._status_label)

        hint_lbl = Gtk.Label(label="Espace : Quick Look  •  Ctrl+L : Chemin  •  Ctrl+H : Cachés  •  Ctrl+Z : Annuler", xalign=1)
        status_bar.append(hint_lbl)

        # Bouton Git en bas à droite (branche active + bascule via git switch)
        self._git_status = GitStatus(is_repo=False)
        self._git_btn = Gtk.Button(label="")
        self._git_btn.add_css_class("git-branch-btn")
        self._git_btn.set_tooltip_text("Changer de branche Git (git switch)")
        self._git_btn.connect("clicked", self._on_git_btn_clicked)
        self._git_btn.set_visible(False)
        status_bar.append(self._git_btn)

        outer.append(status_bar)

    def _rebuild_sidebar(self) -> None:
        # ── Favoris locaux ───────────────────────────────────────────
        row = self._sidebar_list.get_row_at_index(0)
        while row is not None:
            self._sidebar_list.remove(row)
            row = self._sidebar_list.get_row_at_index(0)
        self._sidebar_rows.clear()

        for fav in self._favorites.local_items:
            path = fav["path"]
            lrow = Gtk.ListBoxRow()
            lrow.target_path = path  # type: ignore[attr-defined]
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            img = Gtk.Image.new_from_icon_name(fav.get("icon", "folder-symbolic"))
            img.set_pixel_size(16)
            lbl = Gtk.Label(label=fav["label"], xalign=0, hexpand=True)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            box.append(img)
            box.append(lbl)
            lrow.set_child(box)

            rclick = Gtk.GestureClick(button=3)
            rclick.connect(
                "pressed",
                lambda g, _n, x, y, p=path, w=lrow: (
                    g.set_state(Gtk.EventSequenceState.CLAIMED),
                    self._show_favorite_menu(w, x, y, p),
                ),
            )
            lrow.add_controller(rclick)

            self._sidebar_list.append(lrow)
            self._sidebar_rows[normalize_location(path)] = lrow

        # ── Remotes réseau persistés ─────────────────────────────────
        row = self._network_list.get_row_at_index(0)
        while row is not None:
            self._network_list.remove(row)
            row = self._network_list.get_row_at_index(0)
        self._network_rows.clear()

        for fav in self._favorites.remote_items:
            uri = fav["path"]
            lrow = Gtk.ListBoxRow()
            lrow.target_path = uri  # type: ignore[attr-defined]
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            img = Gtk.Image.new_from_icon_name(fav.get("icon", "network-server-symbolic"))
            img.set_pixel_size(16)
            lbl = Gtk.Label(label=fav["label"], xalign=0, hexpand=True)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            box.append(img)
            box.append(lbl)

            # Bouton éjecter (déconnecter)
            eject_btn = Gtk.Button.new_from_icon_name("media-eject-symbolic")
            eject_btn.add_css_class("flat")
            eject_btn.set_tooltip_text("Déconnecter")
            eject_btn.set_pixel_size(14) if hasattr(eject_btn, "set_pixel_size") else None
            eject_btn.connect("clicked", lambda _b, u=uri: self._disconnect_network(u))
            box.append(eject_btn)

            lrow.set_child(box)
            self._network_list.append(lrow)
            self._network_rows[uri] = lrow

    def _show_favorite_menu(self, anchor: Gtk.Widget, x: float, y: float, path: str) -> None:
        popover = Gtk.Popover()
        popover.set_has_arrow(False)
        popover.set_parent(anchor)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("context-menu-box")
        rm_btn = Gtk.Button(label="Retirer des favoris")
        rm_btn.add_css_class("destructive")
        rm_btn.connect("clicked", lambda _b: (popover.popdown(), self._remove_favorite(path)))
        box.append(rm_btn)
        popover.set_child(box)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()

    def _add_favorite(self, path: str) -> None:
        if self._favorites.add(path):
            self._rebuild_sidebar()
            self._sync_sidebar_selection(self._current_dir)
            self._set_status(f"Ajouté aux favoris : {Path(path).name or path}")
        else:
            self._set_status("Ce dossier est déjà dans les favoris.")

    def _remove_favorite(self, path: str) -> None:
        if self._favorites.remove(path):
            self._rebuild_sidebar()
            self._sync_sidebar_selection(self._current_dir)
            self._set_status("Favori retiré.")

    def _bind_keyboard_shortcuts(self) -> None:
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    def _on_destroy(self, _win: Gtk.Widget) -> None:
        self._cancel_pending_loads()
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None

    # ------------------------------------------------------------------
    # Thème & raccourcis clavier
    # ------------------------------------------------------------------

    def set_dark_theme(self, enabled: bool) -> None:
        self._dark_theme = enabled
        if self._dark_theme:
            self.add_css_class("dark-theme")
            self._theme_btn.set_icon_name("weather-clear-symbolic")
        else:
            self.remove_css_class("dark-theme")
            self._theme_btn.set_icon_name("weather-clear-night-symbolic")
        if self._quicklook is not None:
            self._quicklook.set_dark_theme(self._dark_theme)

    def _on_toggle_theme(self) -> None:
        new_val = not self._dark_theme
        self.set_dark_theme(new_val)
        if self._on_theme_changed is not None:
            self._on_theme_changed(new_val)

    def _is_text_input_focused(self) -> bool:
        focus = self.get_focus()
        if focus is None:
            return False
        if isinstance(focus, (Gtk.Editable, Gtk.Text, Gtk.TextView)):
            return True
        parent = focus.get_parent()
        return isinstance(parent, (Gtk.Entry, Gtk.SearchEntry))

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)

        if ctrl and keyval == Gdk.KEY_space and self._on_toggle_spotlight:
            self._on_toggle_spotlight()
            return True

        if self._is_text_input_focused():
            if keyval == Gdk.KEY_Escape:
                if self._editing_path:
                    self._hide_path_entry()
                else:
                    self._search_entry.set_text("")
                    self.set_focus(None)
                return True
            return False

        if ctrl and keyval in (Gdk.KEY_l, Gdk.KEY_L):
            self._show_path_entry()
            return True
        if ctrl and keyval in (Gdk.KEY_h, Gdk.KEY_H):
            self._toggle_hidden()
            return True
        if ctrl and keyval in (Gdk.KEY_z, Gdk.KEY_Z):
            self._perform_undo()
            return True
        if alt and keyval == Gdk.KEY_Left:
            self._on_back_clicked()
            return True
        if alt and keyval == Gdk.KEY_Right:
            self._on_forward_clicked()
            return True
        if keyval == Gdk.KEY_BackSpace:
            self._go_parent()
            return True
        if keyval == Gdk.KEY_space:
            self._toggle_quicklook()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self._selected_path:
            self._activate_path(self._selected_path)
            return True
        if ctrl and shift and keyval in (Gdk.KEY_N, Gdk.KEY_n):
            self._prompt_new_folder(self._current_dir)
            return True
        if ctrl and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self._search_entry.grab_focus()
            return True
        if ctrl and keyval in (Gdk.KEY_c, Gdk.KEY_C) and self._selected_items:
            self._copy_selection()
            return True
        if ctrl and keyval in (Gdk.KEY_x, Gdk.KEY_X) and self._selected_items:
            self._cut_selection()
            return True
        if ctrl and keyval in (Gdk.KEY_v, Gdk.KEY_V) and clipboard.has_items():
            self._paste_into(self._current_dir)
            return True
        if keyval == Gdk.KEY_Delete and self._selected_items:
            self._trash_selection()
            return True
        if keyval == Gdk.KEY_F2 and self._selected_path:
            self._rename_selection()
            return True
        if keyval == Gdk.KEY_F5:
            self._refresh_current_view()
            return True
        if self._view_mode == "columns" and self._miller_columns:
            if keyval == Gdk.KEY_Right:
                col = self._miller_columns[-1]
                col.move_selection(1 if col.selection.get_selected() == Gtk.INVALID_LIST_POSITION else 0)
                return True
            if keyval == Gdk.KEY_Left and len(self._miller_columns) >= 2:
                parent_col = self._miller_columns[-2]
                parent_col.list_view.grab_focus()
                return True
        return False

    # ------------------------------------------------------------------
    # Barre de chemin éditable (Ctrl+L) & fichiers cachés (Ctrl+H)
    # ------------------------------------------------------------------

    def _show_path_entry(self) -> None:
        self._editing_path = True
        self._path_entry.set_text(self._current_dir)
        self._path_stack.set_visible_child_name("entry")
        self._path_entry.grab_focus()
        self._path_entry.select_region(0, -1)

    def _hide_path_entry(self) -> None:
        self._editing_path = False
        self._path_stack.set_visible_child_name("breadcrumb")
        self.set_focus(None)

    def _on_path_entry_activate(self, entry: Gtk.Entry) -> None:
        raw = entry.get_text().strip()
        self._hide_path_entry()
        if is_remote_location(raw):
            self._connect_network_uri(raw)
            return
        expanded = os.path.expanduser(raw)
        if os.path.isdir(expanded):
            self._navigate_to(expanded, push_history=True)
        elif os.path.isfile(expanded):
            self._navigate_to(os.path.dirname(expanded), push_history=True, select_path=expanded)
        else:
            self._set_status(f"Chemin introuvable : {raw}")

    def _toggle_hidden(self) -> None:
        self._show_hidden = not self._show_hidden
        self._hidden_btn.set_active(self._show_hidden)
        self._set_status("Fichiers cachés affichés" if self._show_hidden else "Fichiers cachés masqués")
        self._refresh_current_view()

    def _on_hidden_toggled(self, btn: Gtk.ToggleButton) -> None:
        val = btn.get_active()
        if val != self._show_hidden:
            self._show_hidden = val
            self._refresh_current_view()

    # ------------------------------------------------------------------
    # Navigation, Historique & FileMonitor
    # ------------------------------------------------------------------

    def _cancel_pending_loads(self) -> None:
        while self._active_cancellables:
            c = self._active_cancellables.pop()
            c.cancel()

    def _watch_current_dir(self, path: str) -> None:
        if self._monitor is not None:
            self._monitor.cancel()
        self._monitor = DirectoryMonitor(
            path,
            on_changed=lambda changed_path: self._refresh_current_view() if changed_path == self._current_dir else None,
        )

    def _update_nav_buttons(self) -> None:
        self._back_btn.set_sensitive(self._history_index > 0)
        self._fwd_btn.set_sensitive(self._history_index < len(self._history) - 1)

    def _push_history(self, path: str) -> None:
        loc = normalize_location(path)
        self._history = self._history[: self._history_index + 1]
        if not self._history or self._history[-1] != loc:
            self._history.append(loc)
            self._history_index = len(self._history) - 1
        self._update_nav_buttons()

    def _on_back_clicked(self) -> None:
        if self._history_index > 0:
            self._history_index -= 1
            self._navigate_to(self._history[self._history_index], push_history=False)

    def _on_forward_clicked(self) -> None:
        if self._history_index < len(self._history) - 1:
            self._history_index += 1
            self._navigate_to(self._history[self._history_index], push_history=False)

    def _go_parent(self) -> None:
        parent = parent_location(self._current_dir)
        if parent != self._current_dir:
            self._navigate_to(parent, push_history=True, select_path=self._current_dir)

    def _on_sidebar_row_selected(
        self,
        _listbox: Gtk.ListBox,
        row: Optional[Gtk.ListBoxRow],
    ) -> None:
        if row is None:
            return
        target = getattr(row, "target_path", None)
        if target and normalize_location(target) != normalize_location(self._current_dir):
            self._navigate_to(target, push_history=True)

    def _sync_sidebar_selection(self, path: str) -> None:
        norm = normalize_location(path)
        row = self._sidebar_rows.get(norm)
        if row is not None:
            self._sidebar_list.select_row(row)
        else:
            self._sidebar_list.unselect_all()
        # Réseau : sélection dans la liste remotes
        net_row = self._network_rows.get(path) or self._network_rows.get(norm)
        if net_row is not None:
            self._network_list.select_row(net_row)
        else:
            self._network_list.unselect_all()

    def _update_breadcrumb(self, path: str) -> None:
        child = self._breadcrumb_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._breadcrumb_box.remove(child)
            child = nxt

        crumbs = split_breadcrumbs(path)
        for idx, (label, target_str) in enumerate(crumbs):
            btn = Gtk.Button(label=label)
            btn.add_css_class("breadcrumb-segment")
            if idx == len(crumbs) - 1:
                btn.add_css_class("current")
            btn.connect("clicked", lambda _b, t=target_str: self._navigate_to(t, push_history=True))
            self._breadcrumb_box.append(btn)
            if idx < len(crumbs) - 1:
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

    def _navigate_to(
        self,
        path: str,
        push_history: bool = True,
        select_path: Optional[str] = None,
    ) -> None:
        loc = normalize_location(path)
        self._current_dir = loc
        self._selected_path = select_path
        self._pending_select_path = select_path
        self._selected_items = []

        if push_history:
            self._push_history(loc)
        else:
            self._update_nav_buttons()

        self._update_breadcrumb(loc)
        self._sync_sidebar_selection(loc)
        if not is_remote_location(loc):
            self._watch_current_dir(loc)
        self._refresh_git_status(loc)
        self._set_status(loc)
        self._refresh_current_view()

    # ------------------------------------------------------------------
    # Git, Réseau (SSH/SMB GVfs) & Google Drive (rclone)
    # ------------------------------------------------------------------

    def _refresh_git_status(self, location: str) -> None:
        if is_remote_location(location):
            self._git_status = GitStatus(is_repo=False)
            self._git_btn.set_visible(False)
            return

        def on_status(status: GitStatus) -> None:
            if not status.is_repo:
                self._git_status = status
                self._git_btn.set_visible(False)
                return
            self._git_status = status
            dirty_dot = " •" if status.dirty else ""
            self._git_btn.set_label(f"⎇ {status.branch}{dirty_dot}")
            self._git_btn.set_visible(True)

        get_git_status_async(location, on_status)

    def _on_git_btn_clicked(self, btn: Gtk.Button) -> None:
        status = self._git_status
        if not status.is_repo:
            return
        if self._active_popover is not None:
            old = self._active_popover
            self._active_popover = None
            old.popdown()

        popover = Gtk.Popover()
        popover.set_has_arrow(True)
        popover.set_parent(btn)

        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        shell.set_size_request(300, -1)
        shell.add_css_class("context-menu-box")
        shell.set_margin_top(6)
        shell.set_margin_bottom(6)
        shell.set_margin_start(6)
        shell.set_margin_end(6)

        title = Gtk.Label(label="Changer de branche (git switch)", xalign=0)
        title.add_css_class("sidebar-section-title")
        shell.append(title)

        search = Gtk.SearchEntry()
        search.set_placeholder_text("Filtrer les branches…")
        shell.append(search)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(80)
        scroll.set_max_content_height(320)
        scroll.set_propagate_natural_height(True)

        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.NONE)
        lb.add_css_class("context-menu-box")
        scroll.set_child(lb)
        shell.append(scroll)

        all_local = list(status.branches)
        all_remote = list(status.branches_remote)

        # Construit le contenu de lb selon le filtre courant
        def _populate(query: str = "") -> None:
            row = lb.get_row_at_index(0)
            while row is not None:
                lb.remove(row)
                row = lb.get_row_at_index(0)

            q = query.strip().lower()
            local_filtered = [b for b in all_local if q in b.lower()] if q else all_local
            remote_filtered = [b for b in all_remote if q in b.lower()] if q else all_remote

            def _add_section(label: str, branches: list[str], is_remote: bool) -> None:
                if not branches:
                    return
                hdr = Gtk.ListBoxRow()
                hdr.set_selectable(False)
                hdr.set_activatable(False)
                lbl = Gtk.Label(label=label, xalign=0)
                lbl.add_css_class("sidebar-section-title")
                lbl.set_margin_start(4)
                hdr.set_child(lbl)
                lb.append(hdr)

                for branch in branches:
                    is_current = (branch == status.branch)
                    brow = Gtk.ListBoxRow()
                    brow.set_activatable(not is_current)
                    brow.set_selectable(False)

                    bbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    bbox.set_margin_start(8)
                    bbox.set_margin_end(8)
                    bbox.set_margin_top(3)
                    bbox.set_margin_bottom(3)

                    icon_name = (
                        "object-select-symbolic" if is_current
                        else ("network-server-symbolic" if is_remote else "git-branch-symbolic" if _has_branch_icon() else "go-next-symbolic")
                    )
                    ico = Gtk.Image.new_from_icon_name(icon_name)
                    ico.set_pixel_size(14)
                    bbox.append(ico)

                    blbl = Gtk.Label(label=branch, xalign=0, hexpand=True)
                    blbl.set_ellipsize(Pango.EllipsizeMode.END)
                    if is_current:
                        blbl.add_css_class("sidebar-section-title")
                    bbox.append(blbl)

                    brow.set_child(bbox)
                    brow._branch = branch  # type: ignore[attr-defined]
                    lb.append(brow)

            _add_section("Locales", local_filtered, False)
            _add_section("Distantes", remote_filtered, True)

            if not local_filtered and not remote_filtered:
                empty = Gtk.ListBoxRow()
                empty.set_selectable(False)
                empty.set_activatable(False)
                empty.set_child(Gtk.Label(label="Aucune branche trouvée", xalign=0))
                lb.append(empty)

        def _has_branch_icon() -> bool:
            # git-branch-symbolic n'existe pas dans tous les thèmes
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            return theme.has_icon("git-branch-symbolic") if theme else False

        _populate()

        search.connect("search-changed", lambda e: _populate(e.get_text()))

        def _on_row_activated(_lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            branch = getattr(row, "_branch", None)
            if branch is None or branch == status.branch:
                return
            popover.popdown()
            self._switch_git_branch(status.repo_root, branch)

        lb.connect("row-activated", _on_row_activated)

        popover.set_child(shell)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()
        # Focus sur la recherche dès l'ouverture
        GLib.idle_add(search.grab_focus)

    def _switch_git_branch(self, repo_root: str, branch: str) -> None:
        self._set_status(f"Bascule Git vers « {branch} »…")

        def on_done(ok: bool, msg: str) -> None:
            self._set_status(msg if ok else f"Erreur Git : {msg}")
            self._refresh_git_status(self._current_dir)
            if ok:
                self._refresh_current_view()

        switch_branch_async(repo_root, branch, on_done)

    def _prompt_network_connect(self) -> None:
        self._show_name_dialog(
            title="Connexion réseau (SSH / SMB)",
            prompt="Adresse distante (sftp://utilisateur@hôte/ ou smb://serveur/partage) :",
            initial_value="sftp://",
            confirm_label="Connecter",
            on_confirm=self._connect_network_uri,
        )

    def _connect_network_uri(self, raw_uri: str) -> None:
        uri, err = normalize_network_uri(raw_uri)
        if uri is None:
            self._set_status(err)
            return
        self._set_status(f"Connexion à {uri}…")

        def on_connected(mounted: str) -> None:
            # Persister le favori réseau si nouveau
            label = uri.split("://", 1)[1].split("/")[0] if "://" in uri else uri
            if self._favorites.add_remote(uri, label):
                self._rebuild_sidebar()
            self._navigate_to(mounted, push_history=True)

        mount_network_uri_async(
            uri=uri,
            parent=self,
            on_success=on_connected,
            on_error=lambda msg: self._set_status(msg),
        )

    def _disconnect_network(self, uri: str) -> None:
        self._set_status(f"Déconnexion de {uri}…")

        def on_ok() -> None:
            self._favorites.remove_remote(uri)
            self._rebuild_sidebar()
            self._set_status(f"Déconnecté de {uri}")
            if normalize_location(self._current_dir) == normalize_location(uri):
                self._navigate_to(str(Path.home()), push_history=True)

        unmount_uri_async(
            uri=uri,
            on_success=on_ok,
            on_error=lambda msg: self._set_status(f"Erreur déconnexion : {msg}"),
        )

    def _open_google_drive(self) -> None:
        self._set_status("Vérification de rclone / Google Drive…")

        def on_remotes(status: RcloneStatus) -> None:
            if not status.installed:
                self._show_info_dialog("Google Drive (rclone)", status.error or setup_instructions())
                self._set_status(status.error or "rclone non installé.")
                return
            if not status.remotes:
                self._show_info_dialog("Google Drive (rclone)", setup_instructions())
                self._set_status("Aucun remote Google Drive configuré.")
                return
            if status.offline:
                self._set_status(f"Hors-ligne : {status.error}")
                return
            # Plusieurs remotes : proposer un choix simple
            if len(status.remotes) == 1:
                self._mount_gdrive_remote(status.remotes[0])
            else:
                self._show_gdrive_remote_picker(status.remotes)

        list_drive_remotes_async(on_remotes)

    def _show_gdrive_remote_picker(self, remotes: list[str]) -> None:
        dialog = Gtk.Window(
            title="Choisir un remote Google Drive",
            transient_for=self,
            modal=True,
            default_width=340,
            resizable=False,
        )
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(14)
        box.set_margin_end(14)
        box.append(Gtk.Label(label="Sélectionnez un remote :", xalign=0))
        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.SINGLE)
        for r in remotes:
            row = Gtk.ListBoxRow()
            h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            h.append(Gtk.Image.new_from_icon_name("folder-remote-symbolic"))
            h.append(Gtk.Label(label=r, xalign=0))
            row.set_child(h)
            row._remote = r  # type: ignore[attr-defined]
            lb.append(row)
        box.append(lb)
        btn = Gtk.Button(label="Monter")
        btn.add_css_class("suggested-action")

        def _mount(_: object) -> None:
            sel = lb.get_selected_row()
            if sel is None:
                return
            dialog.close()
            self._mount_gdrive_remote(sel._remote)  # type: ignore[attr-defined]

        btn.connect("clicked", _mount)
        lb.connect("row-activated", _mount)
        box.append(btn)
        dialog.set_child(box)
        dialog.present()

    def _mount_gdrive_remote(self, remote: str) -> None:
        if is_mounted(remote):
            mp = get_mountpoint(remote)
            self._add_gdrive_to_sidebar(remote, mp)
            self._navigate_to(mp, push_history=True)
            return
        self._set_status(f"Montage de Google Drive ({remote})…")

        def on_mounted(mp: str) -> None:
            self._add_gdrive_to_sidebar(remote, mp)
            self._navigate_to(mp, push_history=True)
            self._set_status(f"Google Drive ({remote}) monté sur {mp}")

        def on_error(msg: str) -> None:
            self._set_status(f"Erreur Drive : {msg}")
            self._show_info_dialog("Google Drive — Erreur de montage", msg)

        mount_remote_async(remote, on_mounted, on_error)

    def _add_gdrive_to_sidebar(self, remote: str, mountpoint: str) -> None:
        """Ajoute le mountpoint Drive dans les favoris locaux (s'il n'y est pas déjà)."""
        label = f"Drive : {remote}"
        from pathlib import Path as _Path
        abs_mp = str(_Path(mountpoint).resolve())
        if self._favorites.add(abs_mp, label):
            self._rebuild_sidebar()

    def _eject_gdrive_remote(self, remote: str) -> None:
        self._set_status(f"Démontage de Google Drive ({remote})…")
        mp = get_mountpoint(remote)

        def on_ok() -> None:
            # Retirer le mountpoint des favoris locaux
            self._favorites.remove(mp)
            self._rebuild_sidebar()
            self._set_status(f"Google Drive ({remote}) démonté.")
            if self._current_dir == mp:
                self._navigate_to(str(Path.home()), push_history=True)

        unmount_remote_async(
            remote,
            on_success=on_ok,
            on_error=lambda msg: self._set_status(f"Erreur démontage Drive : {msg}"),
        )

    def _show_info_dialog(self, title: str, message: str) -> None:
        dialog = Gtk.Window(title=title, transient_for=self, modal=True, default_width=460, resizable=False)
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)
        lbl = Gtk.Label(label=message, xalign=0, wrap=True)
        lbl.set_selectable(True)
        box.append(lbl)

        ok_btn = Gtk.Button(label="Fermer", halign=Gtk.Align.END)
        ok_btn.connect("clicked", lambda _b: dialog.close())
        box.append(ok_btn)
        dialog.set_child(box)
        dialog.present()

    def _refresh_current_view(self, select_path: Optional[str] = None) -> None:
        if select_path is not None:
            self._pending_select_path = normalize_location(select_path)
        elif self._selected_path is not None:
            self._pending_select_path = normalize_location(self._selected_path)

        if self._view_mode == "columns":
            self._rebuild_miller_from_path(self._current_dir)
        else:
            self._load_list_view(self._current_dir)

    def _set_status(self, text: str) -> None:
        self._status_label.set_text(text)

    # ------------------------------------------------------------------
    # Vue en Colonnes (Miller Columns — Gtk.ListView)
    # ------------------------------------------------------------------

    def _clear_miller_columns_from(self, index: int) -> None:
        while len(self._miller_columns) > index:
            col = self._miller_columns.pop()
            self._miller_box.remove(col)
        self._remove_preview_column()

    def _remove_preview_column(self) -> None:
        if self._preview_widget is not None:
            self._miller_box.remove(self._preview_widget)
            self._preview_widget = None

    def _rebuild_miller_from_path(self, target_dir: str) -> None:
        self._cancel_pending_loads()
        self._dir_load_token += 1
        token = self._dir_load_token
        self._clear_miller_columns_from(0)
        self._rebuilding_miller = True

        if is_remote_location(target_dir):
            chain = [crumb_target for _, crumb_target in split_breadcrumbs(target_dir)]
        else:
            abs_target = os.path.abspath(target_dir)
            home = os.path.abspath(str(Path.home()))
            if abs_target == home:
                chain = [home]
            elif abs_target.startswith(home + os.sep):
                chain = [home]
                cur = Path(home)
                for part in Path(abs_target).relative_to(home).parts:
                    cur = cur / part
                    chain.append(str(cur))
            else:
                chain = ["/"]
                cur = Path("/")
                for part in Path(abs_target).parts[1:]:
                    cur = cur / part
                    chain.append(str(cur))

        for idx, col_path in enumerate(chain):
            highlight = chain[idx + 1] if idx + 1 < len(chain) else None
            self._append_miller_column(col_path, highlight_path=highlight, token=token)

        # Toutes les colonnes sont enregistrées : on peut laisser passer
        # les sélections utilisateur de nouveau.
        self._rebuilding_miller = False
        self._scroll_miller_right()

    def _append_miller_column(
        self,
        dir_path: str,
        highlight_path: Optional[str] = None,
        token: Optional[int] = None,
    ) -> None:
        col_index = len(self._miller_columns)
        col = MillerColumn(
            dir_path=dir_path,
            col_index=col_index,
            on_select=self._on_miller_item_selected,
            on_activate=self._on_item_activated,
            on_right_click=self._show_context_menu,
            on_drop_paths=self._handle_drop,
        )
        self._miller_box.append(col)
        self._miller_columns.append(col)

        expected_token = token if token is not None else self._dir_load_token
        search_q = self._search_query if os.path.abspath(dir_path) == os.path.abspath(self._current_dir) else ""

        def on_done(items: list[FileItem], err: Optional[str]) -> None:
            if expected_token != self._dir_load_token:
                return
            filtered = [it for it in items if search_q in it.name.lower()] if search_q else items
            empty_txt = "Aucun résultat" if search_q else "Dossier vide"
            col.set_entries(filtered, error=err, empty_text=empty_txt)

            if os.path.abspath(dir_path) == os.path.abspath(self._current_dir) and not err:
                suffix = f" (filtre : « {search_q} »)" if search_q else ""
                self._set_status(f"{len(filtered)} élément(s) dans {dir_path}{suffix}")

            if highlight_path:
                col.select_path_silently(highlight_path)
            elif self._pending_select_path and os.path.abspath(os.path.dirname(self._pending_select_path)) == os.path.abspath(dir_path):
                restored = col.select_path_silently(self._pending_select_path)
                self._pending_select_path = None
                if restored is not None:
                    self._selected_items = [restored]
                    self._selected_path = restored.path
                    if not restored.is_dir:
                        self._show_metadata_column(restored)

        cancellable = enumerate_directory_async(
            dir_path,
            show_hidden=self._show_hidden,
            on_done=on_done,
        )
        self._active_cancellables.append(cancellable)

    def _on_miller_item_selected(self, col_index: int, item: Optional[FileItem]) -> None:
        if item is None:
            return
        # Sélection programmatique (reconstruction de colonnes) : ne pas
        # polluer l'historique ni déclencher de chargement supplémentaire.
        if self._rebuilding_miller:
            self._selected_items = [item]
            self._selected_path = item.path
            return
        self._selected_items = [item]
        self._selected_path = item.path
        self._clear_miller_columns_from(col_index + 1)

        if item.is_dir:
            self._current_dir = os.path.abspath(item.path)
            self._push_history(self._current_dir)
            self._update_breadcrumb(self._current_dir)
            self._sync_sidebar_selection(self._current_dir)
            self._watch_current_dir(self._current_dir)
            self._append_miller_column(item.path, token=self._dir_load_token)
        else:
            parent = os.path.abspath(os.path.dirname(item.path))
            if parent != self._current_dir:
                self._current_dir = parent
                self._push_history(parent)
                self._update_breadcrumb(parent)
                self._watch_current_dir(parent)
            self._show_metadata_column(item)

        self._sync_quicklook_if_open(item.path)
        self._scroll_miller_right()

    def _show_metadata_column(self, item: FileItem) -> None:
        self._remove_preview_column()
        panel = MetadataPreviewPanel(
            item=item,
            on_quicklook=self._open_quicklook,
            on_open=self._activate_path,
        )
        self._preview_widget = panel
        self._miller_box.append(panel)

    def _scroll_miller_right(self) -> None:
        def do_scroll() -> bool:
            adj = self._miller_scroll.get_hadjustment()
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
            return False

        GLib.timeout_add(60, do_scroll)

    # ------------------------------------------------------------------
    # Vue Liste (Gtk.ColumnView triable + multi-sélection)
    # ------------------------------------------------------------------

    def _load_list_view(self, dir_path: str) -> None:
        self._cancel_pending_loads()
        self._dir_load_token += 1
        token = self._dir_load_token
        search_q = self._search_query
        self._list_view.set_loading()

        def on_done(items: list[FileItem], err: Optional[str]) -> None:
            if token != self._dir_load_token:
                return
            filtered = [it for it in items if search_q in it.name.lower()] if search_q else items
            empty_txt = "Aucun résultat" if search_q else "Dossier vide"
            self._list_view.set_entries(filtered, error=err, empty_text=empty_txt)
            if not err:
                self._set_status(f"{len(filtered)} élément(s) dans {dir_path}")
            if self._pending_select_path:
                restored = self._list_view.select_path_silently(self._pending_select_path)
                self._pending_select_path = None
                if restored is not None:
                    self._selected_items = [restored]
                    self._selected_path = restored.path

        cancellable = enumerate_directory_async(
            dir_path,
            show_hidden=self._show_hidden,
            on_done=on_done,
        )
        self._active_cancellables.append(cancellable)

    def _on_list_selection_changed(self, items: list[FileItem]) -> None:
        self._selected_items = items
        self._selected_path = items[0].path if items else None
        if len(items) > 1:
            self._set_status(f"{len(items)} éléments sélectionnés")
        if items:
            self._sync_quicklook_if_open(items[0].path)

    # ------------------------------------------------------------------
    # Actions fichiers, Undo, Ouvrir avec, Drag & Drop, Quick Look
    # ------------------------------------------------------------------

    def _on_item_activated(self, item: FileItem) -> None:
        if self._activating:
            return
        self._activating = True
        try:
            self._activate_path(item.path)
        finally:
            # Réarme après le prochain tour de boucle GTK pour éviter
            # qu'un double-clic rapide déclenche deux ouvertures.
            GLib.timeout_add(300, self._reset_activating)

    def _reset_activating(self) -> bool:
        self._activating = False
        return False

    def _activate_path(self, path: str) -> None:
        if os.path.isdir(path):
            self._navigate_to(path, push_history=True)
        else:
            ok, err = open_with_default_app(path)
            if not ok:
                self._set_status(err)

    def _sync_quicklook_if_open(self, path: str) -> None:
        if self._quicklook is not None and self._quicklook.get_visible():
            if self._quicklook.current_path != path:
                self._quicklook.preview_path(path, present=False)

    def _toggle_quicklook(self) -> None:
        if self._quicklook is not None and self._quicklook.get_visible():
            if self._selected_path and self._quicklook.current_path != self._selected_path:
                self._quicklook.preview_path(self._selected_path)
            else:
                self._quicklook.set_visible(False)
            return
        if self._selected_path:
            self._open_quicklook(self._selected_path)

    def _open_quicklook(self, path: str) -> None:
        if self._quicklook is None:
            self._quicklook = QuickLookWindow(parent=self, dark_theme=self._dark_theme)
        self._quicklook.preview_path(path)

    def _copy_selection(self) -> None:
        paths = [it.path for it in self._selected_items]
        if paths:
            clipboard.set_copy(paths)
            self._set_status(f"{len(paths)} élément(s) copié(s)")

    def _cut_selection(self) -> None:
        paths = [it.path for it in self._selected_items]
        if paths:
            clipboard.set_cut(paths)
            self._set_status(f"{len(paths)} élément(s) coupé(s)")

    def _rename_selection(self) -> None:
        if self._selected_path:
            self._prompt_rename(self._selected_path)

    def _trash_selection(self) -> None:
        paths = [it.path for it in self._selected_items] or ([self._selected_path] if self._selected_path else [])
        for target in paths:
            self._trash_target(target)

    def _perform_undo(self) -> None:
        entry = self._undo.pop()
        if entry is None:
            self._set_status("Rien à annuler.")
            return
        if entry.kind == "rename":
            old_name = Path(entry.src).name
            rename_item_async(
                entry.dst,
                old_name,
                on_success=lambda res: (
                    self._set_status(f"Annulé : {entry.label}"),
                    self._refresh_current_view(select_path=res),
                ),
                on_error=lambda err: self._set_status(f"Impossible d'annuler : {err}"),
            )
        elif entry.kind == "mkdir":
            trash_item_async(
                entry.dst,
                on_success=lambda _res: (
                    self._set_status(f"Annulé : {entry.label}"),
                    self._refresh_current_view(),
                ),
                on_error=lambda err: self._set_status(f"Impossible d'annuler : {err}"),
            )
        elif entry.kind == "move":
            dest_parent = str(Path(entry.src).parent)
            self._run_batch_with_progress("cut", [entry.dst], dest_parent)

    def _handle_drop(self, paths: list[str], dest_dir: str, is_move: bool) -> None:
        mode = "cut" if is_move else "copy"
        self._run_batch_with_progress(mode, paths, dest_dir)

    def _run_batch_with_progress(self, mode: str, sources: list[str], dest_dir: str) -> None:
        if not sources:
            return
        self._batch_cancel = threading.Event()
        cancel_ev = self._batch_cancel
        verb = "Déplacement" if mode == "cut" else "Copie"
        self._progress_label.set_text(f"{verb} de {len(sources)} élément(s)…")
        self._progress_bar.set_fraction(0.0)
        self._progress_box.set_visible(True)

        def worker() -> None:
            succeeded: list[str] = []
            failed: list[tuple[str, str]] = []
            total = len(sources)
            for idx, src in enumerate(sources):
                if cancel_ev.is_set():
                    failed.append((src, "Annulé par l'utilisateur"))
                    break
                batch = paste_batch_sync(mode, [src], dest_dir)
                succeeded.extend(batch.succeeded)
                failed.extend(batch.failed)
                frac = (idx + 1) / total
                GLib.idle_add(self._progress_bar.set_fraction, frac)
                if mode == "cut" and batch.succeeded:
                    GLib.idle_add(
                        self._undo.push,
                        UndoEntry(kind="move", src=src, dst=batch.succeeded[0], label=f"déplacement de {Path(src).name}"),
                    )

            GLib.idle_add(self._on_batch_finished, mode, sources, succeeded, failed, dest_dir)

        threading.Thread(target=worker, daemon=True).start()

    def _on_cancel_batch(self, _btn: Gtk.Button) -> None:
        if self._batch_cancel is not None:
            self._batch_cancel.set()
            self._progress_label.set_text("Annulation…")

    def _on_batch_finished(
        self,
        mode: str,
        sources: list[str],
        succeeded: list[str],
        failed: list[tuple[str, str]],
        dest_dir: str,
    ) -> bool:
        self._progress_box.set_visible(False)
        self._batch_cancel = None
        if mode == "cut" and succeeded:
            moved = [s for s in sources if os.path.join(dest_dir, Path(s).name) in succeeded]
            clipboard.remove_paths(moved)
        if failed:
            msg = failed[0][1] if len(failed) == 1 else f"{len(succeeded)} réussi(s), {len(failed)} échec(s)"
            self._set_status(f"Erreur : {msg}")
        else:
            self._set_status(f"{len(succeeded)} élément(s) {'déplacé(s)' if mode == 'cut' else 'copié(s)'} dans {dest_dir}")
        self._refresh_current_view(select_path=succeeded[-1] if succeeded else None)
        return False

    def _paste_into(self, dest_dir: str) -> None:
        if not clipboard.has_items():
            self._set_status("Le presse-papiers est vide.")
            return
        mode = clipboard.mode or "copy"
        sources = list(clipboard.paths)
        # Vérifier les conflits en mode cut avant de lancer
        if mode == "cut":
            conflicts = [
                Path(s).name
                for s in sources
                if os.path.normpath(os.path.abspath(s)) != os.path.normpath(os.path.abspath(os.path.join(dest_dir, Path(s).name)))
                and path_lexists(os.path.join(dest_dir, Path(s).name))
            ]
            if conflicts:
                self._prompt_conflict_dialog(conflicts, sources, dest_dir)
                return
        self._run_batch_with_progress(mode, sources, dest_dir)

    def _prompt_conflict_dialog(self, conflicts: list[str], sources: list[str], dest_dir: str) -> None:
        dialog = Gtk.Window(title="Conflit détecté", transient_for=self, modal=True, default_width=400, resizable=False)
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)
        preview = ", ".join(conflicts[:3])
        if len(conflicts) > 3:
            preview += f" (+{len(conflicts) - 3})"
        box.append(Gtk.Label(label=f"Ces éléments existent déjà : {preview}.\nAucun fichier ne sera écrasé.", xalign=0, wrap=True))

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label="Annuler")
        cancel_btn.connect("clicked", lambda _b: dialog.close())
        skip_btn = Gtk.Button(label="Ignorer les conflits")
        skip_btn.connect(
            "clicked",
            lambda _b: (
                dialog.close(),
                self._run_batch_with_progress(
                    "cut",
                    [s for s in sources if Path(s).name not in conflicts],
                    dest_dir,
                ),
            ),
        )
        btns.append(cancel_btn)
        btns.append(skip_btn)
        box.append(btns)
        dialog.set_child(box)
        dialog.present()

    def _trash_target(self, target_path: str) -> None:
        name = Path(target_path).name

        def on_trashed(_res: Optional[str]) -> None:
            self._selected_path = None
            self._selected_items = []
            self._set_status(f"« {name} » déplacé vers la corbeille.")
            self._refresh_current_view()

        trash_item_async(
            target_path,
            on_success=on_trashed,
            on_error=lambda err: self._set_status(f"Erreur : {err}"),
        )

    def _open_with_dialog(self, item: FileItem) -> None:
        apps = Gio.AppInfo.get_all_for_type(item.mime_type)
        if not apps:
            self._set_status(f"Aucune application trouvée pour {item.mime_type}")
            return

        dialog = Gtk.Window(title="Ouvrir avec…", transient_for=self, modal=True, default_width=380, default_height=340)
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(14)
        root.set_margin_bottom(14)
        root.set_margin_start(14)
        root.set_margin_end(14)
        root.append(Gtk.Label(label=f"Choisir une application pour « {item.name} » :", xalign=0, wrap=True))

        scroll = Gtk.ScrolledWindow(vexpand=True)
        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.SINGLE)
        for app_info in apps:
            row = Gtk.ListBoxRow()
            row.app_info = app_info  # type: ignore[attr-defined]
            h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            icon = app_info.get_icon()
            if icon is not None:
                img = Gtk.Image.new_from_gicon(icon)
                img.set_pixel_size(20)
                h.append(img)
            h.append(Gtk.Label(label=app_info.get_display_name(), xalign=0))
            row.set_child(h)
            lb.append(row)
        scroll.set_child(lb)
        root.append(scroll)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label="Annuler")
        cancel.connect("clicked", lambda _b: dialog.close())
        open_btn = Gtk.Button(label="Ouvrir")
        open_btn.add_css_class("suggested-action")

        def launch_selected(*_a: object) -> None:
            row = lb.get_selected_row()
            if row is None:
                return
            try:
                gfile = Gio.File.new_for_path(item.path)
                row.app_info.launch([gfile], None)  # type: ignore[attr-defined]
                dialog.close()
            except Exception as exc:
                self._set_status(f"Échec d'ouverture : {exc}")
                dialog.close()

        open_btn.connect("clicked", launch_selected)
        lb.connect("row-activated", launch_selected)
        btns.append(cancel)
        btns.append(open_btn)
        root.append(btns)
        dialog.set_child(root)
        dialog.present()

    # ------------------------------------------------------------------
    # Menu contextuel
    # ------------------------------------------------------------------

    def _show_context_menu(
        self,
        anchor: Gtk.Widget,
        x: float,
        y: float,
        item: Optional[FileItem],
        target_dir: str,
    ) -> None:
        if self._active_popover is not None:
            old = self._active_popover
            self._active_popover = None
            old.popdown()

        popover = Gtk.Popover()
        popover.set_has_arrow(False)
        popover.set_parent(anchor)

        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)

        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        menu_box.add_css_class("context-menu-box")

        def add_item(label: str, cb: Callable[[], None], sensitive: bool = True, destructive: bool = False) -> None:
            btn = Gtk.Button(label=label)
            btn.set_halign(Gtk.Align.FILL)
            lbl = btn.get_child()
            if isinstance(lbl, Gtk.Label):
                lbl.set_xalign(0)
            btn.set_sensitive(sensitive)
            if destructive:
                btn.add_css_class("destructive")
            btn.connect("clicked", lambda _b: (popover.popdown(), cb()))
            menu_box.append(btn)

        paste_dir = item.path if (item and item.is_dir) else target_dir

        if item is not None:
            add_item("Ouvrir", lambda: self._activate_path(item.path))
            if not item.is_dir:
                add_item("Ouvrir avec…", lambda: self._open_with_dialog(item))
            add_item("Aperçu rapide (Espace)", lambda: self._open_quicklook(item.path))
            if item.is_dir:
                add_item("Ajouter aux favoris", lambda: self._add_favorite(item.path))
            menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        add_item("Ouvrir un terminal ici", lambda: self._open_terminal(paste_dir))
        add_item("Nouveau dossier…", lambda: self._prompt_new_folder(paste_dir))
        menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        if item is not None:
            add_item("Copier", self._copy_selection)
            add_item("Couper", self._cut_selection)
        add_item("Coller", lambda: self._paste_into(paste_dir), sensitive=clipboard.has_items())

        if item is not None:
            menu_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            add_item("Renommer…", lambda: self._prompt_rename(item.path))
            add_item("Mettre à la corbeille", lambda: self._trash_selection(), destructive=True)

        popover.set_child(menu_box)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()

    def _on_popover_closed(self, popover: Gtk.Popover) -> None:
        GLib.idle_add(self._cleanup_popover, popover)

    def _cleanup_popover(self, popover: Gtk.Popover) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        if popover is self._active_popover:
            self._active_popover = None
        return False

    def _open_terminal(self, directory: str) -> None:
        ok, err = open_terminal_in(directory)
        self._set_status(err if not ok else f"Terminal ouvert dans {directory}")

    # ------------------------------------------------------------------
    # Dialogues Nouveau dossier / Renommer
    # ------------------------------------------------------------------

    def _show_name_dialog(
        self,
        title: str,
        prompt: str,
        initial_value: str,
        confirm_label: str,
        on_confirm: Callable[[str], None],
    ) -> None:
        dialog = Gtk.Window(title=title, transient_for=self, modal=True, default_width=380, resizable=False)
        dialog.add_css_class("mac-window")
        if self._dark_theme:
            dialog.add_css_class("dark-theme")

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)
        box.append(Gtk.Label(label=prompt, xalign=0))

        entry = Gtk.Entry()
        entry.set_text(initial_value)
        entry.select_region(0, len(Path(initial_value).stem) if "." in initial_value else len(initial_value))
        box.append(entry)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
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
        btns.append(cancel_btn)
        btns.append(ok_btn)
        box.append(btns)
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
                on_success=lambda res: (
                    self._undo.push(UndoEntry(kind="mkdir", src="", dst=res or "", label=f"création de {name}")) if res else None,
                    self._set_status(f"Dossier « {name} » créé."),
                    self._refresh_current_view(select_path=res),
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
                on_success=lambda res: (
                    self._undo.push(UndoEntry(kind="rename", src=src_path, dst=res or "", label=f"renommage en {new_name}")) if res else None,
                    self._set_status(f"Renommé en « {new_name} »."),
                    self._refresh_current_view(select_path=res),
                ),
                on_error=lambda err: self._set_status(f"Erreur : {err}"),
            ),
        )
