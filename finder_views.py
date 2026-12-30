"""
finder_views.py — Les quatre vues du Finder, toutes virtualisées.

- IconGridView : icônes avec vignettes (Gtk.GridView)
- FileListView : liste à colonnes triables, avec en-têtes de groupe (Gtk.ColumnView)
- MillerColumn : une colonne de la vue en colonnes (Gtk.ListView)
- GalleryView : grand aperçu et bande de vignettes (Gtk.ListView horizontale)
- MetadataPreviewPanel : panneau d'aperçu et de métadonnées

Les vues ne font que signaler les événements ; FinderWindow décide de la suite.
"""

from __future__ import annotations

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gtk, Pango

import thumbnails
from file_model import FileItem, kind_label
from file_ops import clipboard, format_mtime, format_permissions, format_size
from file_tags import TAG_CSS
from gio_location import normalize_location
from spotlight_index import display_text

DropCallback = Callable[[list[str], str, bool], None]  # (chemins, dossier cible, déplacer)

SHOW_EXTENSIONS = True  # synchronisé avec les réglages par FinderWindow


def display_name(item: FileItem) -> str:
    """Nom affiché, sans extension si l'utilisateur les masque."""
    name = display_text(item.name)
    if SHOW_EXTENSIONS or item.is_dir or name.startswith("."):
        return name
    stem, dot, _ext = name.rpartition(".")
    return stem if dot and stem else name


# ---------------------------------------------------------------------------
# Briques communes
# ---------------------------------------------------------------------------

def tag_dots(tags: list[str], outlined: bool = False) -> Gtk.Box:
    box = Gtk.Box(spacing=2, valign=Gtk.Align.CENTER)
    fill_tag_dots(box, tags, outlined)
    return box


def fill_tag_dots(box: Gtk.Box, tags: list[str], outlined: bool = False) -> None:
    child = box.get_first_child()
    while child is not None:
        box.remove(child)
        child = box.get_first_child()
    for tag in tags[:3]:
        dot = Gtk.Box(valign=Gtk.Align.CENTER, tooltip_text=tag)
        dot.add_css_class("tag-dot")
        dot.add_css_class(TAG_CSS.get(tag, "tag-custom"))
        if outlined:
            dot.add_css_class("outlined")
        box.append(dot)
    box.set_visible(bool(tags))


def _toggle_class(widget: Gtk.Widget, name: str, on: bool) -> None:
    (widget.add_css_class if on else widget.remove_css_class)(name)


def _style_entry(widget: Gtk.Widget, item: FileItem) -> None:
    _toggle_class(widget, "hidden-entry", item.is_hidden)
    _toggle_class(widget, "cut-entry", clipboard.mode == "cut" and item.path in clipboard.paths)


