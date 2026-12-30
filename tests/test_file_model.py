"""Tests unitaires pour FavoritesStore (favoris locaux et remotes réseau)."""

from __future__ import annotations

import json
from pathlib import Path

from file_model import FavoritesStore, FileItem, arrange_items


def test_legacy_json_is_migrated_with_kind(tmp_path: Path) -> None:
    # Format ancien (sans champ "kind") : doit être chargé comme favoris locaux
    legacy = [{"label": "Perso", "icon": "folder-symbolic", "path": "/tmp"}]
    store_file = tmp_path / "favorites.json"
    store_file.write_text(json.dumps(legacy), encoding="utf-8")

    store = FavoritesStore(path=store_file)
    assert store.local_items[0]["label"] == "Perso"
    assert store.local_items[0]["kind"] == "local"
    assert store.remote_items == []


def test_remote_favorites_are_isolated_and_persisted(tmp_path: Path) -> None:
    store_file = tmp_path / "favorites.json"
    store = FavoritesStore(path=store_file)

    assert store.add_remote("sftp://user@host/partage") is True
    # Doublon refusé (URI normalisée sans slash final)
    assert store.add_remote("sftp://user@host/partage/") is False
    assert len(store.remote_items) == 1
    assert store.remote_items[0]["kind"] == "remote"
    assert store.remote_items[0]["path"] == "sftp://user@host/partage"

    # Les favoris locaux ne sont pas impactés
    local_before = [it["path"] for it in store.local_items]
    store.remove_remote("sftp://user@host/partage/")
    assert store.remote_items == []
    assert [it["path"] for it in store.local_items] == local_before

    # La persistance conserve les deux sections
    store.add_remote("smb://serveur/partage", "NAS")
    reloaded = FavoritesStore(path=store_file)
    assert [it["path"] for it in reloaded.remote_items] == ["smb://serveur/partage"]
    assert reloaded.remote_items[0]["label"] == "NAS"
    assert reloaded.local_items  # les favoris par défaut existent toujours


def _item(name: str, **kw: object) -> FileItem:
    return FileItem(name=name, path=f"/x/{name}", **kw)


def test_arrange_sorts_naturally_and_groups() -> None:
    now = 1_800_000_000.0
    items = [
        _item("Photo 10.png", mime_type="image/png", size=5, mtime=now - 40 * 86400),
        _item("Photo 2.png", mime_type="image/png", size=9, mtime=now),
        _item("zeta", is_dir=True, mtime=now),
        _item("note.txt", mime_type="text/plain", size=1, mtime=now, tags=["Vert"]),
    ]
    names = lambda **kw: [it.name for it in arrange_items(items, now=now, **kw)]
    assert names() == ["zeta", "note.txt", "Photo 2.png", "Photo 10.png"]
    assert names(folders_first=False) == ["note.txt", "Photo 2.png", "Photo 10.png", "zeta"]
    assert names(descending=True, folders_first=False)[0] == "zeta"
    assert names(sort_by="size")[1:] == ["Photo 2.png", "Photo 10.png", "note.txt"]
    assert names(sort_by="tags", folders_first=False)[0] == "note.txt"
    grouped = arrange_items(items, group_by="mtime", now=now)
    assert grouped[0].group == "Aujourd'hui"
    assert (grouped[-1].name, grouped[-1].group) == ("Photo 10.png", "12 derniers mois")
