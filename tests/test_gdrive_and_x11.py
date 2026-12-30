"""Tests unitaires pour gdrive_rclone.py et x11_window.py."""

from __future__ import annotations

from gdrive_rclone import setup_instructions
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