class ThumbImage(Gtk.Stack):
    """Icône du fichier, remplacée par sa vignette dès qu'elle est prête."""

    def __init__(self, size: int, framed: bool = True) -> None:
        super().__init__(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self._size = size
        self._framed = framed
        self._wanted: Optional[str] = None
        self._icon = Gtk.Image(pixel_size=size)
        self._picture = Gtk.Picture(can_shrink=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        if framed:
            self._picture.add_css_class("thumb")
        self.add_child(self._icon)
        self.add_child(self._picture)
        self.set_size_request(size, size)

    def show_item(self, item: FileItem) -> None:
        self._wanted = item.path
        self._icon.set_from_gicon(item.icon)
        self.set_visible_child(self._icon)
        # Résolution doublée, bornée : net sur écran dense sans gonfler le cache
        thumbnails.request(item, min(1600, self._size * 2), lambda tex, p=item.path: self._on_ready(p, tex))

    def _on_ready(self, path: str, texture: Optional[Gdk.Texture]) -> None:
        if texture is None or path != self._wanted:
            return
        scale = min(self._size / texture.get_width(), self._size / texture.get_height(), 1.0)
        width, height = max(1.0, texture.get_width() * scale), max(1.0, texture.get_height() * scale)
        # Redessinée à la taille voulue : Gtk.Picture prend sinon celle de la texture
        snapshot = Gtk.Snapshot()
        snapshot.append_texture(texture, Graphene.Rect().init(0, 0, width, height))
        paintable = snapshot.to_paintable(Graphene.Size().init(width, height))
        if not self._framed:  # lignes : Gtk.Image garde un carré fixe, les noms restent alignés
            self._icon.set_from_paintable(paintable)
            return
        self._picture.set_paintable(paintable)
        self.set_visible_child(self._picture)

    def clear(self) -> None:
        self._wanted = None
        self._picture.set_paintable(None)


def _attach_right_click(widget: Gtk.Widget, handler: Callable[[float, float], None]) -> None:
    click = Gtk.GestureClick(button=3)

    def on_pressed(gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        handler(x, y)

    click.connect("pressed", on_pressed)
    widget.add_controller(click)


def _attach_drag_source(widget: Gtk.Widget, get_items: Callable[[], list[FileItem]]) -> None:
    """Glisser-déposer sortant (text/uri-list)."""
    source = Gtk.DragSource(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)

    def on_prepare(src: Gtk.DragSource, _x: float, _y: float) -> Optional[Gdk.ContentProvider]:
        items = get_items()
        if not items:
            return None
        theme = Gtk.IconTheme.get_for_display(widget.get_display())
        src.set_icon(theme.lookup_by_gicon(items[0].icon, 48, 1, Gtk.TextDirection.NONE, 0), 24, 24)
        uris = "".join(f"{it.uri}\r\n" for it in items)
        return Gdk.ContentProvider.new_for_bytes("text/uri-list", GLib.Bytes.new(uris.encode("utf-8")))

    source.connect("prepare", on_prepare)
    widget.add_controller(source)


def attach_drop_target(
    widget: Gtk.Widget,
    on_drop_paths: DropCallback,
    get_dir: Callable[[], Optional[str]],
) -> None:
    """Glisser-déposer entrant. `get_dir` retourne le dossier cible, ou None pour refuser."""
    target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
    target.connect("accept", lambda _t, _d: get_dir() is not None)

    def on_enter(_t: Gtk.DropTarget, _x: float, _y: float) -> Gdk.DragAction:
        widget.add_css_class("drop-hover")
        return Gdk.DragAction.COPY

    def on_drop(dt: Gtk.DropTarget, value: object, _x: float, _y: float) -> bool:
        widget.remove_css_class("drop-hover")
        dest = get_dir()
        paths = [f.get_path() for f in value.get_files() if f.get_path()] if isinstance(value, Gdk.FileList) else []
        if dest is None or not paths:
            return False
        drop = dt.get_current_drop()
        actions = drop.get_actions() if drop is not None else Gdk.DragAction.COPY
        is_move = bool(actions & Gdk.DragAction.MOVE) and not bool(actions & Gdk.DragAction.COPY)
        on_drop_paths(paths, dest, is_move)
        return True

    target.connect("enter", on_enter)
    target.connect("leave", lambda _t: widget.remove_css_class("drop-hover"))
    target.connect("drop", on_drop)
    widget.add_controller(target)


def _group_sorter() -> Gtk.CustomSorter:
    # Les éléments arrivent déjà groupés : il suffit de distinguer deux groupes
    return Gtk.CustomSorter.new(lambda a, b, _u: (a.group_rank > b.group_rank) - (a.group_rank < b.group_rank), None)


def _group_header_factory() -> Gtk.SignalListItemFactory:
    factory = Gtk.SignalListItemFactory()

    def setup(_f: object, header: Gtk.ListHeader) -> None:
        label = Gtk.Label(xalign=0)
        label.add_css_class("group-header")
        header.set_child(label)

    factory.connect("setup", setup)
    factory.connect("bind", lambda _f, header: header.get_child().set_text(header.get_item().group))
    return factory


# ---------------------------------------------------------------------------
# Base des vues
# ---------------------------------------------------------------------------

class ItemsView(Gtk.Box):
    """Modèle, sélection multiple et états (chargement, vide, erreur) d'une vue."""

    def __init__(
        self,
        on_selection_change: Callable[[list[FileItem]], None],
        on_activate: Callable[[FileItem], None],
        on_right_click: Callable[[Gtk.Widget, float, float, Optional[FileItem]], None],
        on_drop_paths: DropCallback,
        get_dir: Callable[[], Optional[str]],
        single: bool = False,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        self.add_css_class("content-area")
        self._on_selection_change = on_selection_change
        self._on_activate = on_activate
        self._on_right_click = on_right_click
        self._on_drop_paths = on_drop_paths
        self._suppress = False
        self._signature: list[tuple] = []

        self.store = Gio.ListStore.new(FileItem)
        self.model = Gtk.SortListModel.new(self.store, None)
        if single:
            self.selection = Gtk.SingleSelection(model=self.model, autoselect=False, can_unselect=True)
        else:
            self.selection = Gtk.MultiSelection.new(self.model)
        self.selection.connect("selection-changed", self._handle_selection_changed)

        self.view = self.create_view()
        self.view.connect("activate", self._handle_activate)

        self._stack = Gtk.Stack(vexpand=True, hexpand=True)
        spinner = Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self._stack.add_named(spinner, "loading")
        body = self.wrap_view(self.view)
        self._stack.add_named(body, "list")
        self._message = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, valign=Gtk.Align.CENTER, margin_start=16, margin_end=16)
        self._stack.add_named(self._message, "message")
        self.append(self._stack)

        _attach_right_click(self, lambda x, y: self._on_right_click(self, x, y, None))
        attach_drop_target(self, on_drop_paths, get_dir)

    # -- À définir par chaque vue ------------------------------------------

    def create_view(self) -> Gtk.Widget:
        raise NotImplementedError

    def wrap_view(self, view: Gtk.Widget) -> Gtk.Widget:
        return Gtk.ScrolledWindow(child=view, vexpand=True, hexpand=True)

    # -- Cellules ----------------------------------------------------------

    def equip_cell(self, widget: Gtk.Widget, list_item: Gtk.ListItem) -> None:
        """Clic droit, glisser et déposer sur une cellule."""
        _attach_right_click(widget, lambda x, y: self._on_cell_right_click(widget, x, y, list_item))
        _attach_drag_source(widget, lambda: self._drag_items(list_item.get_item()))

        def folder() -> Optional[str]:
            item = list_item.get_item()
            return item.path if item is not None and item.is_dir else None

        attach_drop_target(widget, self._on_drop_paths, folder)

    def _drag_items(self, item: Optional[FileItem]) -> list[FileItem]:
        if item is None:
            return []
        selected = self.get_selected_items()
        return selected if item in selected else [item]

    def _on_cell_right_click(self, widget: Gtk.Widget, x: float, y: float, list_item: Gtk.ListItem) -> None:
        item = list_item.get_item()
        if item is not None and not list_item.get_selected():
            self.selection.select_item(list_item.get_position(), True)
        self._on_right_click(widget, x, y, item)

    # -- Sélection ---------------------------------------------------------

    def _handle_selection_changed(self, *_args: object) -> None:
        if not self._suppress:
            self._on_selection_change(self.get_selected_items())

    def _handle_activate(self, _view: Gtk.Widget, position: int) -> None:
        item = self.model.get_item(position)
        if item is not None:
            self._on_activate(item)

    def get_selected_items(self) -> list[FileItem]:
        bitset = self.selection.get_selection()
        return [self.model.get_item(bitset.get_nth(i)) for i in range(bitset.get_size())]

    def select_paths_silently(self, paths: list[str]) -> list[FileItem]:
        """Sélectionne les chemins présents sans prévenir la fenêtre."""
        wanted = {normalize_location(p) for p in paths}
        if not wanted:
            return []
        hits = [i for i in range(self.model.get_n_items()) if normalize_location(self.model.get_item(i).path) in wanted]
        self._suppress = True
        try:
            for n, idx in enumerate(hits):
                self.selection.select_item(idx, n == 0)
        finally:
            self._suppress = False
        if hits:
            self.scroll_to(hits[0])
        return [self.model.get_item(i) for i in hits]

    def scroll_to(self, idx: int, focus: bool = False) -> None:
        """Rend l'élément visible (GTK 4.12+)."""
        flags = Gtk.ListScrollFlags.FOCUS if focus else Gtk.ListScrollFlags.NONE
        if isinstance(self.view, Gtk.ColumnView):
            self.view.scroll_to(idx, None, flags, None)
        else:
            self.view.scroll_to(idx, flags, None)

    def move_selection(self, delta: int) -> None:
        count = self.model.get_n_items()
        if count == 0:
            return
        bitset = self.selection.get_selection()
        if bitset.get_size() == 0:
            nxt = 0 if delta >= 0 else count - 1
        else:
            nxt = max(0, min(count - 1, bitset.get_nth(0) + delta))
        self.selection.select_item(nxt, True)
        self.scroll_to(nxt, focus=True)

    # -- Contenu -----------------------------------------------------------

    def set_loading(self) -> None:
        self._stack.set_visible_child_name("loading")

    def set_entries(self, items: list[FileItem], error: Optional[str] = None, empty_text: str = "Dossier vide") -> None:
        self._suppress = True
        try:
            # Contenu identique : ne rien reconstruire, le défilement est conservé
            signature = [] if error else [(it.path, it.mtime, it.size, it.mode, tuple(it.tags), it.group) for it in items]
            if signature != self._signature:
                self._signature = signature
                self.store.splice(0, self.store.get_n_items(), [] if error else items)
            self.selection.unselect_all()
        finally:
            self._suppress = False
        if error or not items:
            self._message.set_text(error or empty_text)
            self._message.set_css_classes(["permission-error-label" if error else "empty-state-label"])
            self._stack.set_visible_child_name("message")
        else:
            self._stack.set_visible_child_name("list")

    def refresh_cells(self) -> None:
        """Redessine les cellules (tags ou extensions modifiés), sélection conservée."""
        items = [self.store.get_item(i) for i in range(self.store.get_n_items())]
        selected = {it.path for it in self.get_selected_items()}
        self._suppress = True
        try:
            self.store.splice(0, len(items), items)
            for idx in range(self.model.get_n_items()):
                if self.model.get_item(idx).path in selected:
                    self.selection.select_item(idx, False)
        finally:
            self._suppress = False


# ---------------------------------------------------------------------------
# Icônes
# ---------------------------------------------------------------------------

class IconGridView(ItemsView):
    def __init__(self, *args: object, icon_size: int = 64, **kwargs: object) -> None:
        self._icon_size = icon_size
        super().__init__(*args, **kwargs)

    def create_view(self) -> Gtk.Widget:
        grid = Gtk.GridView(model=self.selection, factory=self._make_factory(), max_columns=30, min_columns=1, enable_rubberband=True)
        grid.add_css_class("icon-grid")
        grid.set_valign(Gtk.Align.FILL)
        return grid

    def set_icon_size(self, size: int) -> None:
        if size != self._icon_size:
            self._icon_size = size
            self.view.set_factory(self._make_factory())

    def _make_factory(self) -> Gtk.SignalListItemFactory:
        size = self._icon_size
        factory = Gtk.SignalListItemFactory()

        def setup(_f: object, li: Gtk.ListItem) -> None:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, valign=Gtk.Align.START, halign=Gtk.Align.CENTER)
            box.set_size_request(max(118, size + 44), -1)
            frame = Gtk.Box(halign=Gtk.Align.CENTER)
            frame.add_css_class("icon-frame")
            box.thumb = ThumbImage(size)
            frame.append(box.thumb)
            row = Gtk.Box(spacing=4, halign=Gtk.Align.CENTER)
            box.dots = tag_dots([])
            box.label = Gtk.Label(wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, lines=2, ellipsize=Pango.EllipsizeMode.MIDDLE,
                                  justify=Gtk.Justification.CENTER, max_width_chars=max(13, size // 6))
            attrs = Pango.AttrList()
            attrs.insert(Pango.attr_insert_hyphens_new(False))
            box.label.set_attributes(attrs)
            box.label.add_css_class("icon-label")
            row.append(box.dots)
            row.append(box.label)
            box.append(frame)
            box.append(row)
            self.equip_cell(box, li)
            li.set_child(box)

        def bind(_f: object, li: Gtk.ListItem) -> None:
            item, box = li.get_item(), li.get_child()
            box.thumb.show_item(item)
            box.label.set_text(display_name(item))
            box.set_tooltip_text(display_text(item.name))
            fill_tag_dots(box.dots, item.tags)
            _style_entry(box, item)

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        factory.connect("unbind", lambda _f, li: li.get_child().thumb.clear())
        return factory


# ---------------------------------------------------------------------------
# Liste
# ---------------------------------------------------------------------------

class FileListView(ItemsView):
    # (identifiant de tri, titre, largeur, alignement, texte)
    COLUMNS = (
        ("mtime", "Date de modification", 160, 0.0, lambda it: format_mtime(it.mtime) if it.mtime else "—"),
        ("size", "Taille", 90, 1.0, lambda it: "—" if it.is_dir else format_size(it.size)),
        ("kind", "Type", 170, 0.0, kind_label),
    )

    def __init__(self, *args: object, on_sort: Callable[[str, bool], None], **kwargs: object) -> None:
        self._on_sort = on_sort
        self._columns: dict[str, Gtk.ColumnViewColumn] = {}
        self._syncing_sort = False
        super().__init__(*args, **kwargs)

    def create_view(self) -> Gtk.Widget:
        cv = Gtk.ColumnView(model=self.selection, enable_rubberband=True)
        cv.add_css_class("finder-column-view")

        name_factory = Gtk.SignalListItemFactory()
        name_factory.connect("setup", self._setup_name)
        name_factory.connect("bind", self._bind_name)
        self._add_column(cv, "name", "Nom", name_factory, None)
        for key, title, width, xalign, text in self.COLUMNS:
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self._setup_text, xalign)
            factory.connect("bind", lambda _f, li, fn=text: li.get_child().set_text(fn(li.get_item())))
            self._add_column(cv, key, title, factory, width)

        # Le tri réel est fait par arrange_items() : cliquer un en-tête change le réglage
        cv.get_sorter().connect("changed", self._on_header_sort)
        return cv

    def _add_column(self, cv: Gtk.ColumnView, key: str, title: str, factory: Gtk.ListItemFactory, width: Optional[int]) -> None:
        col = Gtk.ColumnViewColumn(title=title, factory=factory, resizable=True, expand=width is None)
        if width is not None:
            col.set_fixed_width(width)
        col.set_sorter(Gtk.CustomSorter.new(lambda _a, _b, _u: 0, None))
        self._columns[key] = col
        cv.append_column(col)

    def _on_header_sort(self, sorter: Gtk.ColumnViewSorter, _change: object) -> None:
        if self._syncing_sort:
            return
        col = sorter.get_primary_sort_column()
        for key, candidate in self._columns.items():
            if candidate == col:
                desc = sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
                GLib.idle_add(self._on_sort, key, desc)

    def show_sort(self, key: str, descending: bool) -> None:
        """Place la flèche de tri sur la colonne correspondant au réglage."""
        self._syncing_sort = True
        try:
            self.view.sort_by_column(self._columns.get(key), Gtk.SortType.DESCENDING if descending else Gtk.SortType.ASCENDING)
        finally:
            self._syncing_sort = False

    def set_grouped(self, grouped: bool) -> None:
        if not hasattr(self.view, "set_header_factory"):  # GTK < 4.12
            return
        self.model.set_section_sorter(_group_sorter() if grouped else None)
        self.view.set_header_factory(_group_header_factory() if grouped else None)

    def _setup_name(self, _f: object, li: Gtk.ListItem) -> None:
        box = Gtk.Box(spacing=7)
        box.thumb = ThumbImage(18, framed=False)
        box.label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True)
        box.dots = tag_dots([])
        for child in (box.thumb, box.label, box.dots):
            box.append(child)
        self.equip_cell(box, li)
        li.set_child(box)

    def _bind_name(self, _f: object, li: Gtk.ListItem) -> None:
        item, box = li.get_item(), li.get_child()
        box.thumb.show_item(item)
        box.label.set_text(display_name(item))
        fill_tag_dots(box.dots, item.tags)
        _style_entry(box, item)

    def _setup_text(self, _f: object, li: Gtk.ListItem, xalign: float) -> None:
        label = Gtk.Label(xalign=xalign, ellipsize=Pango.EllipsizeMode.END)
        label.add_css_class("meta-dim")
        self.equip_cell(label, li)
        li.set_child(label)


# ---------------------------------------------------------------------------
# Colonnes
# ---------------------------------------------------------------------------

class MillerColumn(ItemsView):
    """Une colonne ; la sélection y est simple, comme la navigation qu'elle pilote."""

    def __init__(
        self,
        dir_path: str,
        col_index: int,
        on_select: Callable[[int, Optional[FileItem]], None],
        on_activate: Callable[[FileItem], None],
        on_right_click: Callable[[Gtk.Widget, float, float, Optional[FileItem], str], None],
        on_drop_paths: DropCallback,
        get_dir: Callable[[], Optional[str]],
        width: int = 235,
    ) -> None:
        self.dir_path = dir_path
        self.col_index = col_index
        super().__init__(
            on_selection_change=lambda items: on_select(col_index, items[0] if items else None),
            on_activate=on_activate,
            on_right_click=lambda w, x, y, it: on_right_click(w, x, y, it, dir_path),
            on_drop_paths=on_drop_paths,
            get_dir=get_dir,
            single=True,
        )
        self.add_css_class("miller-column")
        self.set_hexpand(False)
        self.set_size_request(width, -1)

    def create_view(self) -> Gtk.Widget:
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup)
        factory.connect("bind", self._bind)
        view = Gtk.ListView(model=self.selection, factory=factory)
        view.add_css_class("miller-list-view")
        return view

    def wrap_view(self, view: Gtk.Widget) -> Gtk.Widget:
        return Gtk.ScrolledWindow(child=view, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)

    def set_grouped(self, grouped: bool) -> None:
        if not hasattr(self.view, "set_header_factory"):
            return
        self.model.set_section_sorter(_group_sorter() if grouped else None)
        self.view.set_header_factory(_group_header_factory() if grouped else None)

    def _setup(self, _f: object, li: Gtk.ListItem) -> None:
        box = Gtk.Box(spacing=7)
        box.thumb = ThumbImage(18, framed=False)
        box.label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        box.dots = tag_dots([])
        box.chevron = Gtk.Image(icon_name="go-next-symbolic", pixel_size=10)
        box.chevron.add_css_class("miller-row-chevron")
        for child in (box.thumb, box.label, box.dots, box.chevron):
            box.append(child)
        self.equip_cell(box, li)
        li.set_child(box)

    def _bind(self, _f: object, li: Gtk.ListItem) -> None:
        item, box = li.get_item(), li.get_child()
        box.thumb.show_item(item)
        box.label.set_text(display_name(item))
        box.chevron.set_visible(item.is_dir)
        fill_tag_dots(box.dots, item.tags)
        _style_entry(box, item)


# ---------------------------------------------------------------------------
# Galerie
# ---------------------------------------------------------------------------

class GalleryView(ItemsView):
    """Grand aperçu de l'élément sélectionné, au-dessus d'une bande de vignettes."""

    def create_view(self) -> Gtk.Widget:
        factory = Gtk.SignalListItemFactory()

        def setup(_f: object, li: Gtk.ListItem) -> None:
            thumb = ThumbImage(56)
            self.equip_cell(thumb, li)
            li.set_child(thumb)

        factory.connect("setup", setup)
        factory.connect("bind", lambda _f, li: (li.get_child().show_item(li.get_item()), _style_entry(li.get_child(), li.get_item())))
        factory.connect("unbind", lambda _f, li: li.get_child().clear())
        view = Gtk.ListView(model=self.selection, factory=factory, orientation=Gtk.Orientation.HORIZONTAL)
        view.add_css_class("gallery-strip")
        self.selection.connect("selection-changed", lambda *_a: self._update_stage())
        return view

    def wrap_view(self, view: Gtk.Widget) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, vexpand=True)
        stage.add_css_class("gallery-stage")
        self._stage_icon = Gtk.Image(pixel_size=220, vexpand=True)
        self._stage_picture = Gtk.Picture(vexpand=True, hexpand=True, can_shrink=True)
        self._stage_name = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE)
        self._stage_name.add_css_class("preview-filename")
        self._stage_meta = Gtk.Label()
        self._stage_meta.add_css_class("meta-dim")
        for child in (self._stage_icon, self._stage_picture, self._stage_name, self._stage_meta):
            stage.append(child)
        box.append(stage)
        strip = Gtk.ScrolledWindow(child=view, vscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=88)
        strip.add_css_class("gallery-strip-area")
        box.append(strip)
        self._stage_path: Optional[str] = None
        return box

    def _update_stage(self) -> None:
        items = self.get_selected_items()
        if not items:
            return
        item = items[0]
        self._stage_path = item.path
        self._stage_icon.set_from_gicon(item.icon)
        self._stage_icon.set_visible(True)
        self._stage_picture.set_visible(False)
        self._stage_name.set_text(display_name(item))
        self._stage_meta.set_text(kind_label(item) if item.is_dir else f"{kind_label(item)} — {format_size(item.size)}")

        def ready(texture: Optional[Gdk.Texture], path: str = item.path) -> None:
            if texture is not None and path == self._stage_path:
                self._stage_picture.set_paintable(texture)
                self._stage_picture.set_visible(True)
                self._stage_icon.set_visible(False)

        thumbnails.request(item, 1200, ready)

    def set_entries(self, items: list[FileItem], error: Optional[str] = None, empty_text: str = "Dossier vide") -> None:
        super().set_entries(items, error, empty_text)
        # Comme macOS, la galerie montre toujours un élément
        if items and not error:
            self.selection.select_item(0, True)


