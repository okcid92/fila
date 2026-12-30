from pathlib import Path

from gi.repository import Gio

import trash_store
from file_manager_service import group_targets, resolve_target
from gio_location import RECENTS_LOCATION


def test_resolve_target_local(tmp_path: Path) -> None:
    folder = tmp_path / "mes docs"
    folder.mkdir()
    doc = folder / "é.txt"
    doc.touch()
    of = lambda p: Gio.File.new_for_path(str(p))
    assert resolve_target(of(folder)) == (str(folder), [])
    assert resolve_target(of(folder), reveal=True) == (str(tmp_path), [str(folder)])
    assert resolve_target(Gio.File.new_for_uri(doc.as_uri())) == (str(folder), [str(doc)])
    assert resolve_target(of(tmp_path / "absent")) is None
    assert resolve_target(of("/"), reveal=True) == ("/", [])


def test_resolve_target_special_locations() -> None:
    of = Gio.File.new_for_uri
    assert resolve_target(of("trash:///")) == (trash_store.files_dir(), [])
    assert resolve_target(of("recent:///")) == (RECENTS_LOCATION, [])
    assert resolve_target(of("sftp://exemple.invalid/x")) == ("sftp://exemple.invalid/x", [])
    assert resolve_target(of("https://exemple.invalid/")) is None


def test_group_targets_merges_same_folder() -> None:
    assert group_targets([("/a", ["/a/1"]), ("/b", []), ("/a", ["/a/2"])]) == [("/a", ["/a/1", "/a/2"]), ("/b", [])]
