"""
spotlight_index.py — Moteur de recherche, d'indexation, de classement flou,
de fréquence d'usage et de conversions d'unités pour Spotlight.

Conçu sans dépendance GTK pour être testé directement via pytest.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from app_paths import CONFIG_DIR

USAGE_PATH = CONFIG_DIR / "spotlight_usage.json"

IGNORED_DIRS = {
    ".git",
    ".cache",
    ".config",
    ".local",
    ".mozilla",
    ".npm",
    ".venv",
    "__pycache__",
    "node_modules",
    "venv",
}


def fuzzy_score(query: str, text: str) -> int:
    """Score flou simple et rapide (0 = pas de correspondance).

    Privilégie : correspondance exacte > préfixe > sous-chaîne > sous-séquence
    avec bonus sur les débuts de mots et caractères consécutifs.
    """
    q = query.strip().lower()
    t = text.strip().lower()
    if not q or not t:
        return 0
    if q == t:
        return 1000
    if t.startswith(q):
        return 750 - min(len(t) - len(q), 120)
    idx = t.find(q)
    if idx != -1:
        boundary_bonus = 120 if idx == 0 or t[idx - 1] in " -_./" else 0
        return 450 + boundary_bonus - min(idx * 2, 120)

    # Sous-séquence floue
    score = 0
    pos = 0
    prev_match = -2
    for ch in q:
        found = t.find(ch, pos)
        if found == -1:
            return 0
        score += 18
        if found == prev_match + 1:
            score += 22
        if found == 0 or t[found - 1] in " -_./":
            score += 28
        prev_match = found
        pos = found + 1
    return max(1, score - min(len(t) - len(q), 80))


@lru_cache(maxsize=4096)
def _initials(text: str) -> str:
    """Première lettre de chaque mot (gardé en mémoire : relu à chaque frappe)."""
    return "".join(word[0] for word in re.split(r"[\s\-_./]+", text) if word)


def relevant_score(query: str, text: str) -> int:
    """`fuzzy_score`, ramené à 0 quand les lettres ne sont qu'éparpillées dans le texte.

    Garde les sous-chaînes, les initiales (« vsc ») et les oublis de lettre, pour
    qu'un terme inconnu ne ramène aucun résultat sans rapport.
    """
    q, t = query.strip().lower(), text.strip().lower()
    if not q:
        return 0
    if q not in t:
        # Lettres presque contiguës : au plus une lettre oubliée entre deux
        close = len(q) >= 4 and re.search(".?".join(map(re.escape, q)), t) is not None
        if not close and not (len(q) >= 2 and q in _initials(t)):
            return 0
    return fuzzy_score(q, t)


def parse_path_query(query: str, home: Optional[str] = None) -> Optional[tuple[str, str]]:
    """Découpe un chemin saisi en (dossier à lister, début du nom), ou None.

    Accepte `/chemin`, `~/chemin`, `file://…`, les guillemets, et un chemin relatif
    au dossier personnel si son premier dossier existe (`Documents/notes`).
    """
    home = home or str(Path.home())
    text = query.strip()
    if len(text) > 1 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    text = text.strip("'\"") if text[:1] in ("'", '"') else text
    if text.startswith("file://"):
        text = unquote(text[len("file://"):])
    if text == "~" or text.startswith("~/"):
        text = home + (text[1:] or "/")
    elif not text.startswith("/"):
        first, sep, _rest = text.partition("/")
        if not sep or not first or not os.path.isdir(os.path.join(home, first)):
            return None
        text = os.path.join(home, text)
    folder, name = os.path.split(text)
    if name in (".", ".."):
        folder, name = text, ""
    return "/" + os.path.normpath(folder).lstrip("/"), name


def match_path_entries(entries: list["FolderEntry"], name: str) -> list["FolderEntry"]:
    """Éléments dont le nom commence par `name`, puis ceux qui le contiennent."""
    low = name.lower()
    hits = [e for e in entries if low in e.name.lower()]
    return sorted(hits, key=lambda e: (e.name != name, e.name.lower() != low, not e.name.lower().startswith(low)))


def display_text(text: str) -> str:
    """Rend un nom de fichier affichable, même s'il n'est pas de l'UTF-8 valide.

    Python représente les octets invalides par des caractères de substitution
    que GTK refuse : ils sont remplacés par « \ufffd ».
    """
    return os.fsencode(text).decode("utf-8", errors="replace")


def display_path(path: str, home: Optional[str] = None) -> str:
    """Chemin affichable, abrégé par `~` seulement dans le dossier personnel."""
    base = (home or str(Path.home())).rstrip(os.sep)
    if base and (path == base or path.startswith(base + os.sep)):
        path = "~" + path[len(base):]
    return display_text(path)


@dataclass
class FolderEntry:
    name: str
    path: str
    is_dir: bool


def list_folder_sync(path: str, show_hidden: bool = False) -> tuple[list[FolderEntry], str]:
    """Liste les éléments visibles d'un dossier (dossiers d'abord) : (éléments, erreur).

    Les liens vers un dossier comptent comme des dossiers ; un lien illisible
    ou en boucle est traité comme un fichier.
    """
    entries: list[FolderEntry] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                if entry.name.startswith(".") and not show_hidden:
                    continue
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False
                entries.append(FolderEntry(entry.name, entry.path, is_dir))
    except PermissionError:
        return [], "Permission refusée"
    except FileNotFoundError:
        return [], "Dossier introuvable"
    except NotADirectoryError:
        return [], "Ce n'est pas un dossier"
    except OSError as exc:
        return [], f"Lecture impossible : {exc.strerror or exc}"
    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return entries, ""


class UsageStore:
    """Persiste la fréquence et la récence d'utilisation des résultats Spotlight."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or USAGE_PATH
        self._data: dict[str, dict[str, float]] = self._load()

    def _load(self) -> dict[str, dict[str, float]]:
        if self._path.is_file():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {}

    def save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def record(self, key: str) -> None:
        entry = self._data.get(key, {"count": 0.0, "ts": 0.0})
        entry["count"] = entry.get("count", 0.0) + 1.0
        entry["ts"] = time.time()
        self._data[key] = entry
        self.save()

    def bonus(self, key: str) -> int:
        entry = self._data.get(key)
        if not entry:
            return 0
        count = float(entry.get("count", 0.0))
        ts = float(entry.get("ts", 0.0))
        age_days = max(0.0, (time.time() - ts) / 86400.0)
        recency = 120.0 / (1.0 + age_days / 7.0)
        freq = min(count * 35.0, 280.0)
        return int(freq + recency)

    def recent_keys(self, prefix: str = "app:", limit: int = 5) -> list[str]:
        candidates = [
            (k, float(v.get("ts", 0.0)))
            for k, v in self._data.items()
            if k.startswith(prefix)
        ]
        candidates.sort(key=lambda pair: pair[1], reverse=True)
        return [k for k, _ in candidates[:limit]]


