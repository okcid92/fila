"""
file_extras.py — Opérations du Finder au-delà de copier/déplacer, sans GTK :
archives, alias, renommage par lot, permissions, taille de dossier, recherche.

Comme `file_ops.py`, aucune fonction n'écrase un élément existant.
"""

from __future__ import annotations

import os
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, Optional

from file_ops import _unique_destination, _validate_target_name, path_lexists, split_filename_stem_suffix

ARCHIVE_SUFFIXES = (
    ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz",
)


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------

def is_archive(name: str) -> bool:
    return name.lower().endswith(ARCHIVE_SUFFIXES)


def compress_sync(paths: list[str], dest_dir: str) -> str:
    """Crée « <nom>.zip » (un élément) ou « Archive.zip » (plusieurs). Conserve les liens."""
    if not paths:
        raise ValueError("Aucun élément à compresser.")
    name = f"{Path(paths[0]).name}.zip" if len(paths) == 1 else "Archive.zip"
    target = _unique_destination(Path(dest_dir), name)

    def add(zf: zipfile.ZipFile, path: str, arcname: str) -> None:
        if os.path.islink(path):
            info = zipfile.ZipInfo(arcname)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, os.readlink(path))
        elif os.path.isdir(path):
            zf.write(path, arcname + "/")
            for child in sorted(os.listdir(path)):
                add(zf, os.path.join(path, child), f"{arcname}/{child}")
        elif os.path.isfile(path):  # ignore sockets et tubes
            zf.write(path, arcname)

    try:
        with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            for path in paths:
                add(zf, path, Path(path).name)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return str(target)


def _extract_zip(archive: str, root: str) -> None:
    links: list[tuple[str, str]] = []
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                links.append((info.filename, zf.read(info).decode("utf-8", errors="surrogateescape")))
                continue
            out = zf.extract(info, root)  # zipfile neutralise « .. » et les chemins absolus
            if mode & 0o777 and not info.is_dir():
                os.chmod(out, (mode & 0o777) | 0o600)
    # Les liens sont créés en dernier : aucun fichier n'est donc écrit à travers eux
    real_root = os.path.realpath(root)
    for name, target in links:
        path = os.path.normpath(os.path.join(real_root, name))
        parent = os.path.dirname(path)
        resolved = os.path.realpath(os.path.join(parent, target))
        inside = all(
            p == real_root or p.startswith(real_root + os.sep)
            for p in (os.path.realpath(parent), resolved)
        )
        if inside and not os.path.isabs(target) and not os.path.lexists(path):
            os.makedirs(parent, exist_ok=True)
            os.symlink(target, path)


def extract_sync(archive: str, dest_dir: str) -> str:
    """Extrait l'archive à côté d'elle, dans un dossier dédié ou l'unique élément racine."""
    name = Path(archive).name
    if not is_archive(name):
        raise ValueError("Format d'archive non pris en charge.")
    tmp = tempfile.mkdtemp(prefix=".extraction-", dir=dest_dir)
    try:
        if name.lower().endswith(".zip"):
            try:
                _extract_zip(archive, tmp)
            except RuntimeError as exc:
                raise ValueError("Archive protégée par mot de passe.") from exc
        else:
            with tarfile.open(archive) as tf:
                tf.extractall(tmp, filter="data")
        entries = os.listdir(tmp)
        if len(entries) == 1:
            target = _unique_destination(Path(dest_dir), entries[0])
            os.rename(os.path.join(tmp, entries[0]), target)
        else:
            target = _unique_destination(Path(dest_dir), split_filename_stem_suffix(name)[0])
            os.chmod(tmp, 0o755)
            os.rename(tmp, target)
        return str(target)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Alias & renommage par lot
# ---------------------------------------------------------------------------

def make_alias_sync(path: str) -> str:
    """Crée un lien symbolique « <nom> alias » à côté de l'original."""
    src = Path(path)
    if not path_lexists(src):
        raise FileNotFoundError(path)
    stem, suffix = split_filename_stem_suffix(src.name)
    target = _unique_destination(src.parent, f"{stem} alias{suffix}")
    os.symlink(src, target)
    return str(target)


