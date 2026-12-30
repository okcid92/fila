"""
disk_usage_window.py — Fenêtre « Espace disque » : gros dossiers et doublons.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from disk_usage import Child, FileCopy, ScanCancelled, children_sync, find_duplicates_sync, removable, scan_usage_sync, wasted
from file_model import folder_icon_name
from file_ops import format_size
from finder_dialogs import MacDialog, confirm, push_button
from spotlight_index import display_path, display_text

MAX_ROWS = 200


def _label(text: str, css: str = "", **props: object) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, **props)
    if css:
        label.add_css_class(css)
    return label


class DiskUsageWindow(MacDialog):
    """Analyse un dossier. Rien n'est supprimé d'ici : les doublons choisis vont à la corbeille."""

    def __init__(
        self,
        parent: Gtk.Window,
        folder: str,
        on_reveal: Callable[[str], None],
        on_trash: Callable[[list[str], Callable[[], None]], None],
    ) -> None:
        super().__init__(parent, "Espace disque", 640, modal=False)
        self._root = self._folder = folder
        self._on_reveal, self._on_trash = on_reveal, on_trash
        self._totals: dict[str, int] = {}
        self._groups: list[list[FileCopy]] = []
        self._chosen: set[str] = set()
        self._load_token = 0
        self._cancel = threading.Event()

        head = Gtk.Box(spacing=10)
        self._up = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Dossier parent", valign=Gtk.Align.CENTER, sensitive=False)
        self._up.add_css_class("flat")
        self._up.connect("clicked", lambda _b: self._open(os.path.dirname(self._folder)))
        head.append(self._up)
        self._where = _label("", hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        head.append(self._where)
        self._total = _label("", "meta-dim")
        head.append(self._total)
        self.body.append(head)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self._list.add_css_class("disk-list")
        self._list.connect("row-activated", self._on_row_activated)
        scroll = Gtk.ScrolledWindow(child=self._list, hscrollbar_policy=Gtk.PolicyType.NEVER, height_request=420)
        scroll.add_css_class("settings-group")
        self.body.append(scroll)

        foot = Gtk.Box(spacing=8)
        self._spinner = Gtk.Spinner()
        foot.append(self._spinner)
        self._state = _label("", "meta-dim", hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        foot.append(self._state)
        self._mode_btn = push_button("Chercher les doublons", self._toggle_mode)
        foot.append(self._mode_btn)
        self._trash_btn = push_button("Placer dans la corbeille", self._confirm_trash, "destructive-action")
        self._trash_btn.set_visible(False)
        foot.append(self._trash_btn)
        self.body.append(foot)

        self._duplicates = False
        self.connect("close-request", self._on_close)
        self._scan()

    # -- Tâches de fond ----------------------------------------------------

    def _on_close(self, _win: Gtk.Window) -> bool:
        self._stop()
        return False

    def _stop(self) -> None:
        self._load_token += 1
        self._cancel.set()

    def _start(self, busy: str, work: Callable[[Callable[[], bool], Callable[[int, int], None]], object], done: Callable[[object], None]) -> None:
        """Lance `work(annulé, avancement)` dans un thread ; une tâche plus récente l'annule."""
        self._stop()
        token, cancel = self._load_token, threading.Event()
        self._cancel = cancel
        self._spinner.start()
        self._state.set_text(busy)

        def show(count: int, size: int) -> bool:
            if token == self._load_token and count:
                seen = f"{count:,}".replace(",", "\u202f")
                self._state.set_text(f"{busy} {seen} éléments" + (f", {format_size(size)}" if size else ""))
            return False

        def finish(result: object, error: str) -> bool:
            if token == self._load_token:
                self._spinner.stop()
                self._state.set_text(error)
                if not error:
                    done(result)
            return False

        def worker() -> None:
            try:
                GLib.idle_add(finish, work(cancel.is_set, lambda c, s: GLib.idle_add(show, c, s)), "")
            except ScanCancelled:
                pass
            except OSError as exc:
                GLib.idle_add(finish, None, f"Lecture impossible : {exc.strerror or exc}")

        threading.Thread(target=worker, daemon=True).start()

    # -- Gros dossiers -----------------------------------------------------

    def _scan(self) -> None:
        self._set_place(self._root)

        def done(totals: object) -> None:
            self._totals = totals
            self._open(self._root)

        self._start("Analyse…", lambda cancelled, progress: scan_usage_sync(self._root, cancelled, progress), done)

    def _set_place(self, folder: str) -> None:
        self._folder = folder
        self._where.set_text(display_path(folder))
        self._up.set_sensitive(not self._duplicates and folder != self._root)
        self._total.set_text(format_size(self._totals[folder]) if folder in self._totals else "")

    def _open(self, folder: str) -> None:
        self._set_place(folder)
        self._start("", lambda _c, _p: children_sync(folder, self._totals), self._show_children)

    def _clear(self) -> None:
        self._list.remove_all()

    def _show_children(self, children: list[Child]) -> None:
        self._clear()
        whole = max(1, self._totals.get(self._folder, 1))
        for child in children[:MAX_ROWS]:
            row = Gtk.ListBoxRow()
            row.child_info = child
            box = Gtk.Box(spacing=10)
            box.append(Gtk.Image(icon_name=folder_icon_name(child.path) if child.is_dir else "text-x-generic", pixel_size=22))
            box.append(_label(display_text(child.name), hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE))
            bar = Gtk.ProgressBar(fraction=min(1.0, child.size / whole), width_request=150, valign=Gtk.Align.CENTER)
            box.append(bar)
            size = Gtk.Label(label=format_size(child.size), xalign=1, width_chars=10)
            size.add_css_class("meta-dim")
            box.append(size)
            row.set_child(box)
            self._list.append(row)
        more = len(children) - MAX_ROWS
        if not children:
            self._state.set_text("Ce dossier est vide.")
        else:
            self._state.set_text(f"Et {more} éléments plus petits" if more > 0 else "Double-clic : ouvrir un dossier ou montrer un fichier")

    def _on_row_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        child: Optional[Child] = getattr(row, "child_info", None)
        if child is None:
            return
        if child.is_dir and child.path in self._totals:
            self._open(child.path)
        else:
            self._on_reveal(child.path)

    # -- Doublons ----------------------------------------------------------

    def _toggle_mode(self) -> None:
        self._duplicates = not self._duplicates
        self._mode_btn.set_label("Voir les dossiers" if self._duplicates else "Chercher les doublons")
        self._trash_btn.set_visible(self._duplicates)
        self._clear()
        if not self._duplicates:
            if self._root in self._totals:
                self._open(self._folder)
            else:
                self._scan()
            return
        folder = self._folder
        self._chosen.clear()
        self._sync_trash_button()
        self._set_place(folder)
        self._start("Recherche de doublons…", lambda cancelled, progress: find_duplicates_sync(folder, cancelled, progress), self._show_groups)

    def _show_groups(self, groups: list[list[FileCopy]]) -> None:
        self._groups = groups
        self._chosen.clear()
        self._clear()
        for group in groups[:MAX_ROWS]:
            head = Gtk.ListBoxRow(selectable=False, activatable=False)
            head.set_child(_label(f"{len(group)} copies identiques de {format_size(group[0].size)}", "preview-section"))
            self._list.append(head)
            boxes: list[Gtk.CheckButton] = []
            for copy in group:
                row = Gtk.ListBoxRow(activatable=False)
                line = Gtk.Box(spacing=10)
                check = Gtk.CheckButton(tooltip_text="Placer cette copie dans la corbeille", valign=Gtk.Align.CENTER)
                boxes.append(check)
                check.connect("toggled", self._on_checked, copy.path, boxes)
                line.append(check)
                line.append(_label(display_path(copy.path), hexpand=True, ellipsize=Pango.EllipsizeMode.START, tooltip_text=display_text(copy.path)))
                show = Gtk.Button(icon_name="folder-symbolic", tooltip_text="Montrer dans le Finder", valign=Gtk.Align.CENTER)
                show.add_css_class("flat")
                show.connect("clicked", lambda _b, p=copy.path: self._on_reveal(p))
                line.append(show)
                row.set_child(line)
                self._list.append(row)
        self._sync_trash_button()
        if groups:
            self._state.set_text(f"{format_size(sum(map(wasted, groups)))} récupérables. Cochez les copies à jeter.")
        else:
            self._state.set_text("Aucun doublon de plus de 1 Mo ici.")

    def _on_checked(self, check: Gtk.CheckButton, path: str, boxes: list[Gtk.CheckButton]) -> None:
        (self._chosen.add if check.get_active() else self._chosen.discard)(path)
        # Toujours garder une copie : la dernière case libre se verrouille
        free = [b for b in boxes if not b.get_active()]
        for box in boxes:
            box.set_sensitive(box.get_active() or len(free) > 1)
        self._sync_trash_button()

    def _sync_trash_button(self) -> None:
        self._trash_btn.set_sensitive(bool(self._chosen))

    def _confirm_trash(self) -> None:
        paths = [path for group in self._groups for path in removable(group, self._chosen)]
        if not paths:
            self._state.set_text("Ces fichiers ont changé depuis l'analyse : relancez la recherche.")
            return
        what = f"« {Path(paths[0]).name} »" if len(paths) == 1 else f"{len(paths)} copies"

        def done() -> None:
            self._show_groups([g for g in ([c for c in group if os.path.lexists(c.path)] for group in self._groups) if len(g) > 1])
            self._totals = {}  # les tailles affichées ne sont plus justes

        confirm(self, "Placer dans la corbeille", f"Placer {what} dans la corbeille ? Une copie de chaque fichier est conservée.",
                "Placer dans la corbeille", lambda: self._on_trash(paths, done))
