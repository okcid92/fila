"""
disk_usage.py — Place occupée par dossier et recherche de doublons (sans GTK).

Les liens symboliques ne sont pas suivis, les autres disques ne sont pas parcourus, et un
fichier à plusieurs liens physiques ne compte qu'une fois.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
from dataclasses import dataclass
from typing import Callable, Optional

from file_index import SKIP_CONTENT

MIN_DUPLICATE = 1024 * 1024  # en dessous, le gain est négligeable
_EDGE = 64 * 1024
_CHUNK = 1024 * 1024

Cancelled = Callable[[], bool]
Progress = Callable[[int, int], None]  # (éléments vus, octets)


class ScanCancelled(Exception):
    pass


@dataclass(frozen=True)
class Child:
    name: str
    path: str
    is_dir: bool
    size: int


@dataclass(frozen=True)
class FileCopy:
    path: str
    size: int
    mtime_ns: int


class _Ticker:
    """Signale l'avancement au plus quatre fois par seconde et vérifie l'annulation."""

    def __init__(self, cancelled: Cancelled, progress: Optional[Progress]) -> None:
        self._cancelled, self._progress, self._last = cancelled, progress, 0.0

    def tick(self, count: int, size: int) -> None:
        if self._cancelled():
            raise ScanCancelled
        now = time.monotonic()
        if self._progress is not None and now - self._last > 0.25:
            self._last = now
            self._progress(count, size)


def _on_disk(st: os.stat_result) -> int:
    return st.st_blocks * 512


def scan_usage_sync(root: str, cancelled: Cancelled = lambda: False, progress: Optional[Progress] = None) -> dict[str, int]:
    """Place totale de `root` et de chacun de ses sous-dossiers."""
    device = os.stat(root).st_dev
    ticker = _Ticker(cancelled, progress)
    totals: dict[str, int] = {}
    linked: set[int] = set()
    stack = [root]
    count = size = 0
    while stack:
        folder = stack.pop()
        own = 0
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    count += 1
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev == device:
                            stack.append(entry.path)
                            own += _on_disk(st)
                        continue
                    if st.st_nlink > 1:
                        if st.st_ino in linked:
                            continue
                        linked.add(st.st_ino)
                    own += _on_disk(st)
        except OSError:
            pass  # dossier illisible : compté pour zéro
        totals[folder] = own
        size += own
        ticker.tick(count, size)
    # Un parent est toujours enregistré avant ses enfants : on remonte en sens inverse
    for folder in reversed(list(totals)):
        if folder != root:
            totals[os.path.dirname(folder)] += totals[folder]
    return totals


def children_sync(folder: str, totals: dict[str, int]) -> list[Child]:
    """Contenu direct de `folder`, du plus gros au plus petit."""
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                size = totals.get(entry.path, 0) if is_dir else _on_disk(entry.stat(follow_symlinks=False))
            except OSError:
                continue
            found.append(Child(entry.name, entry.path, is_dir, size))
    return sorted(found, key=lambda c: (-c.size, c.name.casefold()))


# ---------------------------------------------------------------------------
# Doublons
# ---------------------------------------------------------------------------


def _digest(path: str, size: int, whole: bool, ticker: _Ticker) -> bytes:
    """Empreinte du fichier entier, ou seulement de son début et de sa fin."""
    digest = hashlib.blake2b(digest_size=20)
    with open(path, "rb") as fh:
        if whole:
            while chunk := fh.read(_CHUNK):
                digest.update(chunk)
                ticker.tick(0, 0)
        else:
            digest.update(fh.read(_EDGE))
            fh.seek(max(0, size - _EDGE))
            digest.update(fh.read(_EDGE))
    return digest.digest()


def _split(group: list[FileCopy], whole: bool, ticker: _Ticker) -> list[list[FileCopy]]:
    by_digest: dict[bytes, list[FileCopy]] = {}
    for copy in group:
        ticker.tick(0, 0)
        try:
            by_digest.setdefault(_digest(copy.path, copy.size, whole, ticker), []).append(copy)
        except OSError:
            continue
    return [same for same in by_digest.values() if len(same) > 1]


def find_duplicates_sync(
    root: str, cancelled: Cancelled = lambda: False, progress: Optional[Progress] = None, min_size: int = MIN_DUPLICATE,
) -> list[list[FileCopy]]:
    """Groupes de fichiers au contenu identique, du plus gros gain au plus petit.

    Les dossiers cachés ou générés (`.git`, `node_modules`…) sont ignorés : leurs copies
    servent à des programmes.
    """
    device = os.stat(root).st_dev
    ticker = _Ticker(cancelled, progress)
    by_size: dict[int, list[FileCopy]] = {}
    inodes: set[int] = set()
    count = 0
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    count += 1
                    if stat.S_ISDIR(st.st_mode):
                        if st.st_dev == device and entry.name not in SKIP_CONTENT:
                            stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode) and st.st_size >= min_size and st.st_ino not in inodes:
                        inodes.add(st.st_ino)
                        by_size.setdefault(st.st_size, []).append(FileCopy(entry.path, st.st_size, st.st_mtime_ns))
        except OSError:
            pass
        ticker.tick(count, 0)
    groups = []
    for candidates in by_size.values():
        if len(candidates) > 1:
            for likely in _split(candidates, False, ticker):
                groups += _split(likely, True, ticker)
    for group in groups:
        group.sort(key=lambda c: (c.mtime_ns, c.path))  # le plus ancien, sans doute l'original, en premier
    return sorted(groups, key=lambda g: -wasted(g))


def wasted(group: list[FileCopy]) -> int:
    return group[0].size * (len(group) - 1)


def _unchanged(copy: FileCopy) -> bool:
    try:
        st = os.lstat(copy.path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and (st.st_size, st.st_mtime_ns) == (copy.size, copy.mtime_ns)


def removable(group: list[FileCopy], chosen: set[str]) -> list[str]:
    """Copies choisies que l'on peut jeter : intactes depuis l'analyse, et jamais la dernière."""
    if not any(copy.path not in chosen and _unchanged(copy) for copy in group):
        return []
    return [copy.path for copy in group if copy.path in chosen and _unchanged(copy)]