def compute_batch_names(
    names: list[str],
    mode: str,
    text: str = "",
    replacement: str = "",
    position: str = "after",
    start: int = 1,
) -> list[str]:
    """Nouveaux noms pour un lot. mode : replace | add | format (extension conservée)."""
    out: list[str] = []
    for i, name in enumerate(names):
        stem, suffix = split_filename_stem_suffix(name)
        if mode == "replace":
            stem = stem.replace(text, replacement) if text else stem
        elif mode == "add":
            stem = f"{text}{stem}" if position == "before" else f"{stem}{text}"
        elif mode == "format":
            stem = f"{start + i} {text}".strip() if position == "before" else f"{text} {start + i}".strip()
        else:
            raise ValueError(f"Mode inconnu : {mode}")
        out.append(stem + suffix)
    return out


def batch_rename_sync(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Renomme (source, destination) en deux passes ; tout est vérifié avant d'agir."""
    todo = [(s, d) for s, d in pairs if s != d]
    sources = {s for s, _ in todo}
    targets = [d for _, d in pairs]
    if len(set(targets)) != len(targets):
        raise ValueError("Deux éléments auraient le même nom.")
    for src, dst in todo:
        _validate_target_name(os.path.basename(dst))
        if not path_lexists(src):
            raise FileNotFoundError(src)
        if path_lexists(dst) and dst not in sources:
            raise FileExistsError(dst)

    # (emplacement actuel, origine, destination)
    moved: list[list[str]] = []
    try:
        for i, (src, dst) in enumerate(todo):
            tmp = os.path.join(os.path.dirname(src), f".renommage-{os.getpid()}-{i}")
            os.rename(src, tmp)
            moved.append([tmp, src, dst])
        for entry in moved:
            os.rename(entry[0], entry[2])
            entry[0] = entry[2]
    except OSError:
        # Échec en cours de route : remettre les noms d'origine
        for entry in moved:
            if entry[0] in {e[1] for e in moved if e is not entry}:
                tmp = f"{entry[0]}.annulation"
                os.rename(entry[0], tmp)
                entry[0] = tmp
        for current, src, _dst in moved:
            os.rename(current, src)
        raise
    return todo


# ---------------------------------------------------------------------------
# Permissions & tailles
# ---------------------------------------------------------------------------

ACCESS_LEVELS = ("none", "read", "write")
_SHIFT = {"user": 6, "group": 3, "other": 0}


def access_of(mode: int, who: str) -> str:
    bits = (mode >> _SHIFT[who]) & 0o7
    return "write" if bits & 0o2 else "read" if bits & 0o4 else "none"


def mode_with_access(mode: int, who: str, access: str, is_dir: bool) -> int:
    """Mode après changement d'accès. Garde le droit d'exécution existant des fichiers."""
    shift = _SHIFT[who]
    old = (mode >> shift) & 0o7
    bits = {"none": 0, "read": 0o4, "write": 0o6}[access]
    if bits and (is_dir or old & 0o1):
        bits |= 0o1
    return (stat.S_IMODE(mode) & ~(0o7 << shift)) | (bits << shift)


def folder_size_sync(path: str, cancel: Optional[threading.Event] = None) -> tuple[int, int]:
    """(octets, nombre d'éléments) d'un dossier, sans suivre les liens."""
    total, items = 0, 0
    for root, dirs, files in os.walk(path):
        if cancel is not None and cancel.is_set():
            break
        items += len(dirs) + len(files)
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total, items


# ---------------------------------------------------------------------------
# Recherche récursive
# ---------------------------------------------------------------------------

_SKIPPED_ROOTS = ("/proc", "/sys", "/dev", "/run")


def search_sync(
    root: str,
    query: str,
    show_hidden: bool = False,
    limit: int = 500,
    cancelled: Callable[[], bool] = lambda: False,
    recursive: bool = True,
) -> list[str]:
    """Chemins dont le nom contient tous les mots de la requête, du plus proche au plus profond."""
    words = query.lower().split()
    found: list[str] = []
    queue = [root]
    while queue and not cancelled():
        next_queue: list[str] = []
        for folder in queue:
            if cancelled():
                return found
            time.sleep(0)  # laisser la main à l'interface, qui partage l'interpréteur
            try:
                with os.scandir(folder) as it:
                    entries = sorted(it, key=lambda e: e.name.lower())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith(".") and not show_hidden:
                    continue
                low = entry.name.lower()
                if all(w in low for w in words):
                    found.append(entry.path)
                    if len(found) >= limit:
                        return found
                try:
                    if entry.is_dir(follow_symlinks=False) and entry.path not in _SKIPPED_ROOTS:
                        next_queue.append(entry.path)
                except OSError:
                    pass
        queue = next_queue if recursive else []
    return found
