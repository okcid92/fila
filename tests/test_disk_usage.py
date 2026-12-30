import os
from pathlib import Path

import pytest

from disk_usage import ScanCancelled, children_sync, find_duplicates_sync, removable, scan_usage_sync, wasted


def test_usage_counts_subfolders_and_hard_links_once(tmp_path: Path) -> None:
    (tmp_path / "a/b").mkdir(parents=True)
    (tmp_path / "a/b/gros").write_bytes(os.urandom(200_000))
    os.link(tmp_path / "a/b/gros", tmp_path / "a/lien")
    (tmp_path / "petit").write_bytes(b"x" * 5000)
    (tmp_path / "boucle").symlink_to(tmp_path)
    totals = scan_usage_sync(str(tmp_path))
    assert 200_000 <= totals[str(tmp_path / "a")] < 300_000
    assert totals[str(tmp_path)] >= totals[str(tmp_path / "a")] + 5000
    children = children_sync(str(tmp_path), totals)
    assert [c.name for c in children][:2] == ["a", "petit"]
    assert children[0].is_dir and children[0].size == totals[str(tmp_path / "a")]


def test_scan_can_be_cancelled(tmp_path: Path) -> None:
    for scan in (scan_usage_sync, find_duplicates_sync):
        with pytest.raises(ScanCancelled):
            scan(str(tmp_path), cancelled=lambda: True)


def test_duplicates_compare_whole_content(tmp_path: Path) -> None:
    data = bytearray(os.urandom(400_000))
    (tmp_path / "original").write_bytes(data)
    os.utime(tmp_path / "original", (1, 1))
    (tmp_path / "copie").write_bytes(data)
    data[200_000] ^= 1  # même taille, même début, même fin
    (tmp_path / "presque").write_bytes(data)
    os.link(tmp_path / "original", tmp_path / "lien-physique")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/copie").write_bytes((tmp_path / "original").read_bytes())
    (tmp_path / ".cachee").write_bytes((tmp_path / "original").read_bytes())
    groups = find_duplicates_sync(str(tmp_path), min_size=1000)
    assert len(groups) == 1 and len(groups[0]) == 2 and wasted(groups[0]) == 400_000
    assert os.path.basename(groups[0][1].path) == "copie"
    assert find_duplicates_sync(str(tmp_path)) == []  # sous la taille minimale


def test_last_or_modified_copy_is_never_removable(tmp_path: Path) -> None:
    for name in ("a", "b", "c"):
        (tmp_path / name).write_bytes(b"z" * 2000)
    group = find_duplicates_sync(str(tmp_path), min_size=1000)[0]
    a, b, c = (str(tmp_path / n) for n in "abc")
    assert removable(group, {a, b, c}) == []
    assert sorted(removable(group, {b, c})) == [b, c]
    (tmp_path / "c").write_bytes(b"modifie")
    assert removable(group, {b, c}) == [b]
    os.unlink(a)
    assert removable(group, {b}) == []  # il ne resterait aucune copie intacte
