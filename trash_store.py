"""
trash_store.py — Corbeille de l'utilisateur (spécification freedesktop), sans GTK.

Ne gère que la corbeille du dossier personnel. Les suppressions définitives sont
limitées aux éléments directement contenus dans cette corbeille : tout autre
chemin est refusé.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

TRASH_ROOT = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Trash"


def files_dir() -> str:
    return str(TRASH_ROOT / "files")


def ensure_dirs() -> str:
    for name in ("files", "info"):
        (TRASH_ROOT / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    return files_dir()


def is_in_trash(path: str) -> bool:
    """True pour la corbeille elle-même ou tout ce qu'elle contient."""
    root = files_dir()
    norm = os.path.normpath(path)
    return norm == root or norm.startswith(root + os.sep)


def _info_path(trashed: str) -> Path:
    return TRASH_ROOT / "info" / f"{os.path.basename(trashed)}.trashinfo"


def _read_info(info: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    try:
        for line in info.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
            key, sep, value = line.partition("=")
            if sep:
                data[key] = value
    except OSError:
        pass
    return data


def original_path(trashed: str) -> Optional[str]:
    raw = _read_info(_info_path(trashed)).get("Path")
    if not raw:
        return None
    path = unquote(raw, errors="surrogateescape")
    return path if os.path.isabs(path) else str(Path.home() / path)


def find_by_original(path: str) -> Optional[str]:
    """Élément de la corbeille le plus récemment supprimé depuis `path`."""
    best: tuple[str, str] = ("", "")
    try:
        infos = list((TRASH_ROOT / "info").glob("*.trashinfo"))
    except OSError:
        return None
    for info in infos:
        trashed = os.path.join(files_dir(), info.name[: -len(".trashinfo")])
        if original_path(trashed) == path and os.path.lexists(trashed):
            best = max(best, (_read_info(info).get("DeletionDate", ""), trashed))
    return best[1] or None


def _require_direct_child(trashed: str) -> str:
    norm = os.path.normpath(trashed)
    if os.path.dirname(norm) != files_dir():
        raise ValueError("Cet élément n'est pas directement dans la corbeille.")
    return norm


def restore_sync(trashed: str) -> str:
    """Remet l'élément à son emplacement d'origine, sans jamais écraser."""
    src = _require_direct_child(trashed)
    dst = original_path(src)
    if dst is None:
        raise ValueError("Emplacement d'origine inconnu.")
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    _info_path(src).unlink(missing_ok=True)
    return dst


def delete_sync(trashed: str) -> None:
    """Supprime définitivement un élément de la corbeille (les liens ne sont pas suivis)."""
    path = _require_direct_child(trashed)
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    _info_path(path).unlink(missing_ok=True)


def empty_sync() -> tuple[int, list[str]]:
    """Vide la corbeille. Retourne (nombre supprimé, erreurs)."""
    count, errors = 0, []
    try:
        names = os.listdir(files_dir())
    except FileNotFoundError:
        return 0, []
    for name in names:
        try:
            delete_sync(os.path.join(files_dir(), name))
            count += 1
        except OSError as exc:
            errors.append(f"{name} : {exc.strerror or exc}")
    return count, errors


def count() -> int:
    try:
        return len(os.listdir(files_dir()))
    except OSError:
        return 0
