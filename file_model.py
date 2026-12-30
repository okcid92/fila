"""
file_model.py — Modèle de données GObject, énumération Gio asynchrone,
surveillance Gio.FileMonitor, cache de favoris et pile d'annulation (Undo).
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, GObject

from gio_location import is_remote_location, join_location, to_gfile, to_uri

ENUM_ATTRS = ",".join(
    [
        "standard::name",
        "standard::display-name",
        "standard::type",
        "standard::is-symlink",
        "standard::is-hidden",
        "standard::size",
        "standard::content-type",
        "standard::icon",
        "time::modified",
        "unix::mode",
    ]
)

CONFIG_DIR = Path.home() / ".config" / "kali-macos-suite"
FAVORITES_PATH = CONFIG_DIR / "favorites.json"


class FileItem(GObject.Object):
    """Élément de fichier/dossier compatible Gio.ListStore / Gtk.ListView / Gtk.ColumnView."""

    __gtype_name__ = "KaliMacosFileItem"

    def __init__(
        self,
        name: str,
        path: str,
        is_dir: bool = False,
        is_symlink: bool = False,
        is_hidden: bool = False,
        size: int = 0,
        mtime: float = 0.0,
        mode: int = 0,
        mime_type: str = "application/octet-stream",
        icon: Optional[Gio.Icon] = None,
        error: Optional[str] = None,
        uri: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.name = name
        self.path = path
        self.uri = uri or to_uri(path)
        self.is_dir = is_dir
        self.is_symlink = is_symlink
        self.is_hidden = is_hidden
        self.size = size
        self.mtime = mtime
        self.mode = mode
        self.mime_type = mime_type
        self.icon = icon or Gio.ThemedIcon.new(
            "folder-symbolic" if is_dir else "text-x-generic-symbolic"
        )
        self.error = error

    @property
    def gfile(self) -> Gio.File:
        return Gio.File.new_for_uri(self.uri)


def _info_to_file_item(parent_location: str, info: Gio.FileInfo) -> FileItem:
    name = info.get_name() or info.get_display_name() or ""
    full_location = join_location(parent_location, name)
    ftype = info.get_file_type()
    is_dir = ftype == Gio.FileType.DIRECTORY
    is_symlink = bool(info.get_is_symlink())
    is_hidden = bool(info.get_is_hidden()) or name.startswith(".")
    size = int(info.get_size()) if not is_dir else 0
    mtime = float(info.get_attribute_uint64("time::modified"))
    mode = int(info.get_attribute_uint32("unix::mode")) if info.has_attribute("unix::mode") else (
        (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
    )
    mime_type = "inode/directory" if is_dir else (info.get_content_type() or "application/octet-stream")
    icon = info.get_icon()
    return FileItem(
        name=name,
        path=full_location,
        uri=to_uri(full_location),
        is_dir=is_dir,
        is_symlink=is_symlink,
        is_hidden=is_hidden,
        size=size,
        mtime=mtime,
        mode=mode,
        mime_type=mime_type,
        icon=icon,
    )


def enumerate_directory_async(
    dir_path: str,
    show_hidden: bool = False,
    cancellable: Optional[Gio.Cancellable] = None,
    batch_size: int = 128,
    on_done: Optional[Callable[[list[FileItem], Optional[str]], None]] = None,
) -> Gio.Cancellable:
    """Liste un dossier local ou distant (URI) de manière asynchrone et annulable via Gio."""
    cancel = cancellable or Gio.Cancellable()
    gfile = to_gfile(dir_path)
    items: list[FileItem] = []

    def finish(err: Optional[str] = None) -> None:
        if cancel.is_cancelled():
            return
        if err is None:
            items.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        if on_done is not None:
            on_done(items, err)

    def on_next_files(enumerator: Gio.FileEnumerator, res: Gio.AsyncResult) -> None:
        if cancel.is_cancelled():
            enumerator.close_async(GLib.PRIORITY_DEFAULT, None, None)
            return
        try:
            infos = enumerator.next_files_finish(res)
        except GLib.Error as exc:
            enumerator.close_async(GLib.PRIORITY_DEFAULT, None, None)
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            finish(f"Erreur de lecture : {exc.message}")
            return

        if not infos:
            enumerator.close_async(GLib.PRIORITY_DEFAULT, None, None)
            finish(None)
            return

        for info in infos:
            item = _info_to_file_item(dir_path, info)
            if not show_hidden and item.is_hidden:
                continue
            items.append(item)

        enumerator.next_files_async(batch_size, GLib.PRIORITY_DEFAULT, cancel, on_next_files)

    def on_enumerate(source: Gio.File, res: Gio.AsyncResult) -> None:
        if cancel.is_cancelled():
            return
        try:
            enumerator = source.enumerate_children_finish(res)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.PERMISSION_DENIED):
                finish("Permission refusée pour ouvrir ce dossier.")
            elif exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND):
                finish("Dossier introuvable.")
            elif exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_DIRECTORY):
                finish("Ce chemin n'est pas un dossier.")
            else:
                finish(f"Erreur d'accès : {exc.message}")
            return

        enumerator.next_files_async(batch_size, GLib.PRIORITY_DEFAULT, cancel, on_next_files)

    gfile.enumerate_children_async(
        ENUM_ATTRS,
        Gio.FileQueryInfoFlags.NONE,
        GLib.PRIORITY_DEFAULT,
        cancel,
        on_enumerate,
    )
    return cancel


class DirectoryMonitor:
    """Surveille un dossier avec Gio.FileMonitor et anti-rebond intégré."""

    def __init__(self, path: str, on_changed: Callable[[str], None], debounce_ms: int = 250) -> None:
        self._path = path
        self._on_changed = on_changed
        self._debounce_ms = debounce_ms
        self._timer_id: int = 0
        self._monitor: Optional[Gio.FileMonitor] = None
        try:
            gfile = Gio.File.new_for_path(path)
            self._monitor = gfile.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self._monitor.connect("changed", self._handle_change)
        except Exception:
            self._monitor = None

    def _handle_change(
        self,
        _monitor: Gio.FileMonitor,
        _file: Gio.File,
        _other: Optional[Gio.File],
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        if event_type in (
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.MOVED_OUT,
            Gio.FileMonitorEvent.RENAMED,
            Gio.FileMonitorEvent.ATTRIBUTE_CHANGED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
        ):
            if self._timer_id:
                GLib.source_remove(self._timer_id)
            self._timer_id = GLib.timeout_add(self._debounce_ms, self._emit)

    def _emit(self) -> bool:
        self._timer_id = 0
        self._on_changed(self._path)
        return False

    def cancel(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        if self._monitor is not None:
            self._monitor.cancel()
            self._monitor = None


@dataclass
class UndoEntry:
    """Opération annulable via Ctrl+Z."""

    kind: str  # "rename" | "move" | "mkdir"
    src: str
    dst: str
    label: str


class UndoStack:
    """Pile bornée des dernières actions réversibles."""

    def __init__(self, max_size: int = 30) -> None:
        self._stack: list[UndoEntry] = []
        self._max_size = max_size

    def push(self, entry: UndoEntry) -> None:
        self._stack.append(entry)
        if len(self._stack) > self._max_size:
            self._stack.pop(0)

    def pop(self) -> Optional[UndoEntry]:
        return self._stack.pop() if self._stack else None

    def peek(self) -> Optional[UndoEntry]:
        return self._stack[-1] if self._stack else None

    def can_undo(self) -> bool:
        return bool(self._stack)


def default_favorites() -> list[dict[str, str]]:
    """Retourne les favoris système par défaut."""
    home = str(Path.home())

    def xdg_or_fallback(user_dir_enum: GLib.UserDirectory, fallback_name: str) -> str:
        resolved = GLib.get_user_special_dir(user_dir_enum)
        if resolved and os.path.isdir(resolved):
            return resolved
        candidate = os.path.join(home, fallback_name)
        return candidate if os.path.isdir(candidate) else home

    return [
        {"kind": "local", "label": "Accueil", "icon": "user-home-symbolic", "path": home},
        {"kind": "local", "label": "Bureau", "icon": "user-desktop-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DESKTOP, "Desktop")},
        {"kind": "local", "label": "Documents", "icon": "folder-documents-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DOCUMENTS, "Documents")},
        {"kind": "local", "label": "Téléchargements", "icon": "folder-download-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_DOWNLOAD, "Downloads")},
        {"kind": "local", "label": "Images", "icon": "folder-pictures-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_PICTURES, "Pictures")},
        {"kind": "local", "label": "Système /", "icon": "drive-harddisk-symbolic", "path": "/"},
    ]


class FavoritesStore:
    """Stocke et persiste les favoris personnalisables de la barre latérale."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or FAVORITES_PATH
        self.items: list[dict[str, str]] = self.load()

    def load(self) -> list[dict[str, str]]:
        if self._path.is_file():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    valid = []
                    for d in data:
                        if not isinstance(d, dict) or "label" not in d or "path" not in d:
                            continue
                        entry: dict[str, str] = {
                            "kind": str(d.get("kind", "local")),
                            "label": str(d["label"]),
                            "icon": str(d.get("icon", "folder-symbolic")),
                            "path": str(d["path"]),
                        }
                        valid.append(entry)
                    if valid:
                        return valid
            except Exception:
                pass
        return default_favorites()

    def save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self.items, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def add(self, path: str, label: Optional[str] = None) -> bool:
        abs_path = os.path.abspath(path)
        if any(os.path.abspath(it["path"]) == abs_path for it in self.items if it.get("kind", "local") == "local"):
            return False
        name = label or Path(abs_path).name or abs_path
        self.items.append({"kind": "local", "label": name, "icon": "folder-symbolic", "path": abs_path})
        self.save()
        return True

    def remove(self, path: str) -> bool:
        abs_path = os.path.abspath(path)
        before = len(self.items)
        self.items = [it for it in self.items if os.path.abspath(it["path"]) != abs_path]
        if len(self.items) != before:
            self.save()
            return True
        return False

    def add_remote(self, uri: str, label: Optional[str] = None) -> bool:
        """Ajoute un favori réseau (sftp://, smb://) à la liste persistée."""
        uri = uri.rstrip("/")
        if any(it.get("path") == uri and it.get("kind") == "remote" for it in self.items):
            return False
        name = label or uri
        self.items.append({"kind": "remote", "label": name, "icon": "network-server-symbolic", "path": uri})
        self.save()
        return True

    def remove_remote(self, uri: str) -> bool:
        """Supprime un favori réseau de la liste persistée."""
        uri = uri.rstrip("/")
        before = len(self.items)
        self.items = [it for it in self.items if not (it.get("kind") == "remote" and it.get("path") == uri)]
        if len(self.items) != before:
            self.save()
            return True
        return False

    @property
    def local_items(self) -> list[dict[str, str]]:
        return [it for it in self.items if it.get("kind", "local") == "local"]

    @property
    def remote_items(self) -> list[dict[str, str]]:
        return [it for it in self.items if it.get("kind") == "remote"]
