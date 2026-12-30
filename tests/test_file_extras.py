"""Archives, alias, renommage par lot, permissions et recherche (file_extras.py)."""

from __future__ import annotations

import io
import os
import tarfile
import zipfile
from pathlib import Path

import pytest

from file_extras import (
    access_of,
    batch_rename_sync,
    compress_sync,
    compute_batch_names,
    extract_sync,
    folder_size_sync,
    make_alias_sync,
    mode_with_access,
    search_sync,
)


def test_zip_roundtrip_keeps_links_and_exec_bit(tmp_path: Path) -> None:
    src = tmp_path / "projet"
    (src / "sous").mkdir(parents=True)
    (src / "run.sh").write_text("echo", encoding="utf-8")
    (src / "run.sh").chmod(0o755)
    (src / "lien").symlink_to("run.sh")
    archive = compress_sync([str(src)], str(tmp_path))
    assert archive.endswith("projet.zip")
    out = Path(extract_sync(archive, str(tmp_path)))
    assert out.name == "projet (copie)"  # l'original n'est pas écrasé
    assert os.readlink(out / "lien") == "run.sh"
    assert os.access(out / "run.sh", os.X_OK)
    assert (out / "sous").is_dir()


def test_extract_cannot_escape_destination(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    evil = dest / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../hors.txt", "x")
        link = zipfile.ZipInfo("lien")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        zf.writestr(link, "../../..")
        zf.writestr("ok.txt", "x")
    out = Path(extract_sync(str(evil), str(dest)))
    assert not (tmp_path / "hors.txt").exists()
    assert not (tmp_path.parent / "hors.txt").exists()
    assert not os.path.lexists(out / "lien")

    bad = dest / "evil.tar"
    with tarfile.open(bad, "w") as tf:
        info = tarfile.TarInfo("../hors.txt")
        info.size = 1
        tf.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(tarfile.TarError):
        extract_sync(str(bad), str(dest))
    assert not (tmp_path / "hors.txt").exists()
    assert not [p for p in dest.iterdir() if p.name.startswith(".extraction")]


def test_alias_is_never_overwriting(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    first, second = make_alias_sync(str(f)), make_alias_sync(str(f))
    assert Path(first).name == "a alias.txt"
    assert first != second
    assert os.path.realpath(second) == str(f)


def test_compute_batch_names_keeps_extensions() -> None:
    names = ["IMG 1.png", "IMG 2.tar.gz"]
    assert compute_batch_names(names, "replace", "IMG", "Photo") == ["Photo 1.png", "Photo 2.tar.gz"]
    assert compute_batch_names(names, "add", "x-", position="before") == ["x-IMG 1.png", "x-IMG 2.tar.gz"]
    assert compute_batch_names(names, "format", "Été", start=5) == ["Été 5.png", "Été 6.tar.gz"]


def test_batch_rename_can_swap_but_not_overwrite(tmp_path: Path) -> None:
    a, b, c = (tmp_path / n for n in "abc")
    for f in (a, b, c):
        f.write_text(f.name, encoding="utf-8")
    batch_rename_sync([(str(a), str(b)), (str(b), str(a))])
    assert (a.read_text(), b.read_text()) == ("b", "a")
    with pytest.raises(FileExistsError):
        batch_rename_sync([(str(a), str(tmp_path / "z")), (str(b), str(c))])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b", "c"]
    with pytest.raises(ValueError):
        batch_rename_sync([(str(a), str(tmp_path / "z")), (str(b), str(tmp_path / "z"))])


def test_permissions_keep_exec_bit() -> None:
    assert access_of(0o640, "group") == "read"
    assert mode_with_access(0o755, "other", "none", is_dir=False) == 0o750
    assert mode_with_access(0o755, "group", "write", is_dir=False) == 0o775
    assert mode_with_access(0o700, "group", "read", is_dir=True) == 0o750
    assert mode_with_access(0o600, "other", "read", is_dir=False) == 0o604


def test_search_and_folder_size(tmp_path: Path) -> None:
    (tmp_path / "x" / "y").mkdir(parents=True)
    (tmp_path / "x" / "y" / "Rapport Final.txt").write_text("1234", encoding="utf-8")
    (tmp_path / "rapport.txt").write_text("12", encoding="utf-8")
    (tmp_path / ".rapport").write_text("", encoding="utf-8")
    (tmp_path / "boucle").symlink_to(tmp_path)
    assert [Path(p).name for p in search_sync(str(tmp_path), "rapport")] == ["rapport.txt", "Rapport Final.txt"]
    assert len(search_sync(str(tmp_path), "final rapport")) == 1
    assert len(search_sync(str(tmp_path), "rapport", show_hidden=True)) == 3
    assert folder_size_sync(str(tmp_path / "x")) == (4, 2)
