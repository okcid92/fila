"""
gdrive_rclone.py — Intégration Google Drive via rclone (montage FUSE).

Principes de sécurité :
- Aucun client ID ni secret OAuth n'est stocké dans le dépôt.
- L'utilisateur configure son propre client ID OAuth via `rclone config`.
- Gestion propre du mode hors-ligne (timeout, absence de réseau, rclone absent).
- Le point de montage est ~/.local/share/kali-macos-suite/mounts/<remote>.
- fuse3 requis pour `rclone mount`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib

MOUNT_BASE = Path.home() / ".local" / "share" / "kali-macos-suite" / "mounts"


@dataclass
class RcloneStatus:
    installed: bool
    remotes: list[str]
    offline: bool = False
    error: str = ""


# Attente maximale du montage. Au-delà, rclone arrête lui-même son démon (--daemon-wait).
MOUNT_WAIT_S = 20


def is_rclone_installed() -> bool:
    return shutil.which("rclone") is not None


def is_fuse_available() -> bool:
    """Vérifie que fusermount3 (fuse3) est disponible."""
    return shutil.which("fusermount3") is not None or shutil.which("fusermount") is not None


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


def get_mountpoint(remote: str) -> str:
    """Retourne le chemin du point de montage pour ce remote."""
    safe = remote.replace("/", "_").replace(" ", "_")
    return str(MOUNT_BASE / safe)


def is_mounted(remote: str) -> bool:
    """True si le remote est actuellement monté.

    Seul le point de montage fait foi : avec `--daemon`, le processus rclone
    lancé se termine dès que le montage est prêt.
    """
    return os.path.ismount(get_mountpoint(remote))


def mount_remote_sync(remote: str) -> tuple[bool, str]:
    """Monte remote: sur son point de montage FUSE (bloquant jusqu'à ce qu'il soit prêt)."""
    if is_mounted(remote):
        return True, get_mountpoint(remote)
    if not is_rclone_installed():
        return False, "rclone n'est pas installé."
    if not is_fuse_available():
        return False, "fuse3 n'est pas disponible (installez le paquet fuse3)."

    mp = get_mountpoint(remote)
    try:
        Path(mp).mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return False, f"Impossible de créer le point de montage : {exc}"

    # stderr va dans un fichier : un tube hérité par le démon bloquerait la lecture
    try:
        with tempfile.TemporaryFile() as err_file:
            proc = subprocess.run(
                [
                    "rclone", "mount",
                    f"{remote}:",
                    mp,
                    "--daemon",
                    "--daemon-wait", f"{MOUNT_WAIT_S}s",
                    "--vfs-cache-mode", "writes",
                    "--dir-cache-time", "30s",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_file,
                start_new_session=True,
                timeout=MOUNT_WAIT_S + 10,
            )
            if proc.returncode == 0 and os.path.ismount(mp):
                return True, mp
            err_file.seek(0)
            stderr = err_file.read().decode("utf-8", errors="replace").strip()
        unmount_remote_sync(remote)
        return False, f"rclone mount a échoué : {stderr or 'erreur inconnue'}"
    except subprocess.TimeoutExpired:
        unmount_remote_sync(remote)
        return False, "Délai dépassé lors du montage Google Drive."
    except Exception as exc:
        return False, f"Erreur de montage : {exc}"


def unmount_remote_sync(remote: str) -> tuple[bool, str]:
    """Démonte le remote FUSE."""
    mp = get_mountpoint(remote)
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
    if fusermount:
        try:
            subprocess.run([fusermount, "-u", mp], capture_output=True, timeout=6.0)
        except Exception:
            pass
    if os.path.ismount(mp):
        return False, f"Le point de montage {mp} est encore actif."
    return True, mp


def mount_remote_async(
    remote: str,
    on_success: Callable[[str], None],
    on_error: Callable[[str], None],
) -> None:
    """Monte un remote Google Drive en arrière-plan."""
    def worker() -> None:
        ok, result = mount_remote_sync(remote)
        if ok:
            GLib.idle_add(on_success, result)
        else:
            GLib.idle_add(on_error, result)
    threading.Thread(target=worker, daemon=True).start()


def unmount_remote_async(
    remote: str,
    on_success: Callable[[], None],
    on_error: Callable[[str], None],
) -> None:
    """Démonte un remote Google Drive en arrière-plan."""
    def worker() -> None:
        ok, msg = unmount_remote_sync(remote)
        if ok:
            GLib.idle_add(on_success)
        else:
            GLib.idle_add(on_error, msg)
    threading.Thread(target=worker, daemon=True).start()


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
        "4. Revenez ici pour monter votre Drive."
    )
