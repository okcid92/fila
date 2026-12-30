"""
file_model.py — Modèle de données GObject, énumération Gio asynchrone,
surveillance Gio.FileMonitor, cache de favoris et pile d'annulation (Undo).
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, GObject

from app_paths import CONFIG_DIR
from file_tags import TAG_ORDER, parse_tags, unescape_gio
from gdrive_rclone import drive_root_of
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
        "time::created",
        "xattr::xdg.tags",
        "unix::mode",
    ]
)

# Sur Google Drive, deviner le type d'après le contenu télécharge le début de chaque
# fichier (plusieurs secondes par dossier) : le type vient alors du nom seul.
DRIVE_ATTRS = ENUM_ATTRS.replace("standard::content-type,standard::icon", "standard::fast-content-type")


def attributes_for(location: str) -> str:
    return DRIVE_ATTRS if drive_root_of(location) else ENUM_ATTRS


FAVORITES_PATH = CONFIG_DIR / "favorites.json"


class FileItem(GObject.Object):
    """Élément de fichier/dossier compatible Gio.ListStore / Gtk.ListView / Gtk.ColumnView."""

    __gtype_name__ = "FilaFileItem"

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
        created: float = 0.0,
        tags: Optional[list[str]] = None,
    ) -> None:
        super().__init__()
        self.created = created
        self.tags = tags or []
        # Groupe d'affichage, renseigné par arrange_items()
        self.group = ""
        self.group_rank = 0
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


# Icônes de dossier façon macOS fournies par l'application (dossier `icons/`)
_FOLDER_ICONS: dict[str, str] = {}


def folder_icon_name(path: str) -> str:
    """Icône de dossier adaptée aux dossiers utilisateur (Documents, Images…)."""
    if not _FOLDER_ICONS:
        _FOLDER_ICONS[str(Path.home())] = "kms-folder-home"
        for enum, name in (
            (GLib.UserDirectory.DIRECTORY_DESKTOP, "desktop"),
            (GLib.UserDirectory.DIRECTORY_DOCUMENTS, "documents"),
            (GLib.UserDirectory.DIRECTORY_DOWNLOAD, "downloads"),
            (GLib.UserDirectory.DIRECTORY_MUSIC, "music"),
            (GLib.UserDirectory.DIRECTORY_PICTURES, "pictures"),
            (GLib.UserDirectory.DIRECTORY_VIDEOS, "videos"),
        ):
            special = GLib.get_user_special_dir(enum)
            if special:
                _FOLDER_ICONS.setdefault(special, f"kms-folder-{name}")
    return _FOLDER_ICONS.get(path, "kms-folder")


def _info_to_file_item(parent_location: str, info: Gio.FileInfo, location: Optional[str] = None) -> FileItem:
    name = info.get_name() or info.get_display_name() or ""
    full_location = location or join_location(parent_location, name)
    ftype = info.get_file_type()
    is_dir = ftype == Gio.FileType.DIRECTORY
    is_symlink = bool(info.get_is_symlink())
    is_hidden = bool(info.get_is_hidden()) or name.startswith(".")
    size = int(info.get_size()) if not is_dir else 0
    mtime = float(info.get_attribute_uint64("time::modified"))
    mode = int(info.get_attribute_uint32("unix::mode")) if info.has_attribute("unix::mode") else (
        (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
    )
    ctype = info.get_attribute_string("standard::content-type") or info.get_attribute_string("standard::fast-content-type")
    mime_type = "inode/directory" if is_dir else (ctype or "application/octet-stream")
    if is_dir:
        icon = Gio.ThemedIcon.new(folder_icon_name(full_location))
    else:
        icon = info.get_attribute_object("standard::icon") or Gio.content_type_get_icon(mime_type)
    raw_tags = info.get_attribute_as_string("xattr::xdg.tags")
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
        created=float(info.get_attribute_uint64("time::created")),
        tags=parse_tags(unescape_gio(raw_tags)) if raw_tags else [],
    )


def items_from_paths_sync(paths: list[str]) -> list[FileItem]:
    """Construit les éléments de chemins épars (recherche, récents, tags)."""
    items: list[FileItem] = []
    for path in paths:
        try:
            info = to_gfile(path).query_info(attributes_for(path), Gio.FileQueryInfoFlags.NONE, None)
        except GLib.Error:
            continue
        items.append(_info_to_file_item("", info, location=path))
    return items


# ---------------------------------------------------------------------------
# Type, tri et groupement
# ---------------------------------------------------------------------------

_KIND_BY_MIME = {
    "application/pdf": "Document PDF",
    "text/plain": "Texte brut",
    "text/csv": "Feuille CSV",
    "application/x-shellscript": "Script shell",
}
_ARCHIVE_HINTS = ("zip", "tar", "compressed", "7z", "rar", "gzip", "bzip", "xz")


def kind_of(item: FileItem) -> str:
    """Catégorie large : sert au groupement et au filtre de recherche."""
    mime = item.mime_type
    if item.is_dir:
        return "Dossiers"
    if mime.startswith("image/"):
        return "Images"
    if mime.startswith("audio/"):
        return "Musique"
    if mime.startswith("video/"):
        return "Vidéos"
    if mime == "application/pdf":
        return "Documents PDF"
    if any(h in mime for h in _ARCHIVE_HINTS):
        return "Archives"
    if mime.startswith("text/") or any(h in mime for h in ("document", "msword", "sheet", "presentation", "json", "xml")):
        return "Documents"
    return "Autres"


def kind_label(item: FileItem) -> str:
    """Type lisible d'un élément précis (colonne « Type », fenêtre d'infos)."""
    if item.is_dir:
        return "Dossier"
    return _KIND_BY_MIME.get(item.mime_type) or Gio.content_type_get_description(item.mime_type)


KIND_ORDER = ("Dossiers", "Documents", "Documents PDF", "Images", "Musique", "Vidéos", "Archives", "Autres")
_DATE_GROUPS = ((1, "Aujourd'hui"), (2, "Hier"), (7, "7 derniers jours"), (30, "30 derniers jours"), (365, "12 derniers mois"))
_SIZE_GROUPS = ((1024**3, "Plus de 1 Go"), (100 * 1024**2, "100 Mo à 1 Go"), (1024**2, "1 à 100 Mo"), (0, "Moins de 1 Mo"))


def _group_of(item: FileItem, group_by: str, today_end: float) -> tuple[int, str]:
    if group_by == "kind":
        kind = kind_of(item)
        return KIND_ORDER.index(kind), kind
    if group_by == "mtime":
        days = (today_end - item.mtime) / 86400
        for rank, (limit, label) in enumerate(_DATE_GROUPS):
            if days <= limit:
                return rank, label
        return len(_DATE_GROUPS), "Plus ancien"
    if group_by == "size":
        if item.is_dir:
            return len(_SIZE_GROUPS), "Dossiers"
        for rank, (limit, label) in enumerate(_SIZE_GROUPS):
            if item.size >= limit:
                return rank, label
    if group_by == "tags":
        if not item.tags:
            return 10_000, "Sans tag"
        return TAG_ORDER.get(item.tags[0], 1000), item.tags[0]
    return 0, ""


def natural_key(name: str) -> list[tuple[int, int, str]]:
    """Clé de tri naturelle : « Photo 2 » avant « Photo 10 »."""
    return [(0, int(p), "") if p.isdecimal() else (1, 0, p) for p in re.split(r"(\d+)", name.casefold()) if p]


def arrange_items(
    items: list[FileItem],
    sort_by: str = "name",
    descending: bool = False,
    folders_first: bool = True,
    group_by: str = "none",
    now: Optional[float] = None,
) -> list[FileItem]:
    """Trie et groupe les éléments, et renseigne `item.group`."""
    keys: dict[str, Callable[[FileItem], object]] = {
        "name": lambda it: 0,
        "kind": lambda it: kind_label(it).casefold(),
        "mtime": lambda it: -it.mtime,
        "created": lambda it: -it.created,
        "size": lambda it: -it.size,
        "tags": lambda it: TAG_ORDER.get(it.tags[0], 1000) if it.tags else 10_000,
    }
    out = sorted(items, key=lambda it: natural_key(it.name))
    if sort_by == "name":
        out.sort(key=lambda it: natural_key(it.name), reverse=descending)
    else:
        out.sort(key=keys[sort_by], reverse=descending)  # type: ignore[arg-type]
    if folders_first:
        out.sort(key=lambda it: not it.is_dir)
    lt = time.localtime(now if now is not None else time.time())
    today_end = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, 0, 0, 0, 0, 0, -1))
    ranks = {id(it): _group_of(it, group_by, today_end) for it in out}
    for it in out:
        it.group_rank, it.group = ranks[id(it)]
    if group_by != "none":
        out.sort(key=lambda it: ranks[id(it)])
    return out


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
        attributes_for(dir_path),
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

    kind: str  # "rename" | "move" | "create" | "trash" | "batch-rename"
    src: str
    dst: str
    label: str
    pairs: list[tuple[str, str]] = field(default_factory=list)  # lots : (ancien, nouveau)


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
        {"kind": "local", "label": "Musique", "icon": "folder-music-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_MUSIC, "Music")},
        {"kind": "local", "label": "Vidéos", "icon": "folder-videos-symbolic", "path": xdg_or_fallback(GLib.UserDirectory.DIRECTORY_VIDEOS, "Videos")},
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
