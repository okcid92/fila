"""
gdrive_rclone.py — Intégration Google Drive via rclone.

Principes de sécurité :
- Aucun client ID ni secret OAuth n'est stocké dans le dépôt.
- L'utilisateur configure son propre client ID OAuth via `rclone config`.
- Gestion propre du mode hors-ligne (timeout, absence de réseau, rclone absent).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib


@dataclass
class RcloneStatus:
    installed: bool
    remotes: list[str]
    offline: bool = False
    error: str = ""


def is_rclone_installed() -> bool:
    return shutil.which("rclone") is not None


def list_drive_remotes_sync(timeout: float = 4.0) -> RcloneStatus:
    """Liste les remotes rclone de type `drive` configurés par l'utilisateur."""
    if not is_rclone_installed():
        return RcloneStatus(
            installed=False,
            remotes=[],
            error="rclone n'est pas installé. Installez-le avec : sudo apt install rclone",
        )
    try:
        proc = subprocess.run(
            ["rclone", "listremotes", "--long"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return RcloneStatus(
                installed=True,
                remotes=[],
                error=(proc.stderr or "Impossible de lire la configuration rclone.").strip(),
            )
        drive_remotes: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].lower() == "drive":
                drive_remotes.append(parts[0].rstrip(":"))
        return RcloneStatus(installed=True, remotes=drive_remotes)
    except subprocess.TimeoutExpired:
        return RcloneStatus(installed=True, remotes=[], offline=True, error="Délai dépassé (hors-ligne ?).")
    except Exception as exc:
        return RcloneStatus(installed=True, remotes=[], error=f"Erreur rclone : {exc}")


def lsjson_remote_sync(remote: str, subpath: str = "", timeout: float = 10.0) -> tuple[list[dict], bool, str]:
    """Liste le contenu d'un remote Google Drive via `rclone lsjson`."""
    if not is_rclone_installed():
        return [], False, "rclone n'est pas installé."
    target = f"{remote}:{subpath.strip('/')}" if subpath.strip("/") else f"{remote}:"
    try:
        proc = subprocess.run(
            ["rclone", "lsjson", target, "--fast-list"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            err = (proc.stderr or "Erreur Google Drive.").strip()
            low = err.lower()
            is_offline = any(
                tok in low
                for tok in ("no such host", "network is unreachable", "dial tcp", "connection refused", "timeout", "i/o timeout")
            )
            return [], is_offline, (
                "Mode hors-ligne : impossible de joindre Google Drive." if is_offline else err
            )
        data = json.loads(proc.stdout or "[]")
        return data if isinstance(data, list) else [], False, ""
    except subprocess.TimeoutExpired:
        return [], True, "Mode hors-ligne : délai dépassé lors de l'accès à Google Drive."
    except Exception as exc:
        return [], False, f"Erreur rclone : {exc}"


def list_drive_remotes_async(on_done: Callable[[RcloneStatus], None]) -> None:
    def worker() -> None:
        status = list_drive_remotes_sync()
        GLib.idle_add(on_done, status)

    threading.Thread(target=worker, daemon=True).start()


def lsjson_remote_async(
    remote: str,
    subpath: str,
    on_done: Callable[[list[dict], bool, str], None],
) -> None:
    def worker() -> None:
        items, offline, err = lsjson_remote_sync(remote, subpath)
        GLib.idle_add(on_done, items, offline, err)

    threading.Thread(target=worker, daemon=True).start()


def setup_instructions() -> str:
    """Instructions affichées quand aucun remote Google Drive n'est configuré."""
    return (
        "Aucun remote Google Drive n'est configuré.\n\n"
        "1. Créez votre propre client ID OAuth (type « Application de bureau »)\n"
        "   dans Google Cloud Console (aucun secret n'est inclus dans ce dépôt).\n"
        "2. Lancez :  rclone config\n"
        "3. Créez un nouveau remote de type « drive » et renseignez votre\n"
        "   client_id / client_secret personnels.\n"
        "4. Revenez ici pour parcourir votre Drive."
    )
