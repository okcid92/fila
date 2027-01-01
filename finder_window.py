"""
finder_window.py — Fenêtre principale du Finder.

Contrôleur : navigation, onglets, chargement des vues, recherche, sélection et
opérations sur les fichiers. L'état affiché vient de trois sources :
- les réglages persistés (`AppSettings`), modifiés par les menus et relus ici ;
- l'onglet courant (`Tab`) ;
- la sélection (`_selected_items`).

Les vues sont dans finder_views.py, les menus dans finder_menus.py, les fenêtres
secondaires dans finder_dialogs.py, Git/serveurs/Drive dans finder_integrations.py.
"""

from __future__ import annotations

import os
import shutil
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

import file_extras
import finder_views
import trash_store
from app_icons import app_icon_image
from app_settings import AppSettings
from file_index import search_index
from disk_usage_window import DiskUsageWindow
from file_model import (
    KIND_ORDER,
    DirectoryMonitor,
    FavoritesStore,
    FileItem,
    UndoEntry,
    UndoStack,
    arrange_items,
    enumerate_directory_async,
    items_from_paths_sync,
    kind_of,
)
from file_ops import (
    clipboard,
    copy_item_sync,
    create_folder_async,
    create_folder_sync,
    format_size,
    open_terminal_in,
    open_with_default_app,
    paste_batch_sync,
    path_lexists,
    rename_item_async,
    run_async,
    trash_item_sync,
)
from file_tags import TAGS, TagIndex, get_tags, toggle_tag_on_paths
from finder_dialogs import (
    BatchRenameDialog,
    InfoWindow,
    MacDialog,
    SettingsWindow,
    ask_name,
    confirm,
    push_button,
    window_controls,
)
from finder_integrations import IntegrationsMixin
from finder_menus import VIEWS, ContextMenuMixin, main_menu, sort_menu
from finder_views import (
    FileListView,
    GalleryView,
    IconGridView,
    ItemsView,
    MetadataPreviewPanel,
    MillerColumn,
    attach_drop_target,
    tag_dots,
)
from gdrive_rclone import drive_root_of, is_drive_root, mounted_drives
from gio_location import (
    RECENTS_LOCATION,
    TAG_PREFIX,
    is_remote_location,
    is_virtual_location,
    location_title,
    normalize_location,
    parent_location,
    split_breadcrumbs,
)
from git_integration import GitStatus
from quicklook import QuickLookWindow

SEARCH_LIMIT = 1000
STATUS_MESSAGE_MS = 5000
ICON_STEPS = (32, 48, 64, 80, 96, 128, 160)

# action -> réglage booléen
TOGGLE_ACTIONS = {
    "show-hidden": "show_hidden",
    "show-sidebar": "show_sidebar",
    "show-preview": "show_preview",
    "show-path-bar": "show_path_bar",
    "show-status-bar": "show_status_bar",
    "show-menu-bar": "show_menu_bar",
    "folders-first": "folders_first",
    "sort-desc": "sort_desc",
}


@dataclass
class Tab:
    """État propre à un onglet. Les vues, elles, sont partagées."""

    location: str
    view_mode: str
    history: list[str] = field(default_factory=list)
    history_index: int = 0
    selected: list[str] = field(default_factory=list)


