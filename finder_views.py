"""
finder_views.py — Vues GTK4 modernes (Gtk.ListView / Gtk.ColumnView) pour le Finder.

Remplace Gtk.ListBox par des vues virtualisées adossées à Gio.ListStore :
- MillerColumn : colonne unique virtualisée (Gtk.ListView + Gtk.SingleSelection)
- FileListView : vue liste triable par colonne (Gtk.ColumnView + Gtk.MultiSelection)
- MetadataPreviewPanel : panneau de métadonnées fichier dans la vue colonnes
"""

from __future__ import annotations

import os
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from file_model import FileItem
from file_ops import (
    format_mtime,
    format_permissions,
    format_size,
)
from gio_location import normalize_location


def _attach_row_gestures(
    widget: Gtk.Widget,
    get_item: Callable[[], Optional[FileItem]],
    on_right_click: Callable[[Gtk.GestureClick, Gtk.Widget, float, float, Optional[FileItem]], None],
) -> None:
    """Attache un clic droit qui réclame l'événement pour éviter le menu du fond."""
    rclick = Gtk.GestureClick(button=3)
    rclick.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    def _on_pressed(gesture: Gtk.GestureClick, _n_press: int, x: float, y: float) -> None:
        item = get_item()
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        on_right_click(gesture, widget, x, y, item)

    rclick.connect("pressed", _on_pressed)
    widget.add_controller(rclick)


def _attach_drag_source(
    widget: Gtk.Widget,
    get_paths: Callable[[], list[str]],
) -> None:
    """Configure le glisser-déposer sortant (text/uri-list) sur un élément."""
    source = Gtk.DragSource()
    source.set_actions(Gdk.DragAction.COPY | Gdk.DragAction.MOVE)

    def _on_prepare(_src: Gtk.DragSource, _x: float, _y: float) -> Optional[Gdk.ContentProvider]:
        paths = get_paths()
        if not paths:
            return None
        uris = "\r\n".join(Gio.File.new_for_path(p).get_uri() for p in paths) + "\r\n"
        bytes_val = GLib.Bytes.new(uris.encode("utf-8"))
        return Gdk.ContentProvider.new_for_bytes("text/uri-list", bytes_val)

    source.connect("prepare", _on_prepare)
    widget.add_controller(source)


def attach_drop_target(
    widget: Gtk.Widget,
    on_drop_paths: Callable[[list[str], bool], None],
) -> None:
    """Configure le glisser-déposer entrant (text/uri-list) sur un dossier/vue."""
    target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
    target.set_gtypes([Gdk.FileList])

    def _on_drop(dt: Gtk.DropTarget, value: object, _x: float, _y: float) -> bool:
        paths: list[str] = []
        if isinstance(value, Gdk.FileList):
            for gfile in value.get_files():
                p = gfile.get_path()
                if p:
                    paths.append(p)
        if not paths:
            return False
        drop = dt.get_current_drop()
        actions = drop.get_actions() if drop is not None else Gdk.DragAction.COPY
        is_move = bool(actions & Gdk.DragAction.MOVE) and not bool(actions & Gdk.DragAction.COPY)
        on_drop_paths(paths, is_move)
        return True

    target.connect("drop", _on_drop)
    widget.add_controller(target)


