"""Tests unitaires pour les opérations fichiers sécurisées (file_ops.py)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from file_ops import (
    _unique_destination,
    copy_item_sync,
    create_folder_sync,
    is_same_or_descendant,
    move_item_sync,
    paste_batch_sync,
    rename_item_sync,
    split_filename_stem_suffix,
)


def test_split_filename_stem_suffix() -> None:
    assert split_filename_stem_suffix("notes.txt") == ("notes", ".txt")
    assert split_filename_stem_suffix("archive.tar.gz") == ("archive", ".tar.gz")
    assert split_filename_stem_suffix(".bashrc") == (".bashrc", "")
    assert split_filename_stem_suffix("README") == ("README", "")


def test_unique_destination_handles_broken_symlinks_and_double_ext(tmp_path: Path) -> None:
    broken = tmp_path / "lien_casse"
    broken.symlink_to(tmp_path / "inexistant")
    assert _unique_destination(tmp_path, "lien_casse").name == "lien_casse (copie)"

    (tmp_path / "archive.tar.gz").write_text("x")
    assert _unique_destination(tmp_path, "archive.tar.gz").name == "archive (copie).tar.gz"

    (tmp_path / ".bashrc").write_text("y")
    assert _unique_destination(tmp_path, ".bashrc").name == ".bashrc (copie)"


def test_is_same_or_descendant(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    sibling = tmp_path / "sibling"
    child.mkdir(parents=True)
    sibling.mkdir()

    assert is_same_or_descendant(parent, parent)
    assert is_same_or_descendant(parent, child)
    assert not is_same_or_descendant(parent, sibling)
    assert not is_same_or_descendant(child, parent)


def test_copy_and_move_forbid_self_or_descendant(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / "a.txt").write_text("hello")

    with pytest.raises(ValueError):
        copy_item_sync(str(parent), str(parent))
    with pytest.raises(ValueError):
        copy_item_sync(str(parent), str(child))
    with pytest.raises(ValueError):
        move_item_sync(str(parent), str(parent))
    with pytest.raises(ValueError):
        move_item_sync(str(parent), str(child))


def test_copy_broken_symlink(tmp_path: Path) -> None:
    src = tmp_path / "broken_src"
    target = tmp_path / "missing_target"
    src.symlink_to(target)
    dst_dir = tmp_path / "dest"
    dst_dir.mkdir()

    copied = Path(copy_item_sync(str(src), str(dst_dir)))
    assert copied.is_symlink()
    assert os.readlink(copied) == str(target)


def test_rename_refuses_overwriting_broken_symlink(tmp_path: Path) -> None:
    src = tmp_path / "file.txt"
    src.write_text("data")
    broken_dst = tmp_path / "target_name"
    broken_dst.symlink_to(tmp_path / "nowhere")

    with pytest.raises(FileExistsError):
        rename_item_sync(str(src), "target_name")
    assert src.exists()
    assert broken_dst.is_symlink()


def test_paste_batch_cut_prevalidates_no_partial_move(tmp_path: Path) -> None:
    src1 = tmp_path / "f1.txt"
    src2 = tmp_path / "f2.txt"
    src1.write_text("1")
    src2.write_text("2")

    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "f2.txt").write_text("existing")

    result = paste_batch_sync("cut", [str(src1), str(src2)], str(dest))
    assert not result.succeeded
    assert len(result.failed) == 1
    assert src1.exists()  # f1 ne doit PAS avoir été déplacé
    assert (dest / "f2.txt").read_text() == "existing"


def test_create_folder_rejects_invalid_and_duplicate(tmp_path: Path) -> None:
    created = Path(create_folder_sync(str(tmp_path), "MonDossier"))
    assert created.is_dir()

    with pytest.raises(FileExistsError):
        create_folder_sync(str(tmp_path), "MonDossier")
    with pytest.raises(ValueError):
        create_folder_sync(str(tmp_path), "../escape")
    with pytest.raises(ValueError):
        create_folder_sync(str(tmp_path), "   ")
