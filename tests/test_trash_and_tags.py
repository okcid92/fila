"""Corbeille, tags et réglages."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import trash_store
from app_settings import DEFAULTS, AppSettings
from file_tags import TagIndex, get_tags, parse_tags, set_tags, toggle_tag_on_paths, unescape_gio


@pytest.fixture
def trash(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(trash_store, "TRASH_ROOT", tmp_path / "Trash")
    trash_store.ensure_dirs()
    return tmp_path / "Trash"


def _trash(root: Path, name: str, original: Path, date: str = "2026-01-01T00:00:00") -> str:
    (root / "files" / name).write_text(name, encoding="utf-8")
    quoted = str(original).replace(" ", "%20").replace("é", "%C3%A9")
    (root / "info" / f"{name}.trashinfo").write_text(f"[Trash Info]\nPath={quoted}\nDeletionDate={date}\n", encoding="utf-8")
    return str(root / "files" / name)


def test_restore_latest_and_never_overwrite(trash: Path, tmp_path: Path) -> None:
    original = tmp_path / "dossier supprimé" / "a.txt"
    old = _trash(trash, "a.txt", original)
    new = _trash(trash, "a.2.txt", original, "2026-02-01T00:00:00")
    assert trash_store.find_by_original(str(original)) == new
    assert trash_store.restore_sync(new) == str(original)
    assert original.read_text() == "a.2.txt"
    with pytest.raises(FileExistsError):
        trash_store.restore_sync(old)
    assert os.path.exists(old)


def test_permanent_delete_is_confined_to_trash(trash: Path, tmp_path: Path) -> None:
    outside = tmp_path / "important"
    outside.mkdir()
    (outside / "f").write_text("x", encoding="utf-8")
    for path in (str(outside), str(trash / "files"), str(trash / "files" / ".." / ".." / "important")):
        with pytest.raises(ValueError):
            trash_store.delete_sync(path)
    (trash / "files" / "lien").symlink_to(outside)
    _trash(trash, "b", tmp_path / "b")
    assert trash_store.empty_sync() == (2, [])
    assert (outside / "f").exists()  # le lien est supprimé, pas sa cible
    assert not list((trash / "info").iterdir())


def test_tags_follow_renames_and_toggle(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.touch()
    b.touch()
    try:
        set_tags(str(a), ["Rouge"])
    except OSError:
        pytest.skip("attributs étendus indisponibles")
    assert toggle_tag_on_paths([str(a), str(b)], "Rouge") is True  # sélection mixte : ajouter
    assert get_tags(str(b)) == ["Rouge"]
    a.rename(tmp_path / "c")
    assert get_tags(str(tmp_path / "c")) == ["Rouge"]
    index = TagIndex(tmp_path / "tags.json")
    index.add([str(a), str(b), str(tmp_path / "c")])
    assert TagIndex(tmp_path / "tags.json").paths_for("Rouge") == [str(b), str(tmp_path / "c")]
    assert toggle_tag_on_paths([str(b)], "Rouge") is False
    assert get_tags(str(b)) == []


def test_tag_parsing() -> None:
    assert parse_tags("Rouge, Bleu,,Rouge") == ["Rouge", "Bleu"]
    assert unescape_gio(r"\xc3\xa9t\xc3\xa9") == "été"


def test_settings_validate_and_survive_bad_file(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text('{"accent": "fluo", "icon_size": 96, "show_hidden": 1, "inconnu": 2}', encoding="utf-8")
    settings = AppSettings(path)
    assert settings["accent"] == DEFAULTS["accent"]
    assert settings["show_hidden"] is False
    assert settings["icon_size"] == 96
    seen: list[tuple] = []
    settings.connect(lambda k, v: seen.append((k, v)))
    settings.set("accent", "pink")
    settings.set("accent", "pink")
    assert seen == [("accent", "pink")]
    assert AppSettings(path)["accent"] == "pink"
    with pytest.raises(ValueError):
        settings.set("icon_size", 5000)
    path.write_text("pas du json", encoding="utf-8")
    assert AppSettings(path)["accent"] == DEFAULTS["accent"]