class MillerColumn(Gtk.ScrolledWindow):
    """Colonne unique virtualisée (Gtk.ListView + Gio.ListStore)."""

    def __init__(
        self,
        dir_path: str,
        col_index: int,
        on_select: Callable[[int, Optional[FileItem]], None],
        on_activate: Callable[[FileItem], None],
        on_right_click: Callable[[Gtk.Widget, float, float, Optional[FileItem], str], None],
        on_drop_paths: Callable[[list[str], str, bool], None],
    ) -> None:
        super().__init__(vexpand=True)
        self.add_css_class("miller-column")
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_min_content_width(235)
        self.set_size_request(235, -1)

        self.dir_path = dir_path
        self.col_index = col_index
        self._suppress_select = False
        self._on_select = on_select
        self._on_activate = on_activate
        self._on_right_click = on_right_click
        self._on_drop_paths = on_drop_paths

        self.store = Gio.ListStore.new(FileItem)
        self.selection = Gtk.SingleSelection.new(self.store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.selection.connect("selection-changed", self._handle_selection_changed)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_setup_row)
        factory.connect("bind", self._on_bind_row)

        self.list_view = Gtk.ListView.new(self.selection, factory)
        self.list_view.add_css_class("miller-list-view")
        self.list_view.set_single_click_activate(False)
        self.list_view.connect("activate", self._handle_activate)

        # Stack interne : chargement / liste / vide / erreur
        self._stack = Gtk.Stack(vexpand=True, hexpand=True)

        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.start()
        loading_lbl = Gtk.Label(label="Chargement…")
        loading_lbl.add_css_class("empty-state-label")
        loading_box.append(spinner)
        loading_box.append(loading_lbl)
        self._stack.add_named(loading_box, "loading")

        self._stack.add_named(self.list_view, "list")

        self._empty_label = Gtk.Label(label="Dossier vide", wrap=True)
        self._empty_label.add_css_class("empty-state-label")
        self._empty_label.set_valign(Gtk.Align.CENTER)
        self._stack.add_named(self._empty_label, "empty")

        self._error_label = Gtk.Label(label="", wrap=True)
        self._error_label.add_css_class("permission-error-label")
        self._error_label.set_valign(Gtk.Align.CENTER)
        self._error_label.set_margin_start(12)
        self._error_label.set_margin_end(12)
        self._stack.add_named(self._error_label, "error")

        self._stack.set_visible_child_name("loading")
        self.set_child(self._stack)

        # Clic droit sur le fond de la colonne
        bg_click = Gtk.GestureClick(button=3)
        bg_click.connect(
            "pressed",
            lambda g, _n, x, y: (
                g.set_state(Gtk.EventSequenceState.CLAIMED),
                self._on_right_click(self, x, y, None, self.dir_path),
            ),
        )
        self.add_controller(bg_click)

        # Dépôt glisser-déposer sur la colonne
        attach_drop_target(self, lambda paths, is_move: self._on_drop_paths(paths, self.dir_path, is_move))

    def _on_setup_row(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("miller-row-box")

        icon = Gtk.Image()
        icon.set_pixel_size(16)
        box.append(icon)

        name_lbl = Gtk.Label(xalign=0, hexpand=True)
        name_lbl.add_css_class("miller-row-name")
        name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(name_lbl)

        chev = Gtk.Image.new_from_icon_name("pan-end-symbolic")
        chev.add_css_class("miller-row-chevron")
        chev.set_pixel_size(14)
        box.append(chev)

        box._icon = icon  # type: ignore[attr-defined]
        box._name_lbl = name_lbl  # type: ignore[attr-defined]
        box._chev = chev  # type: ignore[attr-defined]
        box._list_item = list_item  # type: ignore[attr-defined]

        _attach_row_gestures(
            box,
            get_item=lambda li=list_item: li.get_item(),
            on_right_click=self._on_row_right_click,
        )
        _attach_drag_source(
            box,
            get_paths=lambda li=list_item: [li.get_item().path] if li.get_item() is not None else [],
        )
        list_item.set_child(box)

    def _on_bind_row(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        item: Optional[FileItem] = list_item.get_item()
        box = list_item.get_child()
        if item is None or box is None:
            return
        box._icon.set_from_gicon(item.icon)  # type: ignore[attr-defined]
        box._name_lbl.set_text(item.name)  # type: ignore[attr-defined]
        box._chev.set_visible(item.is_dir)  # type: ignore[attr-defined]
        if item.is_hidden:
            box.add_css_class("hidden-entry")
        else:
            box.remove_css_class("hidden-entry")

    def _on_row_right_click(
        self,
        _gesture: Gtk.GestureClick,
        widget: Gtk.Widget,
        x: float,
        y: float,
        item: Optional[FileItem],
    ) -> None:
        if item is not None:
            idx = self._find_index(item.path)
            if idx >= 0:
                self.select_index_silently(idx)
        self._on_right_click(widget, x, y, item, self.dir_path)

    def _handle_selection_changed(self, _sel: Gtk.SingleSelection, _pos: int, _n: int) -> None:
        if self._suppress_select:
            return
        item: Optional[FileItem] = self.selection.get_selected_item()
        self._on_select(self.col_index, item)

    def _handle_activate(self, _lv: Gtk.ListView, position: int) -> None:
        item: Optional[FileItem] = self.store.get_item(position)
        if item is not None:
            self._on_activate(item)

    def _find_index(self, path: str) -> int:
        target = normalize_location(path)
        for idx in range(self.store.get_n_items()):
            it: FileItem = self.store.get_item(idx)
            if normalize_location(it.path) == target:
                return idx
        return -1

    def select_index_silently(self, idx: int) -> None:
        self._suppress_select = True
        try:
            self.selection.set_selected(idx)
        finally:
            self._suppress_select = False

    def select_path_silently(self, path: str) -> Optional[FileItem]:
        idx = self._find_index(path)
        if idx >= 0:
            self.select_index_silently(idx)
            return self.store.get_item(idx)
        return None

    def set_entries(
        self,
        items: list[FileItem],
        error: Optional[str] = None,
        empty_text: str = "Dossier vide",
    ) -> None:
        self._suppress_select = True
        try:
            self.store.remove_all()
            if error:
                self._error_label.set_text(error)
                self._stack.set_visible_child_name("error")
                return
            if not items:
                self._empty_label.set_text(empty_text)
                self._stack.set_visible_child_name("empty")
                return
            self.store.splice(0, 0, items)
            self.selection.unselect_all()
            self._stack.set_visible_child_name("list")
        finally:
            self._suppress_select = False

    def get_selected_item(self) -> Optional[FileItem]:
        return self.selection.get_selected_item()

    def move_selection(self, delta: int) -> None:
        count = self.store.get_n_items()
        if count == 0:
            return
        cur = self.selection.get_selected()
        if cur == Gtk.INVALID_LIST_POSITION:
            nxt = 0 if delta > 0 else count - 1
        else:
            nxt = max(0, min(count - 1, cur + delta))
        self.selection.set_selected(nxt)
        self.list_view.scroll_to(nxt, Gtk.ListScrollFlags.FOCUS, None)


class FileListView(Gtk.Box):
    """Vue liste triable par colonne avec sélection multiple (Gtk.ColumnView)."""

    def __init__(
        self,
        on_selection_change: Callable[[list[FileItem]], None],
        on_activate: Callable[[FileItem], None],
        on_right_click: Callable[[Gtk.Widget, float, float, Optional[FileItem]], None],
        on_drop_paths: Callable[[list[str], bool], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        self._on_selection_change = on_selection_change
        self._on_activate = on_activate
        self._on_right_click = on_right_click
        self._on_drop_paths = on_drop_paths
        self._suppress_select = False

        self.store = Gio.ListStore.new(FileItem)
        self.sort_model = Gtk.SortListModel.new(self.store, None)
        self.selection = Gtk.MultiSelection.new(self.sort_model)
        self.selection.connect("selection-changed", self._handle_selection_changed)

        self.column_view = Gtk.ColumnView.new(self.selection)
        self.column_view.add_css_class("finder-column-view")
        self.column_view.set_single_click_activate(False)
        self.column_view.set_show_row_separators(False)
        self.column_view.set_show_column_separators(False)
        self.column_view.connect("activate", self._handle_activate)

        self._build_columns()
        self.sort_model.set_sorter(self.column_view.get_sorter())

        self._stack = Gtk.Stack(vexpand=True, hexpand=True)

        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        sp = Gtk.Spinner()
        sp.start()
        loading.append(sp)
        loading_lbl = Gtk.Label(label="Chargement…")
        loading_lbl.add_css_class("empty-state-label")
        loading.append(loading_lbl)
        self._stack.add_named(loading, "loading")

        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(self.column_view)
        self._stack.add_named(scroll, "list")

        self._empty_label = Gtk.Label(label="Dossier vide")
        self._empty_label.add_css_class("empty-state-label")
        self._empty_label.set_valign(Gtk.Align.CENTER)
        self._stack.add_named(self._empty_label, "empty")

        self._error_label = Gtk.Label(label="", wrap=True)
        self._error_label.add_css_class("permission-error-label")
        self._error_label.set_valign(Gtk.Align.CENTER)
        self._stack.add_named(self._error_label, "error")

        self._stack.set_visible_child_name("loading")
        self.append(self._stack)

        # Clic droit sur le fond
        bg_click = Gtk.GestureClick(button=3)
        bg_click.connect(
            "pressed",
            lambda g, _n, x, y: (
                g.set_state(Gtk.EventSequenceState.CLAIMED),
                self._on_right_click(scroll, x, y, None),
            ),
        )
        scroll.add_controller(bg_click)

        attach_drop_target(self, self._on_drop_paths)

    def _build_columns(self) -> None:
        # Colonne Nom
        name_factory = Gtk.SignalListItemFactory()
        name_factory.connect("setup", self._setup_name_cell)
        name_factory.connect("bind", self._bind_name_cell)
        name_col = Gtk.ColumnViewColumn.new("Nom", name_factory)
        name_col.set_expand(True)
        name_col.set_resizable(True)
        name_sorter = Gtk.CustomSorter.new(
            lambda a, b, _u: (
                (-1 if a.is_dir and not b.is_dir else (1 if b.is_dir and not a.is_dir else 0))
                or ((a.name.lower() > b.name.lower()) - (a.name.lower() < b.name.lower()))
            ),
            None,
        )
        name_col.set_sorter(name_sorter)
        self.column_view.append_column(name_col)

        # Colonne Modifié
        mod_factory = Gtk.SignalListItemFactory()
        mod_factory.connect("setup", self._setup_text_cell)
        mod_factory.connect("bind", lambda _f, li: self._bind_meta(li, format_mtime(li.get_item().mtime) if li.get_item() and li.get_item().mtime else "—"))
        mod_col = Gtk.ColumnViewColumn.new("Modifié", mod_factory)
        mod_col.set_fixed_width(155)
        mod_col.set_resizable(True)
        mod_col.set_sorter(
            Gtk.CustomSorter.new(
                lambda a, b, _u: (a.mtime > b.mtime) - (a.mtime < b.mtime),
                None,
            )
        )
        self.column_view.append_column(mod_col)

        # Colonne Taille
        size_factory = Gtk.SignalListItemFactory()
        size_factory.connect("setup", lambda _f, li: self._setup_text_cell(_f, li, xalign=1.0))
        size_factory.connect(
            "bind",
            lambda _f, li: self._bind_meta(
                li,
                "—" if (li.get_item() and li.get_item().is_dir) else (format_size(li.get_item().size) if li.get_item() else ""),
            ),
        )
        size_col = Gtk.ColumnViewColumn.new("Taille", size_factory)
        size_col.set_fixed_width(105)
        size_col.set_resizable(True)
        size_col.set_sorter(
            Gtk.CustomSorter.new(
                lambda a, b, _u: (a.size > b.size) - (a.size < b.size),
                None,
            )
        )
        self.column_view.append_column(size_col)

        # Colonne Type
        type_factory = Gtk.SignalListItemFactory()
        type_factory.connect("setup", self._setup_text_cell)
        type_factory.connect(
            "bind",
            lambda _f, li: self._bind_meta(
                li,
                "Dossier" if (li.get_item() and li.get_item().is_dir) else (li.get_item().mime_type.split("/")[-1] if li.get_item() else ""),
            ),
        )
        type_col = Gtk.ColumnViewColumn.new("Type", type_factory)
        type_col.set_fixed_width(140)
        type_col.set_resizable(True)
        type_col.set_sorter(
            Gtk.CustomSorter.new(
                lambda a, b, _u: (a.mime_type > b.mime_type) - (a.mime_type < b.mime_type),
                None,
            )
        )
        self.column_view.append_column(type_col)

    def _setup_name_cell(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        icon = Gtk.Image()
        icon.set_pixel_size(18)
        lbl = Gtk.Label(xalign=0, hexpand=True)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(icon)
        box.append(lbl)
        box._icon = icon  # type: ignore[attr-defined]
        box._lbl = lbl  # type: ignore[attr-defined]

        _attach_row_gestures(
            box,
            get_item=lambda li=list_item: li.get_item(),
            on_right_click=self._on_cell_right_click,
        )
        _attach_drag_source(
            box,
            get_paths=lambda li=list_item: self._drag_paths_for(li.get_item()),
        )
        list_item.set_child(box)

    def _bind_name_cell(self, _factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
        item: Optional[FileItem] = list_item.get_item()
        box = list_item.get_child()
        if item is None or box is None:
            return
        box._icon.set_from_gicon(item.icon)  # type: ignore[attr-defined]
        box._lbl.set_text(item.name)  # type: ignore[attr-defined]
        if item.is_hidden:
            box.add_css_class("hidden-entry")
        else:
            box.remove_css_class("hidden-entry")

    def _setup_text_cell(
        self,
        _factory: Gtk.SignalListItemFactory,
        list_item: Gtk.ListItem,
        xalign: float = 0.0,
    ) -> None:
        lbl = Gtk.Label(xalign=xalign)
        lbl.add_css_class("meta-dim")
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        _attach_row_gestures(
            lbl,
            get_item=lambda li=list_item: li.get_item(),
            on_right_click=self._on_cell_right_click,
        )
        list_item.set_child(lbl)

    def _bind_meta(self, list_item: Gtk.ListItem, text: str) -> None:
        lbl = list_item.get_child()
        if isinstance(lbl, Gtk.Label):
            lbl.set_text(text)

    def _drag_paths_for(self, item: Optional[FileItem]) -> list[str]:
        selected = self.get_selected_items()
        if item is not None and item not in selected:
            return [item.path]
        return [it.path for it in selected]

    def _on_cell_right_click(
        self,
        _gesture: Gtk.GestureClick,
        widget: Gtk.Widget,
        x: float,
        y: float,
        item: Optional[FileItem],
    ) -> None:
        if item is not None and item not in self.get_selected_items():
            pos = self._find_sorted_index(item.path)
            if pos >= 0:
                self.selection.select_item(pos, True)
        self._on_right_click(widget, x, y, item)

    def _find_sorted_index(self, path: str) -> int:
        target = normalize_location(path)
        for idx in range(self.sort_model.get_n_items()):
            it: FileItem = self.sort_model.get_item(idx)
            if normalize_location(it.path) == target:
                return idx
        return -1

    def _handle_selection_changed(self, _sel: Gtk.MultiSelection, _pos: int, _n: int) -> None:
        if self._suppress_select:
            return
        self._on_selection_change(self.get_selected_items())

    def _handle_activate(self, _cv: Gtk.ColumnView, position: int) -> None:
        item: Optional[FileItem] = self.sort_model.get_item(position)
        if item is not None:
            self._on_activate(item)

    def get_selected_items(self) -> list[FileItem]:
        bitset = self.selection.get_selection()
        items: list[FileItem] = []
        valid, iterator, pos = Gtk.BitsetIter.init_first(bitset)
        while valid:
            it = self.sort_model.get_item(pos)
            if it is not None:
                items.append(it)
            valid, pos = iterator.next()
        return items

    def select_path_silently(self, path: str) -> Optional[FileItem]:
        idx = self._find_sorted_index(path)
        if idx >= 0:
            self._suppress_select = True
            try:
                self.selection.select_item(idx, True)
            finally:
                self._suppress_select = False
            return self.sort_model.get_item(idx)
        return None

    def set_loading(self) -> None:
        self._stack.set_visible_child_name("loading")

    def set_entries(
        self,
        items: list[FileItem],
        error: Optional[str] = None,
        empty_text: str = "Dossier vide",
    ) -> None:
        self._suppress_select = True
        try:
            self.store.remove_all()
            if error:
                self._error_label.set_text(error)
                self._stack.set_visible_child_name("error")
                return
            if not items:
                self._empty_label.set_text(empty_text)
                self._stack.set_visible_child_name("empty")
                return
            self.store.splice(0, 0, items)
            self.selection.unselect_all()
            self._stack.set_visible_child_name("list")
        finally:
            self._suppress_select = False


class MetadataPreviewPanel(Gtk.Box):
    """Panneau de métadonnées affiché dans la dernière colonne en vue Miller."""

    def __init__(
        self,
        item: FileItem,
        on_quicklook: Callable[[str], None],
        on_open: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("preview-column")
        self.set_size_request(270, -1)

        icon = Gtk.Image.new_from_gicon(item.icon)
        icon.set_pixel_size(72)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_margin_top(12)
        self.append(icon)

        name_lbl = Gtk.Label(label=item.name, wrap=True, justify=Gtk.Justification.CENTER)
        name_lbl.add_css_class("preview-filename")
        self.append(name_lbl)

        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        grid = Gtk.Grid(column_spacing=12, row_spacing=7)
        rows = [
            ("Taille", format_size(item.size) if not item.error else item.error),
            ("Modifié", format_mtime(item.mtime) if item.mtime else "—"),
            ("Type MIME", item.mime_type),
            ("Permissions", format_permissions(item.mode) if item.mode else "—"),
        ]
        for idx, (k, v) in enumerate(rows):
            kl = Gtk.Label(label=k, xalign=1)
            kl.add_css_class("preview-key")
            vl = Gtk.Label(label=v, xalign=0, wrap=True)
            vl.add_css_class("preview-val")
            vl.set_selectable(True)
            grid.attach(kl, 0, idx, 1, 1)
            grid.attach(vl, 1, idx, 1, 1)
        self.append(grid)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        actions.set_margin_top(14)

        ql_btn = Gtk.Button(label="Aperçu")
        ql_btn.set_tooltip_text("Ouvrir Quick Look (Espace)")
        ql_btn.connect("clicked", lambda _b, p=item.path: on_quicklook(p))
        actions.append(ql_btn)

        open_btn = Gtk.Button(label="Ouvrir")
        open_btn.set_tooltip_text("Ouvrir avec l'application par défaut")
        open_btn.connect("clicked", lambda _b, p=item.path: on_open(p))
        actions.append(open_btn)
        self.append(actions)
