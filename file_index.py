"""
file_index.py — Index sur disque des noms de fichiers (SQLite + trigrammes).

Écrit par `file_indexer.py`, lu par Spotlight et par la recherche du Finder. Une
recherche prend quelques millisecondes, même avec plus d'un million d'éléments.
Aucune dépendance GTK.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from app_paths import DATA_DIR

INDEX_PATH = DATA_DIR / "index.db"
SCHEMA_VERSION = 1

# Dossiers indexés par leur nom seulement : leur contenu est généré ou téléchargé
SKIP_CONTENT = {".git", ".cache", ".venv", "venv", "__pycache__", "node_modules"}

# Étapes d'indexation, dans l'ordre
STAGE_USER, STAGE_HOME, STAGE_HIDDEN, STAGE_SYSTEM = 1, 2, 3, 4

_SCHEMA = f"""
CREATE TABLE dirs(
    id INTEGER PRIMARY KEY, path BLOB UNIQUE NOT NULL, stage INTEGER NOT NULL,
    hidden INTEGER NOT NULL, mtime INTEGER NOT NULL DEFAULT 0, scanned INTEGER NOT NULL DEFAULT 0);
CREATE INDEX dirs_todo ON dirs(stage, id) WHERE scanned = 0;
CREATE TABLE files(
    id INTEGER PRIMARY KEY, dir INTEGER NOT NULL, name BLOB NOT NULL, key TEXT NOT NULL, is_dir INTEGER NOT NULL);
CREATE INDEX files_dir ON files(dir);
CREATE VIRTUAL TABLE names USING fts5(key, content='files', content_rowid='id', tokenize='trigram');
CREATE TRIGGER files_ai AFTER INSERT ON files BEGIN
    INSERT INTO names(rowid, key) VALUES (new.id, new.key); END;
CREATE TRIGGER files_ad AFTER DELETE ON files BEGIN
    INSERT INTO names(names, rowid, key) VALUES ('delete', old.id, old.key); END;
