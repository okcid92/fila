#!/usr/bin/env python3
"""
file_indexer.py — Service d'indexation en arrière-plan, lancé à l'ouverture de session.

1. Lit les dossiers importants (Documents, Bureau…), puis le reste du dossier personnel,
   les fichiers cachés, et enfin le système et les disques.
2. Suit ensuite les changements : tout de suite avec inotify pour les dossiers importants,
   et par une vérification périodique des dates pour les autres.

Le travail est coupé en tranches de quelques millisecondes séparées de pauses, plus longues
quand le PC est occupé, chaud ou sur batterie. Aucune dépendance GTK.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import select
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from file_index import (
    INDEX_PATH, STAGE_HIDDEN, STAGE_HOME, STAGE_SYSTEM, STAGE_USER, IndexWriter, status_text,
)

EXCLUDED = ("/proc", "/sys", "/dev", "/run", "/tmp", "/var/tmp", "/boot", "/lost+found", "/snap", "/var/lib/docker")
DISK_TYPES = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "hfsplus"}
USER_DIRS = ("DOCUMENTS", "DESKTOP", "DOWNLOAD", "PICTURES", "MUSIC", "VIDEOS")

SLICE = 0.02  # secondes de travail entre deux pauses
COMMIT_EVERY = 5.0
SWEEP_EVERY = 30 * 60
SETTLE = 2.0  # délai avant de relire un dossier qui vient de changer
MAX_WATCHES = 16384


# ---------------------------------------------------------------------------
# Rythme
# ---------------------------------------------------------------------------


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def cpu_temperature() -> Optional[float]:
    """Température du processeur en °C, si un capteur la donne."""
    values = []
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        kind = _read(f"{zone}/type").lower()
        if "pkg_temp" in kind or "cpu" in kind:
            raw = _read(f"{zone}/temp")
            if raw.lstrip("-").isdigit():
                values.append(int(raw) / 1000)
    return max(values) if values else None


def on_battery() -> bool:
    supplies = [str(p) for p in Path("/sys/class/power_supply").glob("*")]
    mains = [_read(f"{p}/online") for p in supplies if _read(f"{p}/type") == "Mains"]
    return bool(mains) and "1" not in mains


def duty_cycle(stage: int, load: float, temperature: Optional[float], battery: bool) -> float:
    """Part du temps consacrée au travail (`load` : charge par cœur)."""
    if temperature is not None and temperature >= 80:
        return 0.01
    duty = 0.25 if stage <= STAGE_USER else 0.12
    if battery:
        duty = min(duty, 0.10 if stage <= STAGE_USER else 0.05)
    if load >= 0.9:
        duty = min(duty, 0.08)
    if temperature is not None and temperature >= 70:
        duty = min(duty, 0.03)
    return duty


class Pacer:
    """Coupe le travail en tranches et dort entre elles."""

    def __init__(self, wait: Callable[[float], None]) -> None:
        self._wait = wait
        self._start = time.perf_counter()
        self._checked = float("-inf")
        self._state: tuple[float, Optional[float], bool] = (0.0, None, False)

    def resume(self) -> None:
        self._start = time.perf_counter()

    def step(self, stage: int) -> None:
        """À appeler après chaque petit travail."""
        busy = time.perf_counter() - self._start
        if busy < SLICE:
            return
        now = time.monotonic()
        if now - self._checked > 5:
            self._checked = now
            self._state = (os.getloadavg()[0] / (os.cpu_count() or 1), cpu_temperature(), on_battery())
        duty = duty_cycle(stage, *self._state)
        self._wait(min(busy * (1 - duty) / duty, 10.0))
        self.resume()


# ---------------------------------------------------------------------------
# Surveillance inotify
# ---------------------------------------------------------------------------


class Watcher:
    """Signale les dossiers dont le contenu change (inotify, via la libc)."""

    MASK = 0x40 | 0x80 | 0x100 | 0x200 | 0x01000000 | 0x02000000  # MOVED_*, CREATE, DELETE, ONLYDIR, DONT_FOLLOW
    OVERFLOW, IGNORED = 0x4000, 0x8000

    def __init__(self, limit: Optional[int] = None) -> None:
        self._libc = ctypes.CDLL(None, use_errno=True)
        self.fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        allowed = _read("/proc/sys/fs/inotify/max_user_watches")
        # La limite est commune à toutes les applications : n'en prendre qu'un quart
        self._free = min(MAX_WATCHES, int(allowed or 0) // 4) if limit is None else limit
        self._paths: dict[int, str] = {}
        self._watched: set[str] = set()

    def add(self, path: str) -> bool:
        if path in self._watched:
            return True
        if self.fd < 0 or self._free <= 0:
            return False
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), self.MASK)
        if wd < 0:
            if ctypes.get_errno() == 28:  # ENOSPC : plus de surveillance disponible
                self._free = 0
            return False
        if wd in self._paths:  # même dossier sous un ancien nom
            self._watched.discard(self._paths[wd])
        else:
            self._free -= 1
        self._paths[wd] = path
        self._watched.add(path)
        return True

    def forget_tree(self, path: str) -> None:
        """Retire les surveillances d'un dossier déplacé ou supprimé."""
        for wd, watched in list(self._paths.items()):
            if watched == path or watched.startswith(path + "/"):
                self._libc.inotify_rm_watch(self.fd, wd)
                self._drop(wd)

    def _drop(self, wd: int) -> None:
        path = self._paths.pop(wd, None)
        if path is not None:
            self._watched.discard(path)
            self._free += 1

    def read(self) -> tuple[set[str], bool]:
        """Dossiers modifiés depuis la dernière lecture, et True si des événements sont perdus."""
        changed: set[str] = set()
        overflow = False
        while self.fd >= 0:
            try:
                data = os.read(self.fd, 65536)
            except (BlockingIOError, InterruptedError):
                break
            pos = 0
            while pos < len(data):
                wd, mask, _cookie, size = struct.unpack_from("iIII", data, pos)
                pos += 16 + size
                if mask & self.OVERFLOW:
                    overflow = True
                elif mask & self.IGNORED:
                    self._drop(wd)
                elif wd in self._paths:
                    changed.add(self._paths[wd])
        return changed, overflow