# ---------------------------------------------------------------------------
# Panneau d'aperçu
# ---------------------------------------------------------------------------

class MetadataPreviewPanel(Gtk.ScrolledWindow):
    """Aperçu et métadonnées de l'élément sélectionné."""

    def __init__(self, item: FileItem, on_quicklook: Callable[[str], None], on_info: Callable[[FileItem], None]) -> None:
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.set_size_request(270, -1)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class("preview-column")
        self.set_child(box)

        thumb = ThumbImage(200)
        thumb.show_item(item)
        box.append(thumb)

        name = Gtk.Label(label=display_text(item.name), wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0, margin_top=8)
        name.add_css_class("preview-filename")
        box.append(name)
        kind = kind_label(item)
        subtitle = Gtk.Label(label=kind if item.is_dir else f"{kind} — {format_size(item.size)}", xalign=0, wrap=True)
        subtitle.add_css_class("meta-dim")
        box.append(subtitle)

        title = Gtk.Label(label="Informations", xalign=0)
        title.add_css_class("preview-section")
        box.append(title)
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        rows = [
            ("Création", format_mtime(item.created) if item.created else "—"),
            ("Modification", format_mtime(item.mtime) if item.mtime else "—"),
            ("Permissions", format_permissions(item.mode) if item.mode else "—"),
        ]
        for idx, (key, value) in enumerate(rows):
            key_label = Gtk.Label(label=key, xalign=0)
            key_label.add_css_class("preview-key")
            value_label = Gtk.Label(label=value, xalign=1, hexpand=True, selectable=True, can_focus=False)
            value_label.add_css_class("preview-val")
            grid.attach(key_label, 0, idx, 1, 1)
            grid.attach(value_label, 1, idx, 1, 1)
        box.append(grid)

        if item.tags:
            tags_title = Gtk.Label(label="Tags", xalign=0)
            tags_title.add_css_class("preview-section")
            box.append(tags_title)
            for tag in item.tags:
                row = Gtk.Box(spacing=6)
                row.append(tag_dots([tag]))
                row.append(Gtk.Label(label=tag, xalign=0))
                box.append(row)

        actions = Gtk.Box(spacing=8, margin_top=10)
        for label, tip, handler in (
            ("Coup d'œil", "Espace", lambda _b: on_quicklook(item.path)),
            ("Plus d'infos", "Ctrl+I", lambda _b: on_info(item)),
        ):
            btn = Gtk.Button(label=label, tooltip_text=tip)
            btn.connect("clicked", handler)
            actions.append(btn)
        box.append(actions)
