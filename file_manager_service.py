"""
file_manager_service.py — Fila comme gestionnaire de fichiers du bureau.

`resolve_target` traduit ce que les autres applications demandent d'ouvrir, et
`FileManagerService` publie org.freedesktop.FileManager1 (« Afficher dans le dossier »
des navigateurs, par exemple).
"""

from __future__ import annotations

import os
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib

import trash_store
from gio_location import RECENTS_LOCATION, is_remote_location

BUS_NAME = "org.freedesktop.FileManager1"
OBJECT_PATH = "/org/freedesktop/FileManager1"
INTERFACE = """
<node><interface name="org.freedesktop.FileManager1">
  <method name="ShowFolders"><arg type="as" direction="in"/><arg type="s" direction="in"/></method>
  <method name="ShowItems"><arg type="as" direction="in"/><arg type="s" direction="in"/></method>
  <method name="ShowItemProperties"><arg type="as" direction="in"/><arg type="s" direction="in"/></method>
</interface></node>
"""


def resolve_target(gfile: Gio.File, reveal: bool = False) -> Optional[tuple[str, list[str]]]:
    """Traduit un fichier demandé en (dossier à afficher, éléments à sélectionner).

    Un fichier, ou tout élément si `reveal`, est montré dans son dossier parent.
    Renvoie None si l'élément n'existe pas ou n'est pas pris en charge.
    """
    uri = gfile.get_uri()
    scheme = gfile.get_uri_scheme()
    if scheme == "trash":
        return trash_store.files_dir(), []
    if scheme == "recent":
        return RECENTS_LOCATION, []
    path = gfile.get_path()
    if path is None or is_remote_location(uri):
        return (uri, []) if is_remote_location(uri) else None
    if not os.path.lexists(path):
        return None
    if os.path.isdir(path) and not (reveal and path != "/"):
        return path, []
    return os.path.dirname(path), [path]


def group_targets(targets: list[tuple[str, list[str]]]) -> list[tuple[str, list[str]]]:
    """Regroupe les éléments d'un même dossier, pour n'ouvrir qu'un onglet par dossier."""
    grouped: dict[str, list[str]] = {}
    for folder, selection in targets:
        grouped.setdefault(folder, []).extend(selection)
    return list(grouped.items())


class FileManagerService:
    """Publie org.freedesktop.FileManager1 sur le bus de session."""

    def __init__(self, on_method: Callable[[str, list[str]], None]) -> None:
        self._on_method = on_method
        self._owner_id = 0

    def start(self) -> None:
        if not self._owner_id:
            self._owner_id = Gio.bus_own_name(
                Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE, self._on_bus, None, None,
            )

    def _on_bus(self, connection: Gio.DBusConnection, _name: str) -> None:
        info = Gio.DBusNodeInfo.new_for_xml(INTERFACE).interfaces[0]
        connection.register_object(OBJECT_PATH, info, self._on_call, None, None)

    def _on_call(self, _conn, _sender, _path, _iface, method: str, params: GLib.Variant, invocation) -> None:
        uris, _startup_id = params.unpack()
        invocation.return_value(None)
        self._on_method(method, uris)