# ---------------------------------------------------------------------------
# Emplacements
# ---------------------------------------------------------------------------


def user_folders(home: str) -> list[str]:
    """Documents, Bureau, Téléchargements… tels que définis par le bureau."""
    names = {}
    for line in _read(os.path.join(os.environ.get("XDG_CONFIG_HOME") or f"{home}/.config", "user-dirs.dirs")).splitlines():
        key, sep, value = line.partition("=")
        if sep and key.startswith("XDG_") and key.endswith("_DIR"):
            names[key[4:-4]] = value.strip().strip('"').replace("$HOME", home)
    found = [names.get(key, "").rstrip("/") for key in USER_DIRS]
    if not any(found):
        found = [f"{home}/{n}" for n in ("Documents", "Desktop", "Downloads", "Pictures", "Music", "Videos")]
    return [p for p in dict.fromkeys(found) if p and p != home and os.path.isdir(p)]


def mount_points() -> dict[str, str]:
    """Points de montage : chemin -> type."""
    mounts = {}
    for line in _read("/proc/self/mounts").splitlines():
        parts = line.split(" ")
        if len(parts) > 2:
            mounts[parts[1].encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "surrogateescape")] = parts[2]
    return mounts


def excluded(path: str) -> bool:
    return any(path == base or path.startswith(base + "/") for base in EXCLUDED)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class Indexer:
    def __init__(
        self,
        home: Optional[str] = None,
        whole_system: bool = True,
        db_path: Optional[Path] = None,
        watcher: Optional[Watcher] = None,
        pace: bool = True,
    ) -> None:
        self.home = home or str(Path.home())
        self.whole_system = whole_system
        self.mounts: dict[str, str] = {}
        self.db_path = Path(db_path or INDEX_PATH)
        self.writer = IndexWriter(self.db_path, skip=self._skip)
        self.watcher = watcher or Watcher()
        self.pacer = Pacer(self._wait if pace else lambda _s: None)
        self._dirty: dict[str, float] = {}  # dossier modifié -> moment où le relire
        self._sweep_due = False
        self._committed = 0.0
        self.stopping = False

    def _skip(self, path: str) -> bool:
        # Les autres disques sont ajoutés comme racines ; réseau et systèmes virtuels sont ignorés
        return path in self.mounts or (self.whole_system and excluded(path))

    def add_roots(self) -> None:
        self.mounts = mount_points()
        for folder in user_folders(self.home):
            self.writer.add_root(folder, STAGE_USER)
        self.writer.add_root(self.home, STAGE_HOME)
        if self.whole_system:
            for path, kind in self.mounts.items():
                if kind in DISK_TYPES and path != "/" and not path.startswith("/var/lib/"):
                    if not excluded(path) or path.startswith("/run/media/"):
                        self.writer.add_root(path, STAGE_SYSTEM)
            self.writer.add_root("/", STAGE_SYSTEM)

    def _wait(self, seconds: float, wake: bool = False) -> None:
        """Dort en relevant les changements ; avec `wake`, s'arrête dès que l'un est à traiter."""
        now = time.monotonic()
        # Enregistrer par gros lots coûte bien moins cher ; avant de s'endormir, tout enregistrer
        if wake or now - self._committed >= COMMIT_EVERY:
            self.writer.commit()
            self._committed = now
        end = now + seconds
        while not self.stopping:
            if wake and self._sweep_due:
                break
            if wake and self._dirty:
                end = min(end, min(self._dirty.values()))
            left = end - time.monotonic()
            if left <= 0:
                break
            ready, _w, _x = select.select([self.watcher.fd] if self.watcher.fd >= 0 else [], [], [], min(left, 1.0))
            if ready:
                self._collect()
                time.sleep(min(0.05, max(0.0, end - time.monotonic())))  # regrouper les rafales

    def _collect(self) -> None:
        changed, overflow = self.watcher.read()
        now = time.monotonic()
        for path in changed:
            self._dirty.setdefault(path, now + SETTLE)
        self._sweep_due = self._sweep_due or overflow

    def _sync(self, path: str, stage: int) -> None:
        if stage <= STAGE_HOME:
            self.watcher.add(path)  # avant la lecture, pour ne rien manquer entre les deux
        if not self.writer.sync_dir(path):
            self.watcher.forget_tree(path)

    def process_changes(self, force: bool = False) -> None:
        """Relit les dossiers signalés, une fois calmés."""
        self._collect()
        now = time.monotonic()
        for path in [p for p, due in self._dirty.items() if force or due <= now]:
            del self._dirty[path]
            self._sync(path, STAGE_USER)
            self.pacer.step(STAGE_USER)

    def scan_pending(self) -> None:
        """Lit les dossiers encore inconnus, étape par étape."""
        self.pacer.resume()
        while not self.stopping:
            pending = self.writer.next_pending()
            if pending is None:
                break
            path, stage = pending
            self._sync(path, stage)
            self.pacer.step(stage)
            if self._dirty:
                self.process_changes()
        self.writer.commit()

    def sweep(self) -> None:
        """Compare la date de chaque dossier connu, et relit ceux qui ont changé."""
        self._sweep_due = False
        self.add_roots()
        self.pacer.resume()
        for path, stage, mtime in self.writer.known_dirs():
            if self.stopping:
                return
            if stage <= STAGE_HOME:
                self.watcher.add(path)
            try:
                current = os.lstat(path).st_mtime_ns
            except OSError:
                current = -1
            if current != mtime:
                self._sync(path, stage)
            self.pacer.step(stage)
        self.writer.commit()

    def run(self) -> None:
        self.sweep()  # reprend l'index existant : seuls les changements sont relus
        self.scan_pending()
        next_sweep = time.monotonic() + SWEEP_EVERY
        while not self.stopping:
            self._wait(next_sweep - time.monotonic(), wake=True)
            self.pacer.resume()
            self.process_changes()
            if self._sweep_due or time.monotonic() >= next_sweep:
                self.sweep()
                next_sweep = time.monotonic() + SWEEP_EVERY * (4 if on_battery() else 1)
            self.scan_pending()
        self.writer.close()


def _be_gentle() -> None:
    """Passe après toutes les autres applications, pour le processeur et le disque."""
    try:
        os.nice(19)
        os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def main() -> int:
    if "--status" in sys.argv[1:]:
        print(status_text())
        return 0
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = open(INDEX_PATH.with_name("index.lock"), "w", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("L'indexation tourne déjà.", file=sys.stderr)
        return 0
    _be_gentle()
    indexer = Indexer()

    def stop(_signum: int, _frame: object) -> None:
        indexer.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    indexer.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
