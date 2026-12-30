"""Tests unitaires pour gdrive_rclone.py et x11_window.py."""

from __future__ import annotations

from pathlib import Path

from gdrive_rclone import (
    get_mountpoint,
    is_fuse_available,
    is_mounted,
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
    assert 200 <= y <= 360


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
