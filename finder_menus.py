"""
finder_menus.py — Menus du Finder : modèle unique pour la barre des menus et le
bouton « … », et menu contextuel.

Les raccourcis indiqués ici sont affichés seulement ; ils sont traités par
FinderWindow._on_key_pressed.
"""

from __future__ import annotations

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

import trash_store
from file_extras import is_archive
from file_model import FileItem
from file_ops import clipboard
from file_tags import TAGS
from finder_dialogs import tag_button
from gio_location import is_remote_location

SORTS = (("name", "Nom"), ("kind", "Type"), ("mtime", "Date de modification"), ("created", "Date de création"), ("size", "Taille"), ("tags", "Tags"))
GROUPS = (("none", "Aucun"), ("kind", "Type"), ("mtime", "Date de modification"), ("size", "Taille"), ("tags", "Tags"))
VIEWS = (("icons", "Icônes"), ("list", "Liste"), ("columns", "Colonnes"), ("gallery", "Galerie"))

Entry = tuple[str, str, str]  # (libellé, action, raccourci)


def _section(menu: Gio.Menu, *entries: Entry) -> None:
    section = Gio.Menu()
    for label, action, accel in entries:
        item = Gio.MenuItem.new(label, action)
        if accel:
            item.set_attribute_value("accel", GLib.Variant("s", accel))
        section.append_item(item)
    menu.append_section(None, section)


def sort_menu() -> Gio.Menu:
    menu = Gio.Menu()
    group = Gio.Menu()
    for key, label in GROUPS:
        group.append(label, f"win.group-by::{key}")
    menu.append_section("Grouper par", group)
    sort = Gio.Menu()
    for key, label in SORTS:
        sort.append(label, f"win.sort-by::{key}")
    menu.append_section("Trier par", sort)
    _section(menu, ("Ordre inverse", "win.sort-desc", ""), ("Dossiers en haut", "win.folders-first", ""))
    return menu


def main_menu() -> Gio.Menu:
    bar = Gio.Menu()

    file_menu = Gio.Menu()
    _section(file_menu, ("Nouvel onglet", "win.new-tab", "<Control>t"), ("Nouveau dossier", "win.new-folder", "<Control><Shift>n"),
             ("Nouveau dossier avec la sélection", "win.folder-from-selection", "<Control><Alt>n"),
             ("Ouvrir", "win.open", "<Control>Down"), ("Fermer l'onglet", "win.close-tab", "<Control>w"))
    _section(file_menu, ("Lire les informations", "win.info", "<Control>i"), ("Renommer", "win.rename", "F2"),
             ("Compresser", "win.compress", ""), ("Dupliquer", "win.duplicate", "<Control>d"),
             ("Créer un alias", "win.make-alias", "<Control><Alt>a"), ("Coup d'œil", "win.quicklook", "space"))
    _section(file_menu, ("Placer dans la corbeille", "win.trash", "<Control>BackSpace"),
             ("Vider la corbeille…", "win.empty-trash", "<Control><Shift>BackSpace"))
    bar.append_submenu("Fichier", file_menu)

    edit = Gio.Menu()
    _section(edit, ("Annuler", "win.undo", "<Control>z"))
    _section(edit, ("Couper", "win.cut", "<Control>x"), ("Copier", "win.copy", "<Control>c"), ("Coller", "win.paste", "<Control>v"),
             ("Copier le chemin", "win.copy-path", "<Control><Alt>c"), ("Tout sélectionner", "win.select-all", "<Control>a"))
    _section(edit, ("Rechercher", "win.focus-search", "<Control>f"))
    bar.append_submenu("Édition", edit)

    view = Gio.Menu()
    modes = Gio.Menu()
    for i, (key, label) in enumerate(VIEWS):
        item = Gio.MenuItem.new(label, f"win.view-mode::{key}")
        item.set_attribute_value("accel", GLib.Variant("s", f"<Control>{i + 1}"))
        modes.append_item(item)
    view.append_section(None, modes)
    arrange = Gio.Menu()
    arrange.append_submenu("Trier et grouper", sort_menu())
    view.append_section(None, arrange)
    _section(view, ("Barre latérale", "win.show-sidebar", "<Control><Alt>s"), ("Aperçu", "win.show-preview", "<Control><Shift>p"),
             ("Barre de chemin", "win.show-path-bar", ""), ("Barre d'état", "win.show-status-bar", ""),
             ("Fichiers cachés", "win.show-hidden", "<Control><Shift>period"), ("Barre des menus", "win.show-menu-bar", ""))
    _section(view, ("Actualiser", "win.refresh", "F5"), ("Clair / sombre", "win.toggle-theme", ""))
    bar.append_submenu("Présentation", view)

    go = Gio.Menu()
    _section(go, ("Précédent", "win.back", "<Alt>Left"), ("Suivant", "win.forward", "<Alt>Right"), ("Dossier parent", "win.parent", "<Control>Up"))
    _section(go, ("Récents", "win.go-recents", "<Control><Shift>f"), ("Documents", "win.go-documents", "<Control><Shift>o"),
             ("Bureau", "win.go-desktop", "<Control><Shift>d"), ("Téléchargements", "win.go-downloads", "<Control><Alt>l"),
             ("Dossier personnel", "win.go-home", "<Control><Shift>h"), ("Corbeille", "win.go-trash", ""))
    _section(go, ("Aller au dossier…", "win.edit-path", "<Control><Shift>g"), ("Se connecter au serveur…", "win.connect-server", "<Control>k"),
             ("Google Drive", "win.google-drive", ""))
    bar.append_submenu("Aller", go)

    tools = Gio.Menu()
    _section(tools, ("Spotlight", "win.spotlight", "<Control>space"), ("Ouvrir un terminal ici", "win.open-terminal", ""),
             ("Espace disque et doublons…", "win.disk-usage", ""))
    _section(tools, ("Réglages…", "win.settings", "<Control>comma"))
    bar.append_submenu("Outils", tools)
    return bar