PRAGMA user_version = {SCHEMA_VERSION};
"""


def fold(text: str) -> str:
    """Forme de comparaison d'un nom : minuscules, sans accents, toujours de l'UTF-8 valide."""
    if text.isascii():
        return text.lower()
    text = os.fsencode(text).decode("utf-8", "replace")
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def hidden_depth(path: str) -> int:
    """Nombre de dossiers cachés dans un chemin."""
    return path.count("/.")


def _under(path: bytes) -> tuple[bytes, bytes]:
    """Bornes [début, fin[ des chemins situés sous `path`."""
    base = path.rstrip(b"/")
    return base + b"/", base + b"0"  # « 0 » suit « / »


# ---------------------------------------------------------------------------
# Écriture (réservée à l'indexeur)
# ---------------------------------------------------------------------------


class IndexWriter:
    """Met l'index à jour dossier par dossier."""

    def __init__(self, path: Optional[Path] = None, skip: Callable[[str], bool] = lambda _p: False) -> None:
        self.path = Path(path or INDEX_PATH)
        self._skip = skip
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = self._open()

    def _open(self) -> sqlite3.Connection:
        try:
            return self._connect()
        except sqlite3.DatabaseError:
            # Index abîmé ou d'une autre version : il se reconstruit entièrement
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self.path}{suffix}").unlink(missing_ok=True)
            return self._connect()

    def _connect(self) -> sqlite3.Connection:
        # L'index révèle tous les noms de fichiers : lisible par son propriétaire seulement
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = NORMAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(_SCHEMA)
            elif version != SCHEMA_VERSION:
                raise sqlite3.DatabaseError("version d'index différente")
        except sqlite3.DatabaseError:
            db.close()
            raise
        return db

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def add_root(self, path: str, stage: int) -> None:
        """Ajoute un dossier à parcourir ; sans effet s'il est déjà connu."""
        self.db.execute(
            "INSERT OR IGNORE INTO dirs(path, stage, hidden) VALUES (?, ?, ?)",
            (os.fsencode(path), stage, hidden_depth(path)),
        )

    def next_pending(self, max_stage: int = STAGE_SYSTEM) -> Optional[tuple[str, int]]:
        """Prochain dossier jamais lu, par étape : (chemin, étape)."""
        row = self.db.execute(
            "SELECT path, stage FROM dirs WHERE scanned = 0 AND stage <= ? ORDER BY stage, id LIMIT 1", (max_stage,),
        ).fetchone()
        return (os.fsdecode(row[0]), row[1]) if row else None

    def known_dirs(self) -> Iterable[tuple[str, int, int]]:
        """Dossiers déjà lus, par étape : (chemin, étape, date connue)."""
        last_stage, last_id = 0, 0
        while True:
            rows = self.db.execute(
                "SELECT id, path, stage, mtime FROM dirs WHERE scanned = 1 AND (stage, id) > (?, ?) ORDER BY stage, id LIMIT 2000",
                (last_stage, last_id),
            ).fetchall()
            if not rows:
                return
            for ident, path, stage, mtime in rows:
                last_stage, last_id = stage, ident
                yield os.fsdecode(path), stage, mtime

    def remove_tree(self, path: str) -> None:
        """Oublie un dossier et tout son contenu."""
        raw = os.fsencode(path)
        low, high = _under(raw)
        ids = self.db.execute("SELECT id FROM dirs WHERE path = ? OR (path >= ? AND path < ?)", (raw, low, high)).fetchall()
        self.db.executemany("DELETE FROM files WHERE dir = ?", ids)
        self.db.executemany("DELETE FROM dirs WHERE id = ?", ids)

    def sync_dir(self, path: str) -> bool:
        """Relit un dossier connu et enregistre les différences. False s'il a disparu."""
        raw = os.fsencode(path)
        row = self.db.execute("SELECT id, stage FROM dirs WHERE path = ?", (raw,)).fetchone()
        if row is None:
            return False
        ident, stage = row
        try:
            info = os.lstat(path)
        except OSError:
            info = None
        if info is None or not stat.S_ISDIR(info.st_mode):
            self.remove_tree(path)
            return False
        found: dict[bytes, bool] = {}
        try:
            with os.scandir(raw) as entries:
                for entry in entries:
                    try:
                        found[entry.name] = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        found[entry.name] = False
        except PermissionError:
            pass  # dossier illisible : connu, mais vide
        except OSError:
            return True

        known = {
            (name, bool(is_dir)): fid
            for fid, name, is_dir in self.db.execute("SELECT id, name, is_dir FROM files WHERE dir = ?", (ident,))
        }
        for (name, is_dir), fid in known.items():
            if found.get(name) is not is_dir:
                self.db.execute("DELETE FROM files WHERE id = ?", (fid,))
                if is_dir:
                    self.remove_tree(os.path.join(path, os.fsdecode(name)))
        for name, is_dir in found.items():
            if (name, is_dir) in known:
                continue
            text = os.fsdecode(name)
            self.db.execute(
                "INSERT INTO files(dir, name, key, is_dir) VALUES (?, ?, ?, ?)", (ident, name, fold(text), is_dir),
            )
            child = os.path.join(path, text)
            if is_dir and text not in SKIP_CONTENT and not self._skip(child):
                self.add_root(child, STAGE_HIDDEN if text.startswith(".") and stage < STAGE_HIDDEN else stage)
        # Une date trop récente pourrait masquer un changement survenu dans le même instant
        mtime = info.st_mtime_ns if time.time_ns() - info.st_mtime_ns > 2_000_000_000 else 0
        self.db.execute("UPDATE dirs SET scanned = 1, mtime = ? WHERE id = ?", (mtime, ident))
        return True


# ---------------------------------------------------------------------------
# Lecture
# ---------------------------------------------------------------------------


@dataclass
class IndexHit:
    name: str
    path: str
    is_dir: bool


def _open_reader(path: Optional[Path]) -> Optional[sqlite3.Connection]:
    target = Path(path or INDEX_PATH)
    if not target.is_file():
        return None
    try:
        db = sqlite3.connect(f"{target.absolute().as_uri()}?mode=ro", uri=True, timeout=1)
        if db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            return db
        db.close()
    except sqlite3.Error:
        pass
    return None


def search_index(
    query: str,
    root: str = "/",
    limit: int = 50,
    show_hidden: bool = False,
    require_complete: bool = False,
    path: Optional[Path] = None,
    only_dirs: Optional[bool] = None,
) -> Optional[list[IndexHit]]:
    """Éléments sous `root` dont le nom contient tous les mots, du plus au moins pertinent.

    Renvoie None si l'index ne peut pas répondre : absent, `root` inconnu ou, avec
    `require_complete`, pas encore entièrement lu. `only_dirs` limite aux dossiers (True)
    ou aux fichiers (False). À appeler hors du thread GTK.
    """
    words = [fold(w) for w in query.split()]
    db = _open_reader(path)
    if db is None:
        return None
    with closing(db):
        try:
            return _search(db, words, root, limit, show_hidden, require_complete, only_dirs) if words else []
        except sqlite3.Error:
            return None


def _search(
    db: sqlite3.Connection, words: list[str], root: str, limit: int, show_hidden: bool, require_complete: bool,
    only_dirs: Optional[bool] = None,
) -> Optional[list[IndexHit]]:
    raw = os.fsencode(root)
    low, high = _under(raw)
    where, args = [], []
    if root != "/" or require_complete:
        if db.execute("SELECT 1 FROM dirs WHERE path = ? AND scanned = 1", (raw,)).fetchone() is None:
            return None
        if require_complete and db.execute(
            "SELECT 1 FROM dirs WHERE scanned = 0 AND path >= ? AND path < ? LIMIT 1", (low, high),
        ).fetchone():
            return None
    long_words = [w for w in words if len(w) >= 3]
    if long_words:
        source = "names JOIN files f ON f.id = names.rowid"
        where.append("names MATCH ?")
        args.append(" ".join('"{}"'.format(w.replace('"', '""')) for w in long_words))
    else:
        source = "files f"
    for word in words:
        if len(word) < 3:
            where.append("instr(f.key, ?) > 0")
            args.append(word)
    if root != "/":
        where.append("(d.path = ? OR (d.path >= ? AND d.path < ?))")
        args += [raw, low, high]
    if not show_hidden:
        # Seuls comptent les dossiers cachés situés sous `root`
        where.append("d.hidden = ? AND substr(f.key, 1, 1) != '.'")
        args.append(hidden_depth(root))
    if only_dirs is not None:
        where.append("f.is_dir = ?")
        args.append(int(only_dirs))
    text = " ".join(words)
    first = words[0]
    order = """
        CASE WHEN f.key = ? THEN 0 WHEN substr(f.key, 1, ?) = ? THEN 1
             WHEN instr(f.key, ' ' || ?) OR instr(f.key, '-' || ?) OR instr(f.key, '_' || ?) THEN 2 ELSE 3 END
        + CASE WHEN d.stage >= 3 THEN 2 ELSE 0 END, f.is_dir DESC, length(f.key), d.stage, f.key"""
    args += [text, len(first), first, first, first, first, limit]
    rows = db.execute(
        f"SELECT f.name, d.path, f.is_dir FROM {source} JOIN dirs d ON d.id = f.dir "
        f"WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?", args,
    )
    hits = []
    for name, folder, is_dir in rows:
        full = os.fsdecode(os.path.join(folder, name))
        if os.path.lexists(full):  # supprimé depuis la dernière vérification
            # L'index note un lien symbolique comme un fichier, même s'il mène à un dossier
            folder_link = not is_dir and os.path.islink(full) and os.path.isdir(full)
            hits.append(IndexHit(os.fsdecode(name), full, bool(is_dir) or folder_link))
    return hits


def index_status(path: Optional[Path] = None) -> Optional[tuple[int, int, int]]:
    """(éléments indexés, dossiers restant à lire, étape en cours), ou None sans index."""
    db = _open_reader(path)
    if db is None:
        return None
    with closing(db):
        try:
            count = db.execute("SELECT count(*) FROM files").fetchone()[0]
            todo, stage = db.execute("SELECT count(*), min(stage) FROM dirs WHERE scanned = 0").fetchone()
            return count, todo, stage or 0
        except sqlite3.Error:
            return None


_STAGE_NAMES = {1: "vos documents", 2: "le dossier personnel", 3: "les fichiers cachés", 4: "le système et les disques"}


def _thousands(number: int) -> str:
    return f"{number:,}".replace(",", "\u202f")


def progress_text(status: Optional[tuple[int, int, int]]) -> str:
    """Phrase affichée pendant l'indexation, vide quand elle est terminée."""
    if status is None:
        return "Indexation en cours : les fichiers apparaîtront bientôt"
    count, todo, stage = status
    if not todo:
        return ""
    return f"Indexation en cours ({_STAGE_NAMES.get(stage, 'fichiers')}) — {_thousands(count)} éléments déjà trouvables"


def status_text(path: Optional[Path] = None) -> str:
    """État de l'index en une phrase."""
    status = index_status(path)
    if status is None:
        return "Aucun index pour l'instant"
    count, todo, stage = status
    total = f"{_thousands(count)} éléments indexés"
    if not todo:
        return f"{total}, à jour"
    return f"{total}, en cours : {_STAGE_NAMES.get(stage, '')}"
