"""Tests unitaires pour gdrive_rclone.py et x11_window.py."""

from __future__ import annotations

from pathlib import Path

import gdrive_rclone
from gdrive_rclone import (
    get_mountpoint,
    is_fuse_available,
    is_mounted,
    mount_remote_sync,
    setup_instructions,
    unmount_remote_sync,
)
from x11_window import compute_spotlight_geometry


def test_gdrive_setup_instructions_have_no_secrets() -> None:
    text = setup_instructions()
    assert "rclone config" in text
    assert "OAuth" in text
    assert "GOCSPX-" not in text
    assert "apps.googleusercontent.com" not in text


def test_spotlight_geometry_centered_upper_third() -> None:
    x, y = compute_spotlight_geometry(1920, 1080, 640, 90)
    assert x == (1920 - 640) // 2
    assert 150 <= y <= 230


def test_gdrive_mountpoint_layout_and_never_in_repo() -> None:
    mp = get_mountpoint("gdrive")
    assert "kali-macos-suite" in mp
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