class FinderWindow(IntegrationsMixin, ContextMenuMixin, Gtk.ApplicationWindow):
    """Fenêtre principale du gestionnaire de fichiers Finder."""

    def __init__(
        self,
        app: Gtk.Application,
        settings: AppSettings,
        initial_path: Optional[str] = None,
        on_toggle_spotlight: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(application=app, title="Finder", default_width=1120, default_height=700)
        self.add_css_class("mac-window")
        self._settings = settings
        self._on_toggle_spotlight = on_toggle_spotlight
        self._quicklook: Optional[QuickLookWindow] = None
        self._gdrive_guide: Optional[Gtk.Window] = None

        start = normalize_location(initial_path or str(Path.home()))
        self._tabs = [Tab(start, settings["view_mode"], [start])]
        self._tab_index = 0
        self._current_dir = start

        self._selected_items: list[FileItem] = []
        self._pending_select: list[str] = []
        self._search_query = ""
        self._search_scope = "folder"  # folder | home | root
        self._search_kind = ""

        self._miller_columns: list[MillerColumn] = []
        self._active_column = 0
        self._column_preview: Optional[Gtk.Widget] = None
        self._cancellables: list[Gio.Cancellable] = []
        self._load_token = 0
        self._refresh_id = 0
        self._monitor: Optional[DirectoryMonitor] = None
        self._activating = False
        self._status_timer = 0
        self._count_text = ""
        self._free_text = ""

        self._favorites = FavoritesStore()
        self._tag_index = TagIndex()
        self._undo = UndoStack()
        self._active_popover: Optional[Gtk.Popover] = None
        self._batch_cancel: Optional[threading.Event] = None
        self._running_ops = 0
        self._closed = False
        self._volumes = Gio.VolumeMonitor.get()
        self._volume_handlers = [
            self._volumes.connect(sig, lambda *_a: self._rebuild_sidebar()) for sig in ("mount-added", "mount-removed", "mount-changed")
        ]

        finder_views.SHOW_EXTENSIONS = settings["show_extensions"]
        self._register_actions()
        self._build_ui()
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key_pressed)
        self.add_controller(keys)
        settings.connect(self._on_setting_changed)
        # Pas « destroy » : il n'est émis qu'une fois la dernière référence Python disparue
        self.connect("close-request", self._on_close_request)
        self._navigate_to(start, push_history=False)

    @property
    def is_working(self) -> bool:
        """Une opération qu'il ne faut pas interrompre est en cours (copie, archive, pull…)."""
        return self._batch_cancel is not None or self._running_ops > 0 or self._git_pulling

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._closed = True
        self._settings.disconnect(self._on_setting_changed)
        for handler in self._volume_handlers:
            self._volumes.disconnect(handler)
        self._cancel_loads()
        for source in (self._refresh_id, self._status_timer):
            if source:
                GLib.source_remove(source)
        self._refresh_id = self._status_timer = 0
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None
        return False

    @property
    def _tab(self) -> Tab:
        return self._tabs[self._tab_index]

    @property
    def _view_mode(self) -> str:
        return self._tab.view_mode

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _register_actions(self) -> None:
        def go(enum: GLib.UserDirectory) -> Callable[[], None]:
            return lambda: self._navigate_to(GLib.get_user_special_dir(enum) or str(Path.home()))

        actions: dict[str, Callable[[], object]] = {
            "new-tab": self._new_tab, "close-tab": self._close_tab,
            "open": self._open_selection, "info": self._show_info,
            "new-folder": lambda: self._prompt_new_folder(self._current_dir),
            "folder-from-selection": self._folder_from_selection,
            "rename": self._rename_selection, "compress": self._compress_selection,
            "duplicate": self._duplicate_selection, "make-alias": self._alias_selection,
            "quicklook": self._toggle_quicklook,
            "trash": self._trash_selection, "empty-trash": self._confirm_empty_trash,
            "undo": self._perform_undo, "cut": self._cut_selection, "copy": self._copy_selection,
            "paste": lambda: self._paste_into(self._current_dir), "copy-path": self._copy_path,
            "select-all": self._select_all, "focus-search": lambda: self._search_entry.grab_focus(),
            "refresh": self._refresh_current_view, "toggle-theme": self._toggle_theme,
            "back": self._go_back, "forward": self._go_forward, "parent": self._go_parent,
            "go-recents": lambda: self._navigate_to(RECENTS_LOCATION),
            "go-home": lambda: self._navigate_to(str(Path.home())),
            "go-documents": go(GLib.UserDirectory.DIRECTORY_DOCUMENTS),
            "go-desktop": go(GLib.UserDirectory.DIRECTORY_DESKTOP),
            "go-downloads": go(GLib.UserDirectory.DIRECTORY_DOWNLOAD),
            "go-trash": self._go_trash,
            "edit-path": self._show_path_entry,
            "connect-server": self._prompt_network_connect, "google-drive": self._open_google_drive,
            "open-terminal": lambda: self._open_terminal(self._current_dir),
            "spotlight": lambda: self._on_toggle_spotlight() if self._on_toggle_spotlight else None,
            "disk-usage": self._show_disk_usage,
            "settings": lambda: SettingsWindow(self, self._settings).present(),
        }
        for name, handler in actions.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, h=handler: h())
            self.add_action(action)

        self._state_actions: dict[str, Gio.SimpleAction] = {}
        for name, key in TOGGLE_ACTIONS.items():
            action = Gio.SimpleAction.new_stateful(name, None, GLib.Variant("b", self._settings[key]))
            action.connect("activate", lambda _a, _p, k=key: self._settings.set(k, not self._settings[k]))
            self._state_actions[key] = action
            self.add_action(action)
        for name, key in (("sort-by", "sort_by"), ("group-by", "group_by"), ("view-mode", "view_mode")):
            action = Gio.SimpleAction.new_stateful(name, GLib.VariantType("s"), GLib.Variant("s", self._settings[key]))
            handler = self._set_view_mode if key == "view_mode" else (lambda value, k=key: self._settings.set(k, value))
            action.connect("activate", lambda _a, p, h=handler: h(p.get_string()))
            self._state_actions[key] = action
            self.add_action(action)

    def _on_setting_changed(self, key: str, value: Any) -> None:
        action = self._state_actions.get(key)
        if action is not None and key != "view_mode":
            action.set_state(GLib.Variant("b" if isinstance(value, bool) else "s", value))
        if key in ("show_hidden", "sort_by", "sort_desc", "group_by", "folders_first"):
            self._queue_refresh()
        elif key == "show_extensions":
            finder_views.SHOW_EXTENSIONS = value
            for view in self._visible_views():
                view.refresh_cells()
        elif key == "icon_size":
            self._icon_view.set_icon_size(value)
        elif key == "show_preview":
            self._update_preview()
        else:
            self._apply_chrome()

    def _toggle_theme(self) -> None:
        dark = Gtk.Settings.get_default().get_property("gtk-application-prefer-dark-theme")
        self._settings.set("appearance", "light" if dark else "dark")

    def _toggle_hidden(self) -> None:
        self._settings.set("show_hidden", not self._settings["show_hidden"])

    # ------------------------------------------------------------------
    # Construction de l'interface
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # Barre de titre vide : la barre latérale monte jusqu'en haut, comme sur macOS
        self.set_titlebar(Gtk.Box(visible=False))

        self._paned = Gtk.Paned(position=212, shrink_start_child=False, shrink_end_child=False, resize_start_child=False)
        self._sidebar = self._build_sidebar()
        self._paned.set_start_child(self._sidebar)

        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main.append(self._build_toolbar())
        self._tab_bar = Gtk.Box(spacing=3, homogeneous=False)
        self._tab_bar.add_css_class("tab-bar")
        main.append(self._tab_bar)
        main.append(self._build_scope_bar())
        main.append(self._build_trash_bar())
        main.append(self._build_content())
        main.append(self._build_progress())

        path_scroll = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, hscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self._breadcrumb_box = Gtk.Box()
        self._breadcrumb_box.add_css_class("path-bar")
        path_scroll.set_child(self._breadcrumb_box)
        self._path_bar = path_scroll
        main.append(path_scroll)
        main.append(self._build_status_bar())
        self._paned.set_end_child(main)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._menu_bar = Gtk.PopoverMenuBar.new_from_model(main_menu())
        outer.append(self._menu_bar)
        self._paned.set_vexpand(True)
        outer.append(self._paned)
        self.set_child(outer)
        self._rebuild_sidebar()
        self._apply_chrome()

    def _apply_chrome(self) -> None:
        """Affiche ou masque les barres selon les réglages."""
        shown = self._settings["show_sidebar"]
        self._sidebar.set_visible(shown)
        self._toolbar_controls.set_visible(not shown)
        (self._paned.remove_css_class if shown else self._paned.add_css_class)("no-sidebar")
        self._menu_bar.set_visible(self._settings["show_menu_bar"])
        self._path_bar.set_visible(self._settings["show_path_bar"])
        self._status_bar.set_visible(self._settings["show_status_bar"])

    def _build_toolbar(self) -> Gtk.Widget:
        bar = Gtk.Box(spacing=8)
        bar.add_css_class("mac-toolbar")

        def capsule() -> Gtk.Box:
            box = Gtk.Box(valign=Gtk.Align.CENTER)
            box.add_css_class("glass-capsule")
            return box

        def button(icon: str, tip: str, action: str) -> Gtk.Button:
            btn = Gtk.Button(icon_name=icon, tooltip_text=tip, action_name=action, valign=Gtk.Align.CENTER, focus_on_click=False)
            history.append(btn)
            return btn

        self._toolbar_controls = window_controls()
        bar.append(self._toolbar_controls)
        history = capsule()
        bar.append(history)
        self._back_btn = button("go-previous-symbolic", "Précédent (Alt+←)", "win.back")
        self._fwd_btn = button("go-next-symbolic", "Suivant (Alt+→)", "win.forward")

        # Titre du dossier, ou champ de saisie d'un chemin (Ctrl+L)
        self._path_stack = Gtk.Stack(hexpand=True, valign=Gtk.Align.CENTER, hhomogeneous=False)
        self._title_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self._title_label.add_css_class("window-title")
        self._path_stack.add_named(self._title_label, "title")
        self._path_entry = Gtk.Entry(placeholder_text="Aller au dossier : /chemin ou sftp://…", hexpand=True)
        self._path_entry.connect("activate", self._on_path_entry_activate)
        self._path_stack.add_named(self._path_entry, "entry")
        bar.append(self._path_stack)

        segment = Gtk.Box(valign=Gtk.Align.CENTER)
        segment.add_css_class("segmented")
        for i, (key, label) in enumerate(VIEWS):
            btn = Gtk.ToggleButton(icon_name=f"kms-{key}-symbolic", tooltip_text=f"{label} (Ctrl+{i + 1})", focus_on_click=False)
            btn.set_action_name("win.view-mode")
            btn.set_action_target_value(GLib.Variant("s", key))
            segment.append(btn)
        bar.append(segment)

        def menu_button(icon: str, tip: str, menu: Gio.Menu) -> None:
            btn = Gtk.MenuButton(icon_name=icon, tooltip_text=tip, menu_model=menu, valign=Gtk.Align.CENTER)
            actions.append(btn)

        actions = capsule()
        bar.append(actions)
        menu_button("kms-group-symbolic", "Trier et grouper", sort_menu())
        self._tag_btn = Gtk.MenuButton(icon_name="kms-tag-symbolic", tooltip_text="Tags", valign=Gtk.Align.CENTER)
        self._tag_btn.set_create_popup_func(self._build_tag_popover)
        actions.append(self._tag_btn)
        menu_button("kms-more-symbolic", "Plus d'actions", main_menu())

        self._search_entry = Gtk.SearchEntry(placeholder_text="Rechercher", width_chars=16, valign=Gtk.Align.CENTER)
        self._search_entry.add_css_class("mac-search")
        self._search_entry.connect("search-changed", self._on_search_changed)
        bar.append(self._search_entry)
        return Gtk.WindowHandle(child=bar)

    def _build_tag_popover(self, button: Gtk.MenuButton) -> None:
        popover = Gtk.Popover(has_arrow=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("context-menu-box")
        items = self._local_selection(quiet=True)
        if not items:
            box.append(Gtk.Label(label="Sélectionnez un élément à taguer.", margin_top=6, margin_bottom=6, margin_start=9, margin_end=9))
        for tag, _css in TAGS if items else ():
            row = Gtk.Box(spacing=8)
            row.append(tag_dots([tag]))
            row.append(Gtk.Label(label=tag, xalign=0, hexpand=True))
            if all(tag in it.tags for it in items):
                row.append(Gtk.Image(icon_name="object-select-symbolic"))
            btn = Gtk.Button(child=row)
            btn.connect("clicked", lambda _b, t=tag: (popover.popdown(), self._toggle_tag([it.path for it in items], t)))
            box.append(btn)
        popover.set_child(box)
        button.set_popover(popover)

    def _build_scope_bar(self) -> Gtk.Widget:
        self._scope_bar = Gtk.Box(spacing=4, visible=False)
        self._scope_bar.add_css_class("scope-bar")
        self._scope_bar.append(Gtk.Label(label="Rechercher :"))
        self._scope_buttons: dict[str, Gtk.ToggleButton] = {}
        first: Optional[Gtk.ToggleButton] = None
        for key, label in (("folder", ""), ("home", "Dossier personnel"), ("root", "Cet ordinateur")):
            btn = Gtk.ToggleButton(label=label, focus_on_click=False, active=first is None)
            if first is None:
                first = btn
            else:
                btn.set_group(first)
            btn.connect("toggled", lambda b, k=key: self._set_search(scope=k) if b.get_active() else None)
            self._scope_buttons[key] = btn
            self._scope_bar.append(btn)
        self._scope_bar.append(Gtk.Box(hexpand=True))
        kinds = Gtk.DropDown.new_from_strings(["Tous les types", *KIND_ORDER])
        kinds.connect("notify::selected", lambda d, _p: self._set_search(kind=KIND_ORDER[d.get_selected() - 1] if d.get_selected() else ""))
        self._scope_bar.append(kinds)
        return self._scope_bar

    def _build_trash_bar(self) -> Gtk.Widget:
        self._trash_bar = Gtk.Box(spacing=8, visible=False)
        self._trash_bar.add_css_class("scope-bar")
        self._trash_bar.append(Gtk.Label(label="Corbeille", hexpand=True, xalign=0))
        self._trash_bar.append(push_button("Remettre", self._restore_selection))
        self._trash_bar.append(push_button("Vider", self._confirm_empty_trash))
        return self._trash_bar

    def _build_content(self) -> Gtk.Widget:
        shared = {
            "on_selection_change": self._on_selection_changed,
            "on_activate": self._on_item_activated,
            "on_right_click": lambda w, x, y, it: self._show_context_menu(w, x, y, it, self._current_dir),
            "on_drop_paths": self._handle_drop,
            "get_dir": lambda: self._current_dir if self._is_local_dir(self._current_dir) else None,
        }
        self._icon_view = IconGridView(icon_size=self._settings["icon_size"], **shared)
        self._list_view = FileListView(on_sort=self._on_header_sort, **shared)
        self._gallery_view = GalleryView(single=True, **shared)
        self._views: dict[str, ItemsView] = {"icons": self._icon_view, "list": self._list_view, "gallery": self._gallery_view}

        self._stack = Gtk.Stack(vexpand=True, hexpand=True)
        for key, view in self._views.items():
            self._stack.add_named(view, key)
        self._miller_box = Gtk.Box(vexpand=True)
        self._miller_box.add_css_class("miller-columns-container")
        self._miller_scroll = Gtk.ScrolledWindow(child=self._miller_box, vscrollbar_policy=Gtk.PolicyType.NEVER)
        self._stack.add_named(self._miller_scroll, "columns")

        self._preview_slot = Gtk.Box()
        row = Gtk.Box(vexpand=True, overflow=Gtk.Overflow.HIDDEN)  # coins arrondis
        row.add_css_class("content-card")
        row.append(self._stack)
        row.append(self._preview_slot)
        return row

    def _build_progress(self) -> Gtk.Widget:
        self._progress_box = Gtk.Box(spacing=12, visible=False)
        self._progress_box.add_css_class("progress-bar-strip")
        self._progress_label = Gtk.Label(xalign=0)
        self._progress_bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self._progress_box.append(self._progress_label)
        self._progress_box.append(self._progress_bar)
        self._progress_box.append(push_button("Annuler", self._cancel_batch))
        return self._progress_box

    def _build_status_bar(self) -> Gtk.Widget:
        self._status_bar = Gtk.CenterBox()
        self._status_bar.add_css_class("status-bar")
        self._git_status = GitStatus(is_repo=False)
        self._git_pulling = False
        self._git_btn = Gtk.Button(tooltip_text="Git : récupérer les changements, commits récents, changer de branche", visible=False, valign=Gtk.Align.CENTER)
        self._git_btn.add_css_class("git-branch-btn")
        self._git_btn.connect("clicked", self._on_git_btn_clicked)
        self._status_bar.set_start_widget(self._git_btn)
        self._status_label = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE)
        self._status_bar.set_center_widget(self._status_label)
        self._size_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, len(ICON_STEPS) - 1, 1)
        self._size_scale.set_size_request(110, -1)
        self._size_scale.set_tooltip_text("Taille des icônes")
        self._size_scale.set_valign(Gtk.Align.CENTER)
        nearest = min(range(len(ICON_STEPS)), key=lambda i: abs(ICON_STEPS[i] - self._settings["icon_size"]))
        self._size_scale.set_value(nearest)
        self._size_scale.connect("value-changed", lambda s: self._settings.set("icon_size", ICON_STEPS[round(s.get_value())]))
        self._status_bar.set_end_widget(self._size_scale)
        return self._status_bar

    # ------------------------------------------------------------------
    # Barre latérale
    # ------------------------------------------------------------------

    def _build_sidebar(self) -> Gtk.Widget:
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.add_css_class("mac-sidebar")
        sidebar.set_size_request(180, -1)
        top = Gtk.Box()
        top.add_css_class("sidebar-top")
        top.append(window_controls())
        sidebar.append(Gtk.WindowHandle(child=top))
        self._sidebar_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._sidebar_content.add_css_class("sidebar-content")
        sidebar.append(Gtk.ScrolledWindow(child=self._sidebar_content, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self._sidebar_rows: dict[str, tuple[Gtk.ListBox, Gtk.ListBoxRow]] = {}
        return sidebar

    def _rebuild_sidebar(self) -> None:
        focus = self.get_focus()
        if focus is not None and focus.is_ancestor(self._sidebar_content):
            self.set_focus(None)  # sinon GTK donne le focus à « Récents » et le sélectionne
        child = self._sidebar_content.get_first_child()
        while child is not None:
            self._sidebar_content.remove(child)
            child = self._sidebar_content.get_first_child()
        self._sidebar_rows.clear()

        favorites = self._sidebar_section("Favoris")
        self._sidebar_row(favorites, "Récents", "document-open-recent-symbolic", RECENTS_LOCATION)
        for fav in self._favorites.local_items:
            path = normalize_location(fav["path"])
            if path in self._sidebar_rows:
                continue
            if is_drive_root(path):  # ajouté par une ancienne version : le Drive est sous Emplacements
                self._favorites.remove(path)
                continue
            row = self._sidebar_row(favorites, fav["label"], fav.get("icon", "folder-symbolic"), path)
            click = Gtk.GestureClick(button=3)
            click.connect("pressed", lambda _g, _n, x, y, w=row, p=path: self._show_favorite_menu(w, x, y, p))
            row.add_controller(click)

        places = self._sidebar_section("Emplacements")
        if "/" not in self._sidebar_rows:
            self._sidebar_row(places, socket.gethostname(), "drive-harddisk-symbolic", "/")
        for mount in self._volumes.get_mounts():
            root = mount.get_root()
            location = normalize_location(root.get_path() or root.get_uri())
            if mount.is_shadowed() or location in self._sidebar_rows or is_remote_location(root.get_uri()):
                continue
            can_eject = mount.can_eject() or mount.can_unmount()
            self._sidebar_row(places, mount.get_name(), "drive-removable-media-symbolic", location,
                              (lambda m=mount: self._eject_mount(m)) if can_eject else None)
        for fav in self._favorites.remote_items:
            self._sidebar_row(places, fav["label"], "network-server-symbolic", fav["path"], lambda u=fav["path"]: self._disconnect_network(u))
        self._sidebar_row(places, "Corbeille", "user-trash-symbolic", normalize_location(trash_store.files_dir()))
        drives = mounted_drives()
        drive_row = self._sidebar_action(places, "Google Drive", "kms-cloud-symbolic", "google-drive", "Ouvrir Google Drive",
                                         (lambda: self._eject_drives(drives)) if drives else None)
        for path in drives:
            self._sidebar_rows[path] = (places, drive_row)
        if len(drives) == 1:
            attach_drop_target(drive_row, self._handle_drop, lambda: drives[0])
        self._sidebar_action(places, "Connexion au serveur…", "network-server-symbolic", "connect-server", "Se connecter à un serveur SSH ou SMB (Ctrl+K)")

        tags = self._sidebar_section("Tags")
        for tag, _css in TAGS:
            self._sidebar_row(tags, tag, "", TAG_PREFIX + tag)
        self._sync_sidebar()

    def _sidebar_section(self, title: str) -> Gtk.ListBox:
        label = Gtk.Label(label=title, xalign=0)
        label.add_css_class("sidebar-section-title")
        self._sidebar_content.append(label)
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        listbox.add_css_class("sidebar-list")
        listbox.connect("row-activated", lambda _lb, row: self._on_sidebar_row_activated(row))
        self._sidebar_content.append(listbox)
        return listbox

    def _sidebar_row(self, listbox: Gtk.ListBox, label: str, icon: str, location: str, eject: Optional[Callable[[], object]] = None) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=8)
        box.append(Gtk.Image(icon_name=icon, pixel_size=16) if icon else tag_dots([label]))
        box.append(Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END))
        if eject is not None:
            btn = Gtk.Button(icon_name="media-eject-symbolic", tooltip_text="Éjecter", valign=Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b: eject())
            box.append(btn)
        row = Gtk.ListBoxRow(child=box)
        row.location = location
        listbox.append(row)
        self._sidebar_rows[location] = (listbox, row)
        if location == normalize_location(trash_store.files_dir()):
            attach_drop_target(row, lambda paths, _d, _m: self._trash_paths(paths), lambda: location)
        elif self._is_local_dir(location):
            attach_drop_target(row, self._handle_drop, lambda: location)
        return row

    @staticmethod
    def _sidebar_action(
        listbox: Gtk.ListBox, label: str, icon: str, action: str, tip: str, eject: Optional[Callable[[], object]] = None,
    ) -> Gtk.ListBoxRow:
        """Ligne qui lance une commande au lieu d'ouvrir un emplacement."""
        box = Gtk.Box(spacing=8)
        box.append(Gtk.Image(icon_name=icon, pixel_size=16))
        box.append(Gtk.Label(label=label, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END))
        if eject is not None:
            btn = Gtk.Button(icon_name="media-eject-symbolic", tooltip_text="Déconnecter", valign=Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b: eject())
            box.append(btn)
        row = Gtk.ListBoxRow(child=box, tooltip_text=tip)
        row.action = action
        listbox.append(row)
        return row

    def _on_sidebar_row_activated(self, row: Gtk.ListBoxRow) -> None:
        action = getattr(row, "action", None)
        if action is None:
            self._navigate_to(row.location)
        else:
            self._sync_sidebar()  # la sélection reste sur le dossier affiché
            self.activate_action(f"win.{action}", None)

    def _sync_sidebar(self) -> None:
        current = self._sidebar_rows.get(self._current_dir)
        for listbox in {id(lb): lb for lb, _row in self._sidebar_rows.values()}.values():
            listbox.unselect_all()
        if current is not None:
            current[0].select_row(current[1])

    def _show_favorite_menu(self, anchor: Gtk.Widget, x: float, y: float, path: str) -> None:
        popover = Gtk.Popover(has_arrow=False)
        popover.set_parent(anchor)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("context-menu-box")
        for label, handler in (
            ("Ouvrir dans un nouvel onglet", lambda: self._new_tab(path)),
            ("Lire les informations", lambda: self._show_info_for(path)),
            ("Retirer de la barre latérale", lambda: self._remove_favorite(path)),
        ):
            btn = Gtk.Button(child=Gtk.Label(label=label, xalign=0))
            btn.connect("clicked", lambda _b, h=handler: (popover.popdown(), GLib.idle_add(lambda: h() and False)))
            box.append(btn)
        popover.set_child(box)
        popover.connect("closed", self._on_popover_closed)
        popover.popup()

    def _add_favorite(self, path: str) -> None:
        if self._favorites.add(path):
            self._rebuild_sidebar()
        else:
            self._set_status("Ce dossier est déjà dans la barre latérale.")

    def _remove_favorite(self, path: str) -> None:
        if self._favorites.remove(path):
            self._rebuild_sidebar()

    def _eject_mount(self, mount: Gio.Mount) -> None:
        name = mount.get_name()
        ejecting = mount.can_eject()

        def done(m: Gio.Mount, res: Gio.AsyncResult) -> None:
            try:
                (m.eject_with_operation_finish if ejecting else m.unmount_with_operation_finish)(res)
                self._set_status(f"« {name} » peut être retiré.")
            except GLib.Error as exc:
                self._set_status(f"Éjection impossible : {exc.message}")

        start = mount.eject_with_operation if ejecting else mount.unmount_with_operation
        start(Gio.MountUnmountFlags.NONE, Gtk.MountOperation.new(self), None, done)

    # ------------------------------------------------------------------
    # Onglets
    # ------------------------------------------------------------------

    def _new_tab(self, location: Optional[str] = None) -> None:
        if location is None:
            choice = self._settings["new_tab_location"]
            location = {"home": str(Path.home()), "recents": RECENTS_LOCATION, "current": self._current_dir}[choice]
        self._save_tab()
        location = normalize_location(location)
        self._tabs.append(Tab(location, self._view_mode, [location]))
        self._show_tab(len(self._tabs) - 1)

    def open_location(self, location: str, select: Optional[list[str]] = None) -> None:
        """Affiche un emplacement demandé par une autre application, sans perdre l'onglet courant."""
        location = normalize_location(location)
        if location != self._current_dir:
            self._new_tab(location)
        if select:
            self._navigate_to(location, push_history=False, select=select)

    def _close_tab(self, index: Optional[int] = None) -> None:
        index = self._tab_index if index is None else index
        if len(self._tabs) == 1:
            self.close()
            return
        self._save_tab()
        del self._tabs[index]
        target = self._tab_index - 1 if index < self._tab_index else min(self._tab_index, len(self._tabs) - 1)
        self._show_tab(target)

    def _save_tab(self) -> None:
        self._tab.location = self._current_dir
        self._tab.selected = [it.path for it in self._selected_items]

    def _select_tab(self, index: int) -> None:
        if index != self._tab_index:
            self._save_tab()
            self._show_tab(index % len(self._tabs))

    def _show_tab(self, index: int) -> None:
        self._tab_index = index
        self._navigate_to(self._tab.location, push_history=False, select=self._tab.selected)

    def _rebuild_tab_bar(self) -> None:
        child = self._tab_bar.get_first_child()
        while child is not None:
            self._tab_bar.remove(child)
            child = self._tab_bar.get_first_child()
        self._tab_bar.set_visible(len(self._tabs) > 1)
        for i, tab in enumerate(self._tabs):
            box = Gtk.CenterBox(hexpand=True)
            box.add_css_class("tab")
            if i == self._tab_index:
                box.add_css_class("current")
            close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Fermer l'onglet", valign=Gtk.Align.CENTER)
            close.connect("clicked", lambda _b, n=i: self._close_tab(n))
            box.set_start_widget(close)
            box.set_center_widget(Gtk.Label(label=self._title_of(tab.location), ellipsize=Pango.EllipsizeMode.MIDDLE))
            click = Gtk.GestureClick(button=1)
            click.connect("released", lambda _g, _n, _x, _y, n=i: self._select_tab(n))
            box.add_controller(click)
            self._tab_bar.append(box)
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Nouvel onglet (Ctrl+T)", action_name="win.new-tab")
        add.add_css_class("tab-new")
        self._tab_bar.append(add)

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    @staticmethod
    def _title_of(location: str) -> str:
        if location == normalize_location(trash_store.files_dir()):
            return "Corbeille"
        return "Google Drive" if is_drive_root(location) else location_title(location)

    @staticmethod
    def _is_local_dir(location: str) -> bool:
        """True si l'on peut créer, coller ou déposer des fichiers à cet emplacement."""
        return not (is_remote_location(location) or is_virtual_location(location) or trash_store.is_in_trash(location))

    def _is_flat_listing(self) -> bool:
        """Résultats épars (recherche, récents, tag) plutôt que contenu d'un dossier."""
        return bool(self._search_query) or is_virtual_location(self._current_dir)

    def _navigate_to(self, location: str, push_history: bool = True, select: Optional[list[str]] = None) -> None:
        if self._search_query or self._search_entry.get_text():
            self._search_query = ""
            self._search_entry.set_text("")
        self._scope_bar.set_visible(False)
        self._set_location(normalize_location(location), push_history)
        self._selected_items = []
        self._refresh_current_view(select or [])

    def _set_location(self, location: str, push_history: bool = True) -> None:
        """Met à jour tout ce qui dépend du dossier courant, sans recharger la vue."""
        self._current_dir = location
        tab = self._tab
        tab.location = location
        if push_history and (not tab.history or tab.history[tab.history_index] != location):
            tab.history = [*tab.history[: tab.history_index + 1], location]
            tab.history_index = len(tab.history) - 1
        self.lookup_action("back").set_enabled(tab.history_index > 0)
        self.lookup_action("forward").set_enabled(tab.history_index < len(tab.history) - 1)

        title = self._title_of(location)
        self._title_label.set_text(title)
        self.set_title(title)
        self._scope_buttons["folder"].set_label(f"« {title} »")
        self._trash_bar.set_visible(trash_store.is_in_trash(location))
        self._rebuild_breadcrumb(location)
        self._rebuild_tab_bar()
        self._sync_sidebar()
        self._sync_view_mode()
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None
        if not is_remote_location(location) and not is_virtual_location(location):
            self._monitor = DirectoryMonitor(location, on_changed=lambda _p: self._queue_refresh())
        self._refresh_git_status(location)
        self._free_text = ""
        if self._is_local_dir(location):
            run_async(
                lambda: shutil.disk_usage(location).free,
                lambda free: self._set_free_space(location, free),
                lambda _err: None,
            )

    def _set_free_space(self, location: str, free: int) -> None:
        if location == self._current_dir:
            self._free_text = f"{format_size(free)} disponibles"
            self._update_count()

    def _rebuild_breadcrumb(self, location: str) -> None:
        child = self._breadcrumb_box.get_first_child()
        while child is not None:
            self._breadcrumb_box.remove(child)
            child = self._breadcrumb_box.get_first_child()
        root = normalize_location(trash_store.files_dir()) if trash_store.is_in_trash(location) else drive_root_of(location)
        if root:
            crumbs = [(self._title_of(root), root)]
            path = root
            for part in Path(location).relative_to(root).parts:
                path = os.path.join(path, part)
                crumbs.append((part, path))
        else:
            crumbs = split_breadcrumbs(location)
        for idx, (label, target) in enumerate(crumbs):
            if idx:
                sep = Gtk.Image(icon_name="go-next-symbolic")
                sep.add_css_class("breadcrumb-sep")
                self._breadcrumb_box.append(sep)
            btn = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            btn.add_css_class("breadcrumb-segment")
            btn.connect("clicked", lambda _b, t=target: self._navigate_to(t))
            self._breadcrumb_box.append(btn)

    def _go_back(self) -> None:
        self._go_history(-1)

    def _go_forward(self) -> None:
        self._go_history(1)

    def _go_history(self, delta: int) -> None:
        tab = self._tab
        index = tab.history_index + delta
        if 0 <= index < len(tab.history):
            previous = self._current_dir
            tab.history_index = index
            self._navigate_to(tab.history[index], push_history=False, select=[previous])

    def _go_parent(self) -> None:
        parent = parent_location(self._current_dir)
        if parent != self._current_dir and self._current_dir != normalize_location(trash_store.files_dir()):
            self._navigate_to(parent, select=[self._current_dir])

    def _go_trash(self) -> None:
        self._navigate_to(trash_store.files_dir())

    def _reveal(self, path: str) -> None:
        self._navigate_to(parent_location(path), select=[path])

    def _show_path_entry(self) -> None:
        self._path_entry.set_text("" if is_virtual_location(self._current_dir) else self._current_dir)
        self._path_stack.set_visible_child_name("entry")
        self._path_entry.grab_focus()
        self._path_entry.select_region(0, -1)

    def _hide_path_entry(self) -> None:
        self._path_stack.set_visible_child_name("title")
        self._focus_view()

    def _on_path_entry_activate(self, entry: Gtk.Entry) -> None:
        raw = entry.get_text().strip()
        self._hide_path_entry()
        if is_remote_location(raw):
            self._connect_network_uri(raw)
            return
        path = os.path.expanduser(raw)
        if os.path.isdir(path):
            self._navigate_to(path)
        elif os.path.lexists(path):
            self._reveal(os.path.abspath(path))
        else:
            self._set_status(f"Dossier introuvable : {raw}")

    # ------------------------------------------------------------------
    # Chargement des vues
    # ------------------------------------------------------------------

    def _set_view_mode(self, mode: str) -> None:
        selected = self._pending_select or [it.path for it in self._selected_items]
        self._tab.view_mode = mode
        self._settings.set("view_mode", mode)
        self._sync_view_mode()
        self._refresh_current_view(selected)

    def _sync_view_mode(self) -> None:
        self._state_actions["view_mode"].set_state(GLib.Variant("s", self._view_mode))
        self._stack.set_visible_child_name(self._view_mode)
        self._size_scale.set_visible(self._view_mode == "icons")

    def _visible_views(self) -> list[ItemsView]:
        return list(self._miller_columns) if self._view_mode == "columns" else [self._views[self._view_mode]]

    def _current_view(self) -> Optional[ItemsView]:
        if self._view_mode != "columns":
            return self._views[self._view_mode]
        if not self._miller_columns:
            return None
        return self._miller_columns[min(self._active_column, len(self._miller_columns) - 1)]

    def _focus_view(self) -> None:
        view = self._current_view()
        if view is not None:
            view.view.grab_focus()

    def _focus_view_if_idle(self) -> None:
        """Après un chargement, donne le clavier aux fichiers, sauf pendant une saisie."""
        focus, view = self.get_focus(), self._current_view()
        if view is None or isinstance(focus, (Gtk.Editable, Gtk.TextView)):
            return
        if focus is None or not focus.is_ancestor(view):
            view.view.grab_focus()

    def _queue_refresh(self) -> None:
        """Regroupe les demandes rapprochées (réglages, surveillance du dossier)."""
        if not self._refresh_id:
            def run() -> bool:
                self._refresh_id = 0
                self._refresh_current_view()
                return False

            self._refresh_id = GLib.timeout_add(40, run)

    def _cancel_loads(self) -> None:
        while self._cancellables:
            self._cancellables.pop().cancel()

    def _refresh_current_view(self, select: Optional[list[str]] = None) -> None:
        """Recharge la vue. Sans `select`, la sélection actuelle est conservée."""
        if self._closed:  # opération terminée après la fermeture de la fenêtre
            return
        self._pending_select = [it.path for it in self._selected_items] if select is None else list(select)
        self._cancel_loads()
        self._load_token += 1
        if self._view_mode == "columns":
            self._load_columns()
            return
        view = self._views[self._view_mode]
        if getattr(view, "loaded_from", None) != self._listing_key():
            view.set_loading()
        view.loaded_from = self._listing_key()
        if view is self._list_view:
            view.set_grouped(self._settings["group_by"] != "none")
            view.show_sort(self._settings["sort_by"], self._settings["sort_desc"])
        self._fetch(self._current_dir, lambda items, err: self._fill_view(view, items, err))

    def _listing_key(self) -> tuple[str, str, str, str]:
        return (self._current_dir, self._search_query, self._search_scope, self._search_kind)

    def _fill_view(self, view: ItemsView, items: list[FileItem], err: Optional[str]) -> None:
        view.set_entries(items, err, self._empty_text())
        restored = view.select_paths_silently(self._pending_select)
        self._pending_select = []
        # La galerie sélectionne d'elle-même un élément
        self._selected_items = restored or view.get_selected_items()
        self._set_count(len(items) if not err else 0)
        self._update_preview()
        self._focus_view_if_idle()

    def _empty_text(self) -> str:
        if self._search_query:
            return "Aucun résultat"
        if self._current_dir == normalize_location(trash_store.files_dir()):
            return "La corbeille est vide"
        if self._current_dir.startswith(TAG_PREFIX):
            return "Aucun élément connu avec ce tag"
        return "Aucun élément"

    def _fetch(self, location: str, on_done: Callable[[list[FileItem], Optional[str]], None]) -> None:
        """Charge un emplacement, ou les résultats de recherche, puis trie et groupe."""
        token = self._load_token
        query = self._search_query
        cancel = Gio.Cancellable()
        self._cancellables.append(cancel)

        def finish(items: list[FileItem], err: Optional[str]) -> bool:
            if token != self._load_token or cancel.is_cancelled():
                return False
            if query and is_remote_location(location):
                items = [it for it in items if query.lower() in it.name.lower()]
            if query and self._search_kind:
                items = [it for it in items if kind_of(it) == self._search_kind]
            tagged = [it.path for it in items if it.tags and not is_remote_location(it.path)]
            if tagged:
                self._tag_index.add(tagged)
            s = self._settings
            if location == RECENTS_LOCATION and not query:
                items = arrange_items(items, "mtime", False, False, s["group_by"])
            else:
                items = arrange_items(items, s["sort_by"], s["sort_desc"], s["folders_first"], s["group_by"])
            on_done(items, err)
            return False

        if (query and not is_remote_location(location)) or is_virtual_location(location):
            hidden = self._settings["show_hidden"]
            recents = [
                info.get_uri() for info in Gtk.RecentManager.get_default().get_items() if info.is_local()
            ] if location == RECENTS_LOCATION else []

            def worker() -> None:
                paths = self._collect_paths(location, query, hidden, recents, cancel)
                if not cancel.is_cancelled():
                    GLib.idle_add(finish, items_from_paths_sync(paths), None)

            threading.Thread(target=worker, daemon=True).start()
            return
        enumerate_directory_async(location, show_hidden=self._settings["show_hidden"], cancellable=cancel, on_done=finish)

    def _collect_paths(self, location: str, query: str, hidden: bool, recents: list[str], cancel: Gio.Cancellable) -> list[str]:
        """Chemins d'une liste éparse. Exécuté dans un thread."""
        if location == RECENTS_LOCATION:
            paths = [p for p in (Gio.File.new_for_uri(u).get_path() for u in recents) if p and os.path.isfile(p)]
        elif location.startswith(TAG_PREFIX):
            paths = self._tag_index.paths_for(location[len(TAG_PREFIX):])
        else:
            paths = []
        if not query:
            return paths[:SEARCH_LIMIT]
        if self._search_scope == "folder" and is_virtual_location(location):
            return [p for p in paths if query.lower() in os.path.basename(p).lower()]
        root = {"folder": location, "home": str(Path.home()), "root": "/"}[self._search_scope]
        # Dossier pas encore indexé en entier : le lire sur le disque. Pour tout le PC, ce serait
        # trop long : on montre plutôt ce que l'index connaît déjà.
        hits = search_index(query, root, SEARCH_LIMIT, hidden, require_complete=self._search_scope == "folder")
        if hits is None:
            return file_extras.search_sync(root, query, hidden, SEARCH_LIMIT, cancel.is_cancelled)
        # L'index peut avoir du retard sur un dossier non surveillé : relire au moins celui affiché
        fresh = file_extras.search_sync(root, query, hidden, SEARCH_LIMIT, cancel.is_cancelled, recursive=False)
        return list(dict.fromkeys([*fresh, *(hit.path for hit in hits)]))[:SEARCH_LIMIT]

    # -- Colonnes ----------------------------------------------------------

    def _column_chain(self) -> list[str]:
        """Dossiers à afficher, de la racine (ou du dossier personnel) au dossier courant."""
        location = self._current_dir
        if self._is_flat_listing():
            return [location]
        trash = normalize_location(trash_store.files_dir())
        home = os.path.abspath(str(Path.home()))
        chain = [target for _label, target in split_breadcrumbs(location)]
        for root in (trash, home):
            if location == root or location.startswith(root + os.sep):
                return chain[chain.index(root):]
        return chain

    def _load_columns(self) -> None:
        chain = self._column_chain()
        # Garder les colonnes déjà affichées qui restent valables évite tout clignotement
        keep = 0
        key = (self._search_query, self._search_scope, self._search_kind)
        while keep < min(len(chain), len(self._miller_columns)) and self._miller_columns[keep].dir_path == chain[keep] \
                and self._miller_columns[keep].search_key == key:
            keep += 1
        self._truncate_columns(keep)
        for path in chain[keep:]:
            self._append_column(path)
        self._active_column = max(0, len(chain) - (1 if self._pending_select or len(chain) == 1 else 2))
        for idx, col in enumerate(self._miller_columns):
            self._fill_column(col, chain[idx + 1] if idx + 1 < len(chain) else None)
        self._mark_active_column()
        self._scroll_columns()

    def _truncate_columns(self, count: int) -> None:
        self._remove_column_preview()
        while len(self._miller_columns) > count:
            self._miller_box.remove(self._miller_columns.pop())

    def _remove_column_preview(self) -> None:
        if self._column_preview is not None:
            self._miller_box.remove(self._column_preview)
            self._column_preview = None

    def _append_column(self, path: str) -> MillerColumn:
        flat = self._is_flat_listing()
        col = MillerColumn(
            dir_path=path,
            col_index=len(self._miller_columns),
            on_select=self._on_column_selected,
            on_activate=self._on_item_activated,
            on_right_click=self._show_context_menu,
            on_drop_paths=self._handle_drop,
            get_dir=lambda: path if self._is_local_dir(path) else None,
            width=360 if flat else 235,
        )
        col.search_key = (self._search_query, self._search_scope, self._search_kind)
        col.set_loading()
        self._miller_columns.append(col)
        self._miller_box.append(col)
        return col

    def _fill_column(self, col: MillerColumn, highlight: Optional[str]) -> None:
        def done(items: list[FileItem], err: Optional[str]) -> None:
            col.set_entries(items, err, self._empty_text())
            col.set_grouped(self._settings["group_by"] != "none")
            if highlight is not None:
                col.select_paths_silently([highlight])
                return
            if self._miller_columns and col is self._miller_columns[-1]:
                self._set_count(len(items) if not err else 0)
                restored = col.select_paths_silently(self._pending_select[:1])
                self._pending_select = []
                self._selected_items = restored
                if restored:
                    self._active_column = col.col_index
                    self._mark_active_column()
                self._update_preview()
                self._focus_view_if_idle()

        self._fetch(col.dir_path, done)

    def _mark_active_column(self) -> None:
        for idx, col in enumerate(self._miller_columns):
            (col.add_css_class if idx == self._active_column else col.remove_css_class)("active-column")

    def _on_column_selected(self, index: int, item: Optional[FileItem]) -> None:
        if item is None:
            return
        self._active_column = index
        self._mark_active_column()
        self._selected_items = [item]
        self._truncate_columns(index + 1)
        col = self._miller_columns[index]
        if self._is_flat_listing():
            self._update_count()
        elif item.is_dir:
            self._set_location(normalize_location(item.path))
            self._pending_select = []
            new = self._append_column(self._current_dir)
            self._fill_new_column(new, item)
        elif col.dir_path != self._current_dir:
            self._set_location(col.dir_path)
            self._set_count(col.store.get_n_items())
        else:
            self._update_count()
        self._update_preview()
        self._sync_quicklook()
        self._scroll_columns()

    def _fill_new_column(self, col: MillerColumn, parent_item: FileItem) -> None:
        """Remplit la colonne ouverte par un clic : la sélection reste sur le dossier parent."""
        def done(items: list[FileItem], err: Optional[str]) -> None:
            col.set_entries(items, err, self._empty_text())
            col.set_grouped(self._settings["group_by"] != "none")
            if self._miller_columns and col is self._miller_columns[-1]:
                self._set_count(len(items) if not err else 0)

        self._fetch(col.dir_path, done)

    def _enter_next_column(self) -> None:
        index = self._active_column + 1
        if index < len(self._miller_columns):
            self._miller_columns[index].move_selection(0)
        elif self._selected_items and self._selected_items[0].is_dir:
            # Dossier sélectionné mais pas encore ouvert (retour au parent, par exemple)
            self._on_column_selected(self._active_column, self._selected_items[0])

    def _leave_column(self) -> None:
        """Flèche gauche : la sélection revient au dossier parent."""
        index = self._active_column - 1
        if index < 0:
            return
        items = self._miller_columns[index].get_selected_items()
        if not items:
            return
        self._truncate_columns(index + 1)
        self._on_column_selected(index, items[0])
        self._miller_columns[index].move_selection(0)

    def _scroll_columns(self) -> None:
        def scroll() -> bool:
            adj = self._miller_scroll.get_hadjustment()
            adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
            return False

        GLib.timeout_add(60, scroll)

    # -- Aperçu, compte et messages ----------------------------------------

    def _update_preview(self) -> None:
        self._remove_column_preview()
        child = self._preview_slot.get_first_child()
        if child is not None:
            self._preview_slot.remove(child)
        item = self._selected_items[0] if len(self._selected_items) == 1 else None
        if item is None:
            return
        in_columns = self._view_mode == "columns" and not item.is_dir
        if not in_columns and not self._settings["show_preview"]:
            return
        panel = MetadataPreviewPanel(item, self._open_quicklook, self._show_info_of)
        if in_columns:
            panel.set_hexpand(True)
            self._column_preview = panel
            self._miller_box.append(panel)
        else:
            self._preview_slot.append(panel)

    def _set_count(self, count: int) -> None:
        self._total = count
        self._update_count()

    def _update_count(self) -> None:
        total = getattr(self, "_total", 0)
        plural = "s" if total > 1 else ""
        selected = len(self._selected_items)
        if selected and self._view_mode != "columns":
            text = f"{selected} sur {total} sélectionné{'s' if selected > 1 else ''}"
        else:
            text = f"{total} élément{plural}"
        if self._search_query and total >= SEARCH_LIMIT:
            text += " (premiers résultats)"
        self._count_text = f"{text}, {self._free_text}" if self._free_text else text
        if not self._status_timer:
            self._status_label.set_text(self._count_text)

    def _set_status(self, text: str) -> None:
        """Message temporaire dans la barre d'état, qui réaffiche ensuite le compte."""
        self._status_label.set_text(text)
        self._status_bar.set_visible(True)
        if self._status_timer:
            GLib.source_remove(self._status_timer)

        def restore() -> bool:
            self._status_timer = 0
            self._status_label.set_text(self._count_text)
            self._status_bar.set_visible(self._settings["show_status_bar"])
            return False

        self._status_timer = GLib.timeout_add(STATUS_MESSAGE_MS, restore)

    # ------------------------------------------------------------------
    # Recherche & tri
    # ------------------------------------------------------------------

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        if query != self._search_query:
            self._set_search(query=query)

    def _set_search(self, query: Optional[str] = None, scope: Optional[str] = None, kind: Optional[str] = None) -> None:
        self._search_query = self._search_query if query is None else query
        self._search_scope = self._search_scope if scope is None else scope
        self._search_kind = self._search_kind if kind is None else kind
        self._scope_bar.set_visible(bool(self._search_query))
        if self._search_query or query is not None:
            self._refresh_current_view([])

    def _on_header_sort(self, key: str, descending: bool) -> bool:
        self._settings.set("sort_by", key)
        self._settings.set("sort_desc", descending)
        return False

    # ------------------------------------------------------------------
    # Clavier
    # ------------------------------------------------------------------

    def _on_key_pressed(self, _c: object, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)
        key = Gdk.keyval_name(Gdk.keyval_to_lower(keyval)) or ""
        focus = self.get_focus()
        typing = isinstance(focus, (Gtk.Editable, Gtk.TextView))

        if typing:
            if key == "Escape":
                if self._path_stack.get_visible_child_name() == "entry":
                    self._hide_path_entry()
                else:
                    self._search_entry.set_text("")
                    self._set_search(query="")
                    self._focus_view()
                return True
            if key in ("Down", "Return", "KP_Enter") and self._search_query:
                view = self._current_view()
                if view is not None:
                    view.move_selection(0)
                return True
            # Les raccourcis de fenêtre restent actifs ; ceux d'édition vont au champ
            if not (ctrl and key in ("space", "t", "w", "comma", "l")):
                return False

        name = self._shortcut(ctrl, shift, alt, key)
        if name is not None:
            action, _, target = name.partition("::")
            self.lookup_action(action).activate(GLib.Variant("s", target) if target else None)
            return True
        if ctrl and key in ("Tab", "ISO_Left_Tab"):
            self._select_tab((self._tab_index + (-1 if shift else 1)) % len(self._tabs))
            return True
        # Un bouton ayant le focus garde Entrée et Espace
        if isinstance(focus, Gtk.Button) or isinstance(focus, Gtk.ListBoxRow):
            return False
        if key in ("Return", "KP_Enter") and not (ctrl or alt) and self._selected_items:
            self._rename_selection() if self._settings["return_renames"] else self._open_selection()
            return True
        if key == "space" and not (ctrl or alt):
            self._toggle_quicklook()
            return True
        if self._view_mode == "columns" and not (ctrl or alt or shift):
            if key == "Right":
                self._enter_next_column()
                return True
            if key == "Left":
                self._leave_column()
                return True
        return False

    @staticmethod
    def _shortcut(ctrl: bool, shift: bool, alt: bool, key: str) -> Optional[str]:
        """Action associée à une combinaison de touches."""
        combo = ("C" if ctrl else "") + ("S" if shift else "") + ("A" if alt else "")
        table = {
            ("C", "t"): "new-tab", ("C", "w"): "close-tab", ("CS", "n"): "new-folder", ("CA", "n"): "folder-from-selection",
            ("C", "Down"): "open", ("C", "o"): "open", ("C", "i"): "info", ("", "F2"): "rename", ("C", "d"): "duplicate",
            ("CA", "a"): "make-alias", ("C", "BackSpace"): "trash", ("", "Delete"): "trash", ("CS", "BackSpace"): "empty-trash",
            ("C", "z"): "undo", ("C", "x"): "cut", ("C", "c"): "copy", ("C", "v"): "paste", ("CA", "c"): "copy-path",
            ("C", "a"): "select-all", ("C", "f"): "focus-search", ("", "F5"): "refresh", ("C", "r"): "refresh",
            ("A", "Left"): "back", ("A", "Right"): "forward", ("C", "bracketleft"): "back", ("C", "bracketright"): "forward",
            ("C", "Up"): "parent", ("A", "Up"): "parent", ("", "BackSpace"): "parent",
            ("CS", "f"): "go-recents", ("CS", "o"): "go-documents", ("CS", "d"): "go-desktop", ("CA", "l"): "go-downloads", ("CS", "h"): "go-home",
            ("C", "l"): "edit-path", ("CS", "g"): "edit-path", ("C", "k"): "connect-server",
            ("CA", "s"): "show-sidebar", ("CS", "p"): "show-preview", ("C", "h"): "show-hidden",
            ("CS", "period"): "show-hidden", ("CS", "greater"): "show-hidden", ("CS", "semicolon"): "show-hidden",
            ("C", "space"): "spotlight", ("C", "comma"): "settings",
            ("C", "1"): "view-mode::icons", ("C", "2"): "view-mode::list", ("C", "3"): "view-mode::columns", ("C", "4"): "view-mode::gallery",
            # Rangée des chiffres d'un clavier AZERTY
            ("C", "ampersand"): "view-mode::icons", ("C", "eacute"): "view-mode::list",
            ("C", "quotedbl"): "view-mode::columns", ("C", "apostrophe"): "view-mode::gallery",
        }
        return table.get((combo, key))

    # ------------------------------------------------------------------
    # Sélection, ouverture et coup d'œil
    # ------------------------------------------------------------------

    def _on_selection_changed(self, items: list[FileItem]) -> None:
        self._selected_items = items
        self._update_count()
        self._update_preview()
        self._sync_quicklook()

    def _select_all(self) -> None:
        if self._view_mode in ("icons", "list"):
            self._views[self._view_mode].selection.select_all()

    def _local_selection(self, quiet: bool = False, allow_trash: bool = False) -> list[FileItem]:
        """Éléments sélectionnés modifiables ; explique pourquoi s'il n'y en a pas."""
        items = self._selected_items
        reason = ""
        if not items:
            reason = "Aucun élément sélectionné."
        elif any(is_remote_location(it.path) for it in items):
            reason = "Cette action n'est pas disponible sur un serveur."
        elif not allow_trash and any(trash_store.is_in_trash(it.path) for it in items):
            reason = "Remettez d'abord l'élément à sa place."
        if reason:
            if not quiet:
                self._set_status(reason)
            return []
        return list(items)

    def _on_item_activated(self, item: FileItem) -> None:
        if self._activating:  # évite deux ouvertures sur Entrée + double-clic
            return
        self._activating = True

        def rearm() -> bool:
            self._activating = False
            return False

        GLib.timeout_add(300, rearm)
        self._open_item(item)

    def _open_item(self, item: FileItem) -> None:
        if item.is_dir:
            self._navigate_to(item.path)
            return
        ok, err = open_with_default_app(item.path)
        if ok:
            Gtk.RecentManager.get_default().add_item(item.uri)
        else:
            self._set_status(err)

    def _open_selection(self) -> None:
        items = list(self._selected_items)
        if len(items) == 1:
            self._open_item(items[0])
            return
        for item in items:
            if item.is_dir:
                self._new_tab(item.path)
            else:
                self._open_item(item)

    def _sync_quicklook(self) -> None:
        if self._quicklook is not None and self._quicklook.get_visible() and self._selected_items:
            path = self._selected_items[0].path
            if self._quicklook.current_path != path:
                self._quicklook.preview_path(path, present=False)

    def _toggle_quicklook(self) -> None:
        if self._quicklook is not None and self._quicklook.get_visible():
            self._quicklook.close()
        elif self._selected_items:
            self._open_quicklook(self._selected_items[0].path)

    def _open_quicklook(self, path: str) -> None:
        if is_remote_location(path):
            self._set_status("Coup d'œil n'est pas disponible sur un serveur.")
            return
        if self._quicklook is None:
            self._quicklook = QuickLookWindow(parent=self, on_navigate=self._quicklook_navigate)
        self._quicklook.preview_path(path)

    def _quicklook_navigate(self, delta: int) -> None:
        view = self._current_view()
        if view is not None:
            view.move_selection(delta)

    def _show_info(self) -> None:
        for item in self._local_selection(allow_trash=True)[:8]:
            self._show_info_of(item)

    def _show_info_of(self, item: FileItem) -> None:
        InfoWindow(self, item, self._toggle_tag, self._set_status).present()

    def _show_info_for(self, path: str) -> None:
        run_async(lambda: items_from_paths_sync([path]), lambda items: self._show_info_of(items[0]) if items else None)

    # ------------------------------------------------------------------
    # Opérations sur les fichiers
    # ------------------------------------------------------------------

    def _fail(self, err: str) -> None:
        self._set_status(f"Erreur : {err}")
        self._queue_refresh()

    def _run_op(self, busy: str, fn: Callable[[], Any], on_success: Callable[[Any], None]) -> None:
        """Opération en arrière-plan, puis `on_success` dans le thread GTK."""
        if busy:
            self._set_status(busy)
        self._running_ops += 1

        def finish(callback: Callable[[Any], None], value: Any) -> None:
            self._running_ops -= 1
            callback(value)

        run_async(fn, lambda result: finish(on_success, result), lambda err: finish(self._fail, err))

    def _toggle_tag(self, paths: list[str], tag: str) -> None:
        def done(_added: bool) -> None:
            self._tag_index.add([p for p in paths if get_tags(p)])
            self._refresh_current_view()

        self._run_op("", lambda: toggle_tag_on_paths(paths, tag), done)

    def _created(self, paths: list[str], label: str) -> None:
        """Après création : annulation possible, message et sélection des nouveaux éléments."""
        self._undo.push(UndoEntry(kind="create", src="", dst="", label=label, pairs=[("", p) for p in paths]))
        self._set_status(label[0].upper() + label[1:])
        here = [p for p in paths if normalize_location(os.path.dirname(p)) == self._current_dir]
        self._refresh_current_view(here or None)

    def _duplicate_selection(self) -> None:
        paths = [it.path for it in self._local_selection()]
        if paths:
            self._run_op("Duplication…", lambda: [copy_item_sync(p, os.path.dirname(p)) for p in paths],
                         lambda new: self._created(new, f"duplication de {len(new)} élément(s)"))

    def _alias_selection(self) -> None:
        paths = [it.path for it in self._local_selection()]
        if paths:
            self._run_op("", lambda: [file_extras.make_alias_sync(p) for p in paths],
                         lambda new: self._created(new, f"création de {len(new)} alias"))

    def _compress_selection(self) -> None:
        paths = [it.path for it in self._local_selection()]
        if paths:
            self._run_op("Compression…", lambda: [file_extras.compress_sync(paths, os.path.dirname(paths[0]))],
                         lambda new: self._created(new, f"création de « {Path(new[0]).name} »"))

    def _extract(self, path: str) -> None:
        self._run_op("Extraction…", lambda: [file_extras.extract_sync(path, os.path.dirname(path))],
                     lambda new: self._created(new, f"extraction de « {Path(path).name} »"))

    def _copy_selection(self) -> None:
        self._fill_clipboard(clipboard.set_copy, "copié")

    def _cut_selection(self) -> None:
        self._fill_clipboard(clipboard.set_cut, "coupé")
        for view in self._visible_views():
            view.refresh_cells()

    def _fill_clipboard(self, setter: Callable[[list[str]], None], verb: str) -> None:
        paths = [it.path for it in self._local_selection()]
        if not paths:
            return
        setter(paths)
        # Presse-papiers du bureau, pour coller dans une autre application
        files = Gdk.FileList.new_from_list([Gio.File.new_for_path(p) for p in paths])
        self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(files))
        plural = "s" if len(paths) > 1 else ""
        self._set_status(f"{len(paths)} élément{plural} {verb}{plural}")

    def _copy_path(self) -> None:
        paths = [it.path for it in self._selected_items] or [self._current_dir]
        self.get_clipboard().set("\n".join(paths))
        self._set_status("Chemin copié")

    def _trash_selection(self) -> None:
        items = self._local_selection(allow_trash=True)
        if any(trash_store.is_in_trash(it.path) for it in items):
            self._delete_selection_forever()
        elif items:
            self._trash_paths([it.path for it in items])

    def _trash_paths(self, paths: list[str], on_done: Optional[Callable[[], None]] = None) -> None:
        def done(result: tuple[list[str], str]) -> None:
            trashed, err = result
            if trashed:
                self._undo.push(UndoEntry(kind="trash", src="", dst="", label="mise à la corbeille", pairs=[(p, "") for p in trashed]))
            name = f"« {Path(trashed[0]).name} »" if len(trashed) == 1 else f"{len(trashed)} éléments"
            self._set_status(f"Erreur : {err}" if err else f"{name} dans la corbeille")
            self._refresh_current_view([])
            if on_done is not None:
                on_done()

        def work() -> tuple[list[str], str]:
            trashed: list[str] = []
            for path in paths:
                try:
                    trashed.append(trash_item_sync(path))
                except Exception as exc:  # garder la trace de ce qui a déjà été déplacé
                    return trashed, str(exc)
            return trashed, ""

        self._run_op("", work, done)

    def _restore_selection(self) -> None:
        root = trash_store.files_dir()
        paths = [it.path for it in self._selected_items if os.path.dirname(it.path) == root]
        if not paths:
            self._set_status("Sélectionnez un élément de la corbeille.")
            return
        self._run_op("", lambda: [trash_store.restore_sync(p) for p in paths], lambda done: (
            self._set_status(f"{len(done)} élément(s) remis à leur place"),
            self._refresh_current_view([]),
        ))

    def _delete_selection_forever(self) -> None:
        root = trash_store.files_dir()
        paths = [it.path for it in self._selected_items if os.path.dirname(it.path) == root]
        if not paths:
            self._set_status("Seuls les éléments à la racine de la corbeille peuvent être supprimés.")
            return
        what = f"« {Path(paths[0]).name} »" if len(paths) == 1 else f"{len(paths)} éléments"
        confirm(self, "Supprimer immédiatement", f"Supprimer définitivement {what} ? Cette action est irréversible.", "Supprimer",
                lambda: self._run_op("Suppression…", lambda: [trash_store.delete_sync(p) for p in paths], lambda _r: self._refresh_current_view([])),
                destructive=True)

    def _confirm_empty_trash(self) -> None:
        total = trash_store.count()
        if not total:
            self._set_status("La corbeille est déjà vide.")
            return

        def done(result: tuple[int, list[str]]) -> None:
            deleted, errors = result
            self._set_status(f"Erreur : {errors[0]}" if errors else f"Corbeille vidée ({deleted} élément(s))")
            self._refresh_current_view([])

        confirm(self, "Vider la corbeille", f"Supprimer définitivement les {total} élément(s) de la corbeille ? Cette action est irréversible.",
                "Vider la corbeille", lambda: self._run_op("Suppression…", trash_store.empty_sync, done), destructive=True)

    def _perform_undo(self) -> None:
        entry = self._undo.pop()
        if entry is None:
            self._set_status("Rien à annuler.")
            return

        def undone(select: Optional[list[str]] = None) -> None:
            self._set_status(f"Annulé : {entry.label}")
            self._refresh_current_view(select)

        def restore_all() -> list[str]:
            restored = []
            for original, _ in entry.pairs:
                trashed = trash_store.find_by_original(original)
                if trashed is None:
                    raise ValueError(f"« {Path(original).name} » n'est plus dans la corbeille.")
                restored.append(trash_store.restore_sync(trashed))
            return restored

        if entry.kind == "rename":
            self._run_op("", lambda: file_extras.batch_rename_sync([(entry.dst, entry.src)]), lambda _r: undone([entry.src]))
        elif entry.kind == "batch-rename":
            self._run_op("", lambda: file_extras.batch_rename_sync([(new, old) for old, new in entry.pairs]),
                         lambda pairs: undone([new for _old, new in pairs]))
        elif entry.kind == "create":
            self._run_op("", lambda: [trash_item_sync(p) for _, p in entry.pairs if path_lexists(p)], lambda _r: undone([]))
        elif entry.kind == "trash":
            self._run_op("", restore_all, undone)
        elif entry.kind == "move":
            self._run_batch("cut", [entry.dst], str(Path(entry.src).parent), record_undo=False)

    # -- Lots de copies et déplacements ------------------------------------

    def _handle_drop(self, paths: list[str], dest_dir: str, is_move: bool) -> None:
        if all(os.path.dirname(p) == dest_dir for p in paths) or dest_dir in paths:
            return  # déposé là où il se trouve déjà
        self._run_batch("cut" if is_move else "copy", paths, dest_dir)

    def _run_batch(self, mode: str, sources: list[str], dest_dir: str, record_undo: bool = True) -> None:
        if not sources:
            return
        if self._batch_cancel is not None:
            self._set_status("Une copie est déjà en cours.")
            return
        cancel = self._batch_cancel = threading.Event()
        verb = "Déplacement" if mode == "cut" else "Copie"
        self._progress_label.set_text(f"{verb} de {len(sources)} élément(s)…")
        self._progress_bar.set_fraction(0.0)
        self._progress_box.set_visible(True)

        def worker() -> None:
            done: list[tuple[str, str]] = []
            failed: list[str] = []
            for idx, src in enumerate(sources):
                if cancel.is_set():
                    failed.append("Annulé par l'utilisateur")
                    break
                batch = paste_batch_sync(mode, [src], dest_dir)
                done.extend((src, dst) for dst in batch.succeeded)
                failed.extend(msg for _src, msg in batch.failed)
                GLib.idle_add(self._progress_bar.set_fraction, (idx + 1) / len(sources))
            GLib.idle_add(self._on_batch_finished, mode, done, failed, dest_dir, record_undo)

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_batch(self) -> None:
        if self._batch_cancel is not None:
            self._batch_cancel.set()
            self._progress_label.set_text("Annulation après l'élément en cours…")

    def _on_batch_finished(self, mode: str, done: list[tuple[str, str]], failed: list[str], dest_dir: str, record_undo: bool) -> bool:
        self._progress_box.set_visible(False)
        self._batch_cancel = None
        if mode == "cut":
            clipboard.remove_paths([src for src, _dst in done])
        if record_undo and mode == "cut":
            for src, dst in done:
                self._undo.push(UndoEntry(kind="move", src=src, dst=dst, label=f"déplacement de {Path(src).name}"))
        elif record_undo and done:
            self._undo.push(UndoEntry(kind="create", src="", dst="", label=f"copie de {len(done)} élément(s)", pairs=[("", d) for _s, d in done]))
        if failed:
            self._set_status(f"Erreur : {failed[0]}" if len(failed) == 1 else f"{len(done)} réussi(s), {len(failed)} échec(s) — {failed[0]}")
        else:
            self._set_status(f"{len(done)} élément(s) {'déplacé(s)' if mode == 'cut' else 'copié(s)'} dans « {self._title_of(dest_dir)} »")
        here = [dst for _src, dst in done] if normalize_location(dest_dir) == self._current_dir else None
        self._refresh_current_view(here)
        return False

    def _paste_into(self, dest_dir: str) -> None:
        if not self._is_local_dir(dest_dir):
            self._set_status("Impossible de coller à cet emplacement.")
            return
        if not clipboard.has_items():
            self._set_status("Le presse-papiers est vide.")
            return
        mode, sources = clipboard.mode or "copy", list(clipboard.paths)
        conflicts = [
            s for s in sources
            if mode == "cut" and os.path.dirname(s) != dest_dir and path_lexists(os.path.join(dest_dir, os.path.basename(s)))
        ]
        if not conflicts:
            self._run_batch(mode, sources, dest_dir)
            return
        names = ", ".join(os.path.basename(p) for p in conflicts[:3]) + (f" (+{len(conflicts) - 3})" if len(conflicts) > 3 else "")
        confirm(self, "Éléments déjà présents", f"Ces éléments existent déjà à destination : {names}.\nAucun fichier ne sera écrasé.",
                "Déplacer les autres", lambda: self._run_batch("cut", [s for s in sources if s not in conflicts], dest_dir))

    # -- Création et renommage ---------------------------------------------

    def _prompt_new_folder(self, parent_dir: str) -> None:
        if not self._is_local_dir(parent_dir):
            self._set_status("Impossible de créer un dossier à cet emplacement.")
            return
        ask_name(self, "Nouveau dossier", "Nom du nouveau dossier :", "Nouveau dossier", "Créer",
                 lambda name: create_folder_async(parent_dir, name, lambda res: self._created([res], f"création de « {name} »"), self._fail))

    def _folder_from_selection(self) -> None:
        paths = [it.path for it in self._local_selection()]
        if not paths:
            return
        parent = os.path.dirname(paths[0])
        ask_name(self, "Nouveau dossier avec la sélection", f"Dossier contenant les {len(paths)} élément(s) :", "Nouveau dossier", "Créer",
                 lambda name: self._run_op("", lambda: create_folder_sync(parent, name), lambda folder: (
                     self._undo.push(UndoEntry(kind="create", src="", dst="", label=f"création de « {name} »", pairs=[("", folder)])),
                     self._run_batch("cut", paths, folder),
                 )))

    def _rename_selection(self) -> None:
        paths = [it.path for it in self._local_selection()]
        if len(paths) > 1:
            BatchRenameDialog(self, paths, self._batch_rename).present()
        elif paths:
            src = paths[0]
            ask_name(self, "Renommer", f"Nouveau nom pour « {Path(src).name} » :", Path(src).name, "Renommer",
                     lambda name: rename_item_async(src, name, lambda res: self._renamed(src, res), self._fail))

    def _renamed(self, src: str, dst: str) -> None:
        if src != dst:
            self._undo.push(UndoEntry(kind="rename", src=src, dst=dst, label=f"renommage en « {Path(dst).name} »"))
        self._refresh_current_view([dst])

    def _batch_rename(self, pairs: list[tuple[str, str]]) -> None:
        def done(renamed: list[tuple[str, str]]) -> None:
            self._undo.push(UndoEntry(kind="batch-rename", src="", dst="", label=f"renommage de {len(renamed)} éléments", pairs=renamed))
            self._set_status(f"{len(renamed)} éléments renommés")
            self._refresh_current_view([new for _old, new in renamed])

        self._run_op("", lambda: file_extras.batch_rename_sync(pairs), done)

    # -- Espace disque -----------------------------------------------------

    def _show_disk_usage(self) -> None:
        folder = self._current_dir if self._is_local_dir(self._current_dir) else str(Path.home())
        DiskUsageWindow(self, folder, lambda path: self.open_location(os.path.dirname(path), [path]), self._trash_paths).present()

    # -- Ouvrir avec, terminal ---------------------------------------------

    def _open_with_dialog(self, item: FileItem) -> None:
        apps = Gio.AppInfo.get_all_for_type(item.mime_type)
        if not apps:
            self._set_status(f"Aucune application trouvée pour {item.mime_type}")
            return
        dialog = MacDialog(self, "Ouvrir avec", 360)
        dialog.body.append(Gtk.Label(label=f"Application pour ouvrir « {item.name} » :", xalign=0, wrap=True))
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        listbox.add_css_class("sidebar-list")
        for app in apps:
            box = Gtk.Box(spacing=8, margin_top=3, margin_bottom=3)
            box.append(app_icon_image(app.get_icon(), 24))
            box.append(Gtk.Label(label=app.get_display_name(), xalign=0))
            row = Gtk.ListBoxRow(child=box)
            row.app = app
            listbox.append(row)
        listbox.select_row(listbox.get_row_at_index(0))
        scroll = Gtk.ScrolledWindow(child=listbox, propagate_natural_height=True, max_content_height=300)
        dialog.body.append(scroll)

        def launch(*_a: object) -> None:
            row = listbox.get_selected_row()
            dialog.close()
            try:
                row.app.launch([Gio.File.new_for_path(item.path)], None)
            except GLib.Error as exc:
                self._set_status(f"Échec d'ouverture : {exc.message}")

        listbox.connect("row-activated", launch)
        dialog.add_buttons(push_button("Annuler", dialog.close), push_button("Ouvrir", launch, "suggested-action"))
        dialog.present()

    def _open_terminal(self, directory: str) -> None:
        if not self._is_local_dir(directory):
            self._set_status("Aucun dossier local à ouvrir dans un terminal.")
            return
        ok, err = open_terminal_in(directory)
        if not ok:
            self._set_status(err)
