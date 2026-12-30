"""
app_paths.py — Dossiers de Fila (réglages, données) et reprise de ceux de l'ancien nom.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

CONFIG_DIR = Path.home() / ".config" / "fila"
DATA_DIR = Path.home() / ".local" / "share" / "fila"
LEGACY_CONFIG_DIR = Path.home() / ".config" / "kali-macos-suite"


def migrate_config(old: Optional[Path] = None, new: Optional[Path] = None) -> bool:
    """Renomme le dossier de réglages de « Kali macOS Suite », sans rien écraser."""
    old, new = old or LEGACY_CONFIG_DIR, new or CONFIG_DIR
    if new.exists() or old.is_symlink() or not old.is_dir():
        return False
    try:
        old.rename(new)
    except OSError:
        return False
    return True
