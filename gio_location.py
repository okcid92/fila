"""
gio_location.py — Abstractions Gio.File / URI pour gérer uniformément
les chemins locaux (file://) et les emplacements distants (sftp://, smb://).
"""

from __future__ import annotations

import os
from typing import Optional
from urllib.parse import urlparse

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio

REMOTE_SCHEMES = ("sftp", "smb", "ftp", "ftps", "dav", "davs", "ssh")

# Emplacements calculés, sans dossier réel derrière : récents et éléments d'un tag
RECENTS_LOCATION = "recents://"
TAG_PREFIX = "tag://"


def is_virtual_location(location: str) -> bool:
    """True pour « Récents » et les listes par tag."""
    return location.startswith((RECENTS_LOCATION, TAG_PREFIX))


def location_title(location: str) -> str:
    """Nom court d'un emplacement, pour le titre de fenêtre et les onglets."""
    if location.startswith(RECENTS_LOCATION):
        return "Récents"
    if location.startswith(TAG_PREFIX):
        return location[len(TAG_PREFIX):]
    if is_remote_location(location):
        parsed = urlparse(location)
        return os.path.basename(parsed.path.rstrip("/")) or parsed.netloc
    return os.path.basename(location.rstrip("/")) or "/"


def is_uri(location: str) -> bool:
    """True si location possède un schéma d'URI (file://, sftp://, smb://, etc.)."""
    if not location or "://" not in location:
        return False
    parsed = urlparse(location)
    return bool(parsed.scheme)


def is_remote_location(location: str) -> bool:
    """True si location pointe vers un serveur distant (sftp://, smb://, etc.)."""
    if not is_uri(location):
        return False
    return urlparse(location).scheme.lower() in REMOTE_SCHEMES


def normalize_location(location: str) -> str:
    """Normalise un chemin local via abspath et préserve intactes les URI distantes."""
    if is_virtual_location(location):
        return location
    if is_remote_location(location):
        return location.rstrip("/") or location
    if is_uri(location):
        local = safe_local_path(location)
        if local is not None:
            return os.path.abspath(local)
        return location
    return os.path.abspath(os.path.expanduser(location))


def to_gfile(location: str) -> Gio.File:
    """Convertit un chemin local ou une URI en Gio.File."""
    if is_uri(location):
        return Gio.File.new_for_uri(location)
    return Gio.File.new_for_path(os.path.abspath(os.path.expanduser(location)))


def to_uri(location: str) -> str:
    """Normalise un chemin local ou une URI vers une URI canonique."""
    return to_gfile(location).get_uri()


def safe_local_path(location: str) -> Optional[str]:
    """Retourne le chemin local si disponible, sinon None (ex. URI distante non montée)."""
    return to_gfile(location).get_path()


def display_location(location: str) -> str:
    """Retourne un libellé lisible pour le fil d'Ariane / la barre d'état."""
    if is_remote_location(location):
        return location
    local = safe_local_path(location)
    return local if local is not None else location


def parent_location(location: str) -> str:
    """Retourne l'emplacement parent (local ou URI distante)."""
    if is_virtual_location(location):
        return location
    gf = to_gfile(location)
    parent = gf.get_parent()
    if parent is None:
        return gf.get_uri() if is_remote_location(location) else (gf.get_path() or "/")
    if is_remote_location(location):
        return parent.get_uri()
    return parent.get_path() or "/"


def join_location(base: str, child_name: str) -> str:
    """Joint un nom d'enfant à un emplacement local ou distant."""
    gf = to_gfile(base).get_child(child_name)
    if is_remote_location(base):
        return gf.get_uri()
    return gf.get_path() or gf.get_uri()


def split_breadcrumbs(location: str) -> list[tuple[str, str]]:
    """Retourne la liste (libellé, cible) pour construire le fil d'Ariane."""
    if is_virtual_location(location):
        return [(location_title(location), location)]
    if is_remote_location(location):
        parsed = urlparse(location)
        root_uri = f"{parsed.scheme}://{parsed.netloc}/"
        crumbs: list[tuple[str, str]] = [(f"{parsed.scheme}://{parsed.netloc}", root_uri)]
        parts = [p for p in parsed.path.split("/") if p]
        accum = root_uri.rstrip("/")
        for part in parts:
            accum = f"{accum}/{part}"
            crumbs.append((part, accum))
        return crumbs

    local = os.path.abspath(safe_local_path(location) or location)
    parts = local.strip(os.sep).split(os.sep) if local != os.sep else []
    crumbs = [("/", "/")]
    accum = ""
    for part in parts:
        if not part:
            continue
        accum = f"{accum}/{part}"
        crumbs.append((part, accum))
    return crumbs