@dataclass
class IndexedFile:
    name: str
    path: str
    is_dir: bool
    lower_name: str


def split_hits(hits: list, room: int) -> tuple[list, list]:
    """Répartit `room` places entre dossiers et fichiers, l'ordre de pertinence étant gardé.

    Les fichiers ont la plus grande moitié ; la place qu'un groupe n'utilise pas va à l'autre.
    """
    folders = [hit for hit in hits if hit.is_dir]
    files = [hit for hit in hits if not hit.is_dir]
    kept = min(len(folders), max(room // 2, room - len(files)))
    return folders[:kept], files[: max(0, room - kept)]


class FileIndex:
    """Index léger des fichiers locaux (construit en arrière-plan)."""

    def __init__(self, root: Optional[str] = None, max_depth: int = 4, max_items: int = 25000) -> None:
        self.root = root or str(Path.home())
        self.max_depth = max_depth
        self.max_items = max_items
        self._entries: list[IndexedFile] = []
        self._lock = threading.Lock()
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    def rebuild(self, cancel_event: Optional[threading.Event] = None) -> int:
        collected: list[IndexedFile] = []
        root_depth = self.root.rstrip(os.sep).count(os.sep)

        for cur_root, dirs, files in os.walk(self.root, topdown=True):
            if cancel_event and cancel_event.is_set():
                return 0
            depth = cur_root.rstrip(os.sep).count(os.sep) - root_depth
            if depth >= self.max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in IGNORED_DIRS]

            for dname in dirs:
                collected.append(
                    IndexedFile(
                        name=dname,
                        path=os.path.join(cur_root, dname),
                        is_dir=True,
                        lower_name=dname.lower(),
                    )
                )
                if len(collected) >= self.max_items:
                    break

            for fname in files:
                if fname.startswith("."):
                    continue
                collected.append(
                    IndexedFile(
                        name=fname,
                        path=os.path.join(cur_root, fname),
                        is_dir=False,
                        lower_name=fname.lower(),
                    )
                )
                if len(collected) >= self.max_items:
                    break

            if len(collected) >= self.max_items:
                break

        with self._lock:
            self._entries = collected
            self._ready = True
        return len(collected)

    def rebuild_async(self, on_done: Optional[callable] = None) -> None:
        def worker() -> None:
            count = self.rebuild()
            if on_done is not None:
                on_done(count)

        threading.Thread(target=worker, daemon=True).start()

    def search(
        self,
        query: str,
        limit: int = 8,
        usage: Optional[UsageStore] = None,
    ) -> list[IndexedFile]:
        with self._lock:
            snapshot = list(self._entries)
        scored: list[tuple[int, IndexedFile]] = []
        for item in snapshot:
            base = relevant_score(query, item.lower_name)
            if base > 0:
                if usage is not None:
                    base += usage.bonus(f"file:{item.path}")
                scored.append((base, item))
        scored.sort(key=lambda pair: (-pair[0], not pair[1].is_dir, pair[1].lower_name))
        return [item for _, item in scored[:limit]]


# ---------------------------------------------------------------------------
# Conversions d'unités exactes (longueur, masse, données, température, temps)
# ---------------------------------------------------------------------------

_UNIT_GROUPS: list[dict[str, float]] = [
    # Longueurs (en mètres)
    {
        "mm": 0.001,
        "cm": 0.01,
        "m": 1.0,
        "km": 1000.0,
        "in": 0.0254,
        "inch": 0.0254,
        "ft": 0.3048,
        "mi": 1609.344,
        "mile": 1609.344,
        "miles": 1609.344,
    },
    # Masses (en grammes)
    {
        "mg": 0.001,
        "g": 1.0,
        "kg": 1000.0,
        "t": 1_000_000.0,
        "oz": 28.349523125,
        "lb": 453.59237,
        "lbs": 453.59237,
    },
    # Données binaires (en octets)
    {
        "o": 1.0,
        "b": 1.0,
        "ko": 1024.0,
        "kb": 1024.0,
        "mo": 1024.0**2,
        "mb": 1024.0**2,
        "go": 1024.0**3,
        "gb": 1024.0**3,
        "to": 1024.0**4,
        "tb": 1024.0**4,
    },
    # Temps (en secondes)
    {
        "s": 1.0,
        "sec": 1.0,
        "min": 60.0,
        "h": 3600.0,
        "j": 86400.0,
        "d": 86400.0,
    },
]

_TEMP_ALIASES = {
    "c": "c",
    "°c": "c",
    "celsius": "c",
    "f": "f",
    "°f": "f",
    "fahrenheit": "f",
    "k": "k",
    "kelvin": "k",
}

_CONV_RE = re.compile(
    r"^\s*(-?\d+(?:[.,]\d+)?)\s*([°a-zA-Z]+)\s+(?:in|to|en|vers|->)\s+([°a-zA-Z]+)\s*$",
    re.IGNORECASE,
)


def _fmt_conv(val: float) -> str:
    if abs(val - round(val)) < 1e-9 and abs(val) < 1e15:
        return str(int(round(val)))
    return f"{val:.6g}".replace(".", ",")


def convert_units(query: str) -> Optional[str]:
    """Convertit une unité simple (ex. `10 km en mi`, `100 c in f`, `2 go en mo`)."""
    m = _CONV_RE.match(query)
    if not m:
        return None
    val_str, src_raw, dst_raw = m.groups()
    try:
        value = float(val_str.replace(",", "."))
    except ValueError:
        return None
    src = src_raw.lower()
    dst = dst_raw.lower()

    # Températures
    if src in _TEMP_ALIASES and dst in _TEMP_ALIASES:
        s_t = _TEMP_ALIASES[src]
        d_t = _TEMP_ALIASES[dst]
        if s_t == "c":
            c = value
        elif s_t == "f":
            c = (value - 32.0) * 5.0 / 9.0
        else:
            c = value - 273.15
        if d_t == "c":
            out = c
        elif d_t == "f":
            out = c * 9.0 / 5.0 + 32.0
        else:
            out = c + 273.15
        return f"{_fmt_conv(out)} {dst_raw}"

    # Groupes proportionnels
    for group in _UNIT_GROUPS:
        if src in group and dst in group:
            base = value * group[src]
            out = base / group[dst]
            return f"{_fmt_conv(out)} {dst_raw}"

    return None