class ContextMenuMixin:
    """Menu contextuel de FinderWindow."""

    def _show_context_menu(self, anchor: Gtk.Widget, x: float, y: float, item: Optional[FileItem], target_dir: str) -> None:
        if self._active_popover is not None:
            self._active_popover.popdown()

        popover = Gtk.Popover(has_arrow=False, halign=Gtk.Align.START)
        popover.set_parent(anchor)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("context-menu-box")

        def add(label: str, cb: Callable[[], object], accel: str = "", sensitive: bool = True) -> None:
            row = Gtk.Box(spacing=18)
            row.append(Gtk.Label(label=label, xalign=0, hexpand=True))
            if accel:
                hint = Gtk.Label(label=accel)
                hint.add_css_class("menu-accel")
                row.append(hint)
            btn = Gtk.Button(child=row, sensitive=sensitive)
            btn.connect("clicked", lambda _b: (popover.popdown(), cb()))
            box.append(btn)

        def separator() -> None:
            box.append(Gtk.Separator())

        in_trash = trash_store.is_in_trash(item.path if item else target_dir)
        if in_trash:
            self._fill_trash_menu(add, separator, item)
        elif item is not None:
            self._fill_item_menu(add, separator, box, popover, item)
        else:
            self._fill_background_menu(add, separator, target_dir)

        popover.set_child(box)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()

    def _fill_trash_menu(self, add: Callable, separator: Callable, item: Optional[FileItem]) -> None:
        if item is not None:
            add("Remettre", self._restore_selection)
            add("Coup d'œil", lambda: self._open_quicklook(item.path), "Espace")
            separator()
            add("Supprimer immédiatement…", self._delete_selection_forever)
        add("Vider la corbeille…", self._confirm_empty_trash, sensitive=trash_store.count() > 0)

    def _fill_item_menu(self, add: Callable, separator: Callable, box: Gtk.Box, popover: Gtk.Popover, item: FileItem) -> None:
        many = len(self._selected_items) > 1
        local = not is_remote_location(item.path)
        add("Ouvrir", self._open_selection)
        if item.is_dir:
            add("Ouvrir dans un nouvel onglet", lambda: self._new_tab(item.path))
        elif local:
            add("Ouvrir avec…", lambda: self._open_with_dialog(item))
        if self._is_flat_listing():
            add("Afficher dans le dossier parent", lambda: self._reveal(item.path))
        if not local:
            return
        separator()
        add("Placer dans la corbeille", self._trash_selection, "Ctrl+⌫")
        separator()
        add("Lire les informations", self._show_info, "Ctrl+I")
        add("Renommer…", self._rename_selection, "F2")
        add("Compresser", self._compress_selection)
        if not many and is_archive(item.name):
            add("Extraire ici", lambda: self._extract(item.path))
        add("Dupliquer", self._duplicate_selection, "Ctrl+D")
        add("Créer un alias", self._alias_selection)
        add("Coup d'œil", lambda: self._open_quicklook(item.path), "Espace")
        separator()
        add("Copier", self._copy_selection, "Ctrl+C")
        add("Couper", self._cut_selection, "Ctrl+X")
        add("Copier le chemin", self._copy_path)
        if item.is_dir and not many:
            add("Coller dans ce dossier", lambda: self._paste_into(item.path), sensitive=clipboard.has_items())
        separator()
        paths = [it.path for it in self._selected_items]
        tags = Gtk.Box(spacing=5, margin_start=9, margin_top=4, margin_bottom=4)
        for tag, _css in TAGS:
            btn = tag_button(tag, all(tag in it.tags for it in self._selected_items))
            btn.connect("clicked", lambda _b, t=tag: (popover.popdown(), self._toggle_tag(paths, t)))
            tags.append(btn)
        box.append(tags)
        separator()
        if many:
            add("Nouveau dossier avec la sélection", self._folder_from_selection)
        if item.is_dir and not many:
            add("Ajouter à la barre latérale", lambda: self._add_favorite(item.path))
            add("Ouvrir un terminal ici", lambda: self._open_terminal(item.path))

    def _fill_background_menu(self, add: Callable, separator: Callable, target_dir: str) -> None:
        writable = self._is_local_dir(target_dir)
        add("Nouveau dossier", lambda: self._prompt_new_folder(target_dir), "Ctrl+Maj+N", writable)
        add("Coller", lambda: self._paste_into(target_dir), "Ctrl+V", writable and clipboard.has_items())
        separator()
        add("Lire les informations", lambda: self._show_info_for(target_dir), sensitive=writable)
        add("Ouvrir un terminal ici", lambda: self._open_terminal(target_dir), sensitive=writable)
        separator()
        shown = "Masquer" if self._settings["show_hidden"] else "Afficher"
        add(f"{shown} les fichiers cachés", self._toggle_hidden, "Ctrl+H")
        add("Actualiser", self._refresh_current_view, "F5")

    def _on_popover_closed(self, popover: Gtk.Popover) -> None:
        GLib.idle_add(self._cleanup_popover, popover)

    def _cleanup_popover(self, popover: Gtk.Popover) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        if popover is self._active_popover:
            self._active_popover = None
        return False
