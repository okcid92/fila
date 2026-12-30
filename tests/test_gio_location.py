"""Tests unitaires pour gio_location.py et network_gvfs.normalize_network_uri."""

from __future__ import annotations

from gio_location import (
    is_remote_location,
    is_uri,
    join_location,
    normalize_location,
    parent_location,
    split_breadcrumbs,
    to_uri,
)
from network_gvfs import normalize_network_uri


def test_uri_classification() -> None:
    assert is_uri("sftp://user@host/home")
    assert is_remote_location("sftp://user@host/home")
    assert is_remote_location("smb://server/share")
    assert not is_remote_location("file:///tmp")
    assert not is_remote_location("/tmp")
    assert to_uri("/tmp").startswith("file://")


def test_join_and_parent_remote_and_local() -> None:
    assert join_location("/tmp", "a.txt") == "/tmp/a.txt"
    assert parent_location("/tmp/a.txt") == "/tmp"
    assert join_location("sftp://user@host/home", "docs") == "sftp://user@host/home/docs"
    assert parent_location("sftp://user@host/home/docs") == "sftp://user@host/home"


def test_split_breadcrumbs() -> None:
    assert split_breadcrumbs("/home/okcid/docs") == [
        ("/", "/"),
        ("home", "/home"),
        ("okcid", "/home/okcid"),
        ("docs", "/home/okcid/docs"),
    ]
    assert split_breadcrumbs("sftp://user@host/var/log") == [
        ("sftp://user@host", "sftp://user@host/"),
        ("var", "sftp://user@host/var"),
        ("log", "sftp://user@host/var/log"),
    ]


def test_normalize_network_uri() -> None:
    uri, err = normalize_network_uri("sftp://kali@10.0.0.2/home")
    assert uri == "sftp://kali@10.0.0.2/home" and err == ""
    uri, err = normalize_network_uri("http://example.com")
    assert uri is None and "sftp://" in err
    uri, err = normalize_network_uri("sftp://")
    assert uri is None and err != ""


def test_normalize_location_preserves_remote_uris() -> None:
    assert normalize_location("sftp://user@host/home/docs/") == "sftp://user@host/home/docs"
    assert normalize_location("smb://server/share") == "smb://server/share"
    assert normalize_location("/tmp/./") == "/tmp"


def test_virtual_locations_are_left_untouched() -> None:
    from gio_location import is_virtual_location, location_title

    assert is_virtual_location("tag://Rouge") and not is_virtual_location("sftp://h/a")
    assert normalize_location("tag://Rouge") == "tag://Rouge"
    assert split_breadcrumbs("recents://") == [("Récents", "recents://")]
    assert parent_location("tag://Rouge") == "tag://Rouge"
    assert location_title("sftp://u@h/dossier/sous") == "sous"
