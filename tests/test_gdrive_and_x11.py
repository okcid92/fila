"""Tests unitaires pour gdrive_rclone.py et x11_window.py."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Pango", "1.0")
from gi.repository import Pango

import gdrive_rclone
from gdrive_rclone import (
    SETUP_GUIDE,
    drive_root_of,
    get_mountpoint,
    is_drive_root,
    is_fuse_available,
    is_mounted,
    mount_remote_sync,
    mounted_drives,
    unmount_remote_sync,
)
from file_model import DRIVE_ATTRS, ENUM_ATTRS, FileItem, attributes_for
from thumbnails import can_thumbnail
from x11_window import compute_spotlight_geometry


def _guide_text() -> str:
    return "\n".join(
        "\n".join((step.title, step.intro, *step.points, step.note, *(a.value for a in step.actions))) for step in SETUP_GUIDE
    )


def test_gdrive_guide_has_no_secrets() -> None:
    text = _guide_text()
    assert "rclone config" in text
    assert "GOCSPX-" not in text
    assert "apps.googleusercontent.com" not in text


def test_gdrive_guide_markup_and_actions_are_valid() -> None:
    for step in SETUP_GUIDE:
        for text in (step.intro, *step.points):
            Pango.parse_markup(text, -1, "\0")
        for action in step.actions:
            assert action.kind in ("url", "copy", "terminal")
            assert action.kind != "url" or action.value.startswith("https://")


def test_spotlight_geometry_centered_upper_third() -> None:
    x, y = compute_spotlight_geometry(1920, 1080, 640, 90)
    assert x == (1920 - 640) // 2
    assert 150 <= y <= 230


def test_gdrive_mountpoint_layout_and_never_in_repo() -> None:
    mp = get_mountpoint("gdrive")
    assert "fila" in mp
    assert "mounts" in mp
    # Le point de montage vit sous ~/.local/share, jamais dans le dépôt
    assert str(Path.home()) in mp


def test_gdrive_mount_state_helpers_on_unmounted_remote() -> None:
    # Aucun remote nommé ainsi n'a été monté dans ce processus de test
    assert is_mounted("remote_inexistant_pour_test") is False
    ok, _msg = unmount_remote_sync("remote_inexistant_pour_test")
    assert ok is True


def test_gdrive_fuse_availability_is_bool() -> None:
    assert isinstance(is_fuse_available(), bool)


def _fake_rclone(tmp_path: Path, monkeypatch, script: str) -> None:
    fake = tmp_path / "bin" / "rclone"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    monkeypatch.setattr(gdrive_rclone, "MOUNT_BASE", tmp_path / "mounts")
    monkeypatch.setattr(gdrive_rclone, "is_fuse_available", lambda: True)
    # Le faux montage est « actif » dès que rclone a créé ce témoin
    monkeypatch.setattr(gdrive_rclone.os.path, "ismount", lambda p: Path(f"{p}.ok").exists())


def test_gdrive_stays_mounted_after_rclone_parent_exits(tmp_path: Path, monkeypatch) -> None:
    _fake_rclone(tmp_path, monkeypatch, 'touch "$3.ok"')
    assert mount_remote_sync("gdrive") == (True, get_mountpoint("gdrive"))
    assert is_mounted("gdrive") is True


def test_gdrive_mount_failure_reports_rclone_error(tmp_path: Path, monkeypatch) -> None:
    _fake_rclone(tmp_path, monkeypatch, "echo 'daemon timed out' >&2; exit 1")
    ok, msg = mount_remote_sync("gdrive")
    assert ok is False
    assert "daemon timed out" in msg
    assert is_mounted("gdrive") is False


def test_drive_root_and_mounted_drives(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gdrive_rclone, "MOUNT_BASE", tmp_path / "mounts")
    assert mounted_drives() == []  # dossier absent
    root = get_mountpoint("gdrive")
    Path(root).mkdir(parents=True)
    assert is_drive_root(root)
    assert not is_drive_root(root + "/Photos")
    assert drive_root_of(root) == drive_root_of(root + "/Photos/2026") == root
    assert drive_root_of(str(tmp_path)) == ""
    assert mounted_drives() == []  # dossier présent mais non monté
    monkeypatch.setattr(gdrive_rclone.os.path, "ismount", lambda p: p == root)
    assert mounted_drives() == [root]


def test_drive_listing_never_reads_file_contents() -> None:
    root = get_mountpoint("gdrive")
    assert attributes_for(root) == attributes_for(root + "/Photos") == DRIVE_ATTRS
    assert attributes_for(str(Path.home())) == ENUM_ATTRS
    names = DRIVE_ATTRS.split(",")
    assert "standard::fast-content-type" in names
    assert "standard::content-type" not in names  # tous deux ouvrent chaque fichier
    assert "standard::icon" not in names


def test_drive_thumbnails_only_for_small_images_or_selected_file() -> None:
    root = get_mountpoint("gdrive")

    def item(folder: str, mime: str, size: int) -> FileItem:
        return FileItem(name="f", path=folder + "/f", size=size, mime_type=mime)

    assert can_thumbnail(item(root, "image/jpeg", 500_000), 128)
    assert not can_thumbnail(item(root, "image/jpeg", 8_000_000), 128)
    assert not can_thumbnail(item(root, "application/pdf", 1000), 128)
    assert can_thumbnail(item(root, "image/jpeg", 8_000_000), 1200)
    assert can_thumbnail(item("/tmp", "image/jpeg", 8_000_000), 128)
