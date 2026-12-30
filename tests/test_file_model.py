"""Tests unitaires pour FavoritesStore (favoris locaux et remotes réseau)."""

from __future__ import annotations

import json
from pathlib import Path

from file_model import FavoritesStore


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
