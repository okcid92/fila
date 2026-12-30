import os
import stat
import threading
import time
from pathlib import Path

import pytest

import file_indexer
from file_index import STAGE_HIDDEN, STAGE_HOME, STAGE_SYSTEM, STAGE_USER, IndexWriter, index_status, search_index
from file_indexer import Indexer, Watcher, duty_cycle


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    root = tmp_path / "home"
    for folder in ("Documents/Travail", "Projets/node_modules/lib", ".config/app"):
        (root / folder).mkdir(parents=True)
    (root / "Documents/Travail/Rapport été 2026.pdf").touch()
    (root / "Projets/rapport.txt").touch()
    (root / "Projets/node_modules/lib/rapport.js").touch()
    (root / ".config/app/rapport.conf").touch()
    return root


def make(home: Path, **kw) -> Indexer:
    return Indexer(home=str(home), whole_system=False, db_path=home.parent / "index.db", pace=False, **kw)


def names(home: Path, query: str, **kw) -> list[str]:
    hits = search_index(query, path=home.parent / "index.db", **kw)
    return [h.name for h in hits]


def scan(ix: Indexer) -> None:
    ix.sweep()
    ix.scan_pending()


def test_search_folds_accents_and_hides_hidden(home: Path) -> None:
    ix = make(home)
    scan(ix)
    assert names(home, "rapport") == ["rapport.txt", "Rapport été 2026.pdf"]
    assert names(home, "ETE rapport") == ["Rapport été 2026.pdf"]
    assert names(home, "20") == ["Rapport été 2026.pdf"]  # moins de trois lettres
    assert names(home, 'rap"port') == [] and names(home, "") == []
    assert "rapport.conf" in names(home, "rapport", show_hidden=True)
    assert names(home, "rapport", root=str(home / ".config")) == ["rapport.conf"]
    assert names(home, "rapport", root=str(home / "Documents")) == ["Rapport été 2026.pdf"]
    # Contenu généré : seul le dossier lui-même est connu
    assert names(home, "node_mod") == ["node_modules"]
    assert search_index("rapport", root=str(home / "Projets/node_modules"), path=ix.db_path) is None


def test_important_folders_come_first(home: Path) -> None:
    ix = make(home)
    ix.sweep()
    stages = []
    while (pending := ix.writer.next_pending()) is not None:
        stages.append(pending[1])
        ix.writer.sync_dir(pending[0])
        if len(stages) == 1:
            ix.writer.commit()
            assert pending[0].endswith("Documents")
            assert search_index("x", root=str(home), require_complete=True, path=ix.db_path) is None
    assert stages == sorted(stages) and {STAGE_USER, STAGE_HOME, STAGE_HIDDEN} <= set(stages)
    ix.writer.commit()
    assert search_index("rapport", root=str(home), require_complete=True, path=ix.db_path)
    assert index_status(ix.db_path)[1] == 0


def test_changes_are_followed_live(home: Path) -> None:
    ix = make(home)
    scan(ix)
    docs = home / "Documents"
    (docs / "nouveau.txt").touch()
    (docs / "Travail/Rapport été 2026.pdf").rename(docs / "Travail/bilan.pdf")
    (docs / "Lot").mkdir()
    (docs / "Lot/dedans.txt").touch()
    ix.process_changes(force=True)
    ix.scan_pending()
    assert names(home, "nouveau") == ["nouveau.txt"] and names(home, "dedans") == ["dedans.txt"]
    assert names(home, "bilan") == ["bilan.pdf"] and names(home, "été") == []

    # Un dossier renommé emporte son contenu, et reste surveillé sous son nouveau nom
    (docs / "Lot").rename(docs / "Archive")
    ix.process_changes(force=True)
    ix.scan_pending()
    (docs / "Archive/tardif.txt").touch()
    ix.process_changes(force=True)
    ix.writer.commit()
    assert [h.path for h in search_index("tardif", path=ix.db_path)] == [str(docs / "Archive/tardif.txt")]
    assert [h.path for h in search_index("dedans", path=ix.db_path)] == [str(docs / "Archive/dedans.txt")]


def test_sweep_catches_unwatched_changes_after_restart(home: Path) -> None:
    ix = make(home, watcher=Watcher(limit=0))
    scan(ix)
    ix.writer.close()
    (home / "Projets/ajout.txt").touch()
    (home / "Projets/rapport.txt").unlink()
    ix = make(home, watcher=Watcher(limit=0))
    scan(ix)
    assert names(home, "ajout") == ["ajout.txt"]
    raw = ix.writer.db.execute("SELECT count(*) FROM files WHERE key = 'rapport.txt'").fetchone()[0]
    assert raw == 0
    ix.writer.db.execute("INSERT INTO names(names) VALUES ('integrity-check')")


def test_deleted_file_is_not_returned_before_the_index_knows(home: Path) -> None:
    scan(make(home))
    (home / "Projets/rapport.txt").unlink()
    assert names(home, "rapport") == ["Rapport été 2026.pdf"]


def test_non_utf8_names_and_symlink_loops(home: Path) -> None:
    raw = os.fsencode(home / "Projets") + b"/caf\xe9-notes"
    os.mkdir(raw)
    open(raw + b"/fichier-rare.txt", "w").close()
    (home / "Projets/boucle").symlink_to(home)
    scan(make(home))
    hits = search_index("fichier-rare", path=home.parent / "index.db")
    assert [os.fsencode(h.path) for h in hits] == [raw + b"/fichier-rare.txt"]


def test_index_is_private_and_rebuilt_if_damaged(tmp_path: Path) -> None:
    db = tmp_path / "index.db"
    assert search_index("x", path=db) is None and index_status(db) is None
    db.write_bytes(b"pas une base" * 200)
    assert search_index("x", path=db) is None
    IndexWriter(db).close()
    assert index_status(db) == (0, 0, 0)
    db.unlink()
    IndexWriter(db).close()
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_duty_cycle_slows_down_when_busy_hot_or_on_battery() -> None:
    calm = duty_cycle(STAGE_USER, 0.2, 50, False)
    assert calm <= 0.25 and duty_cycle(STAGE_SYSTEM, 0.2, None, False) < calm
    assert duty_cycle(STAGE_USER, 1.5, 50, False) <= 0.08
    assert duty_cycle(STAGE_USER, 0.2, 72, False) <= 0.04
    assert duty_cycle(STAGE_USER, 0.2, 85, False) == 0.01
    assert duty_cycle(STAGE_SYSTEM, 0.2, 50, True) == 0.05


def test_running_service_picks_up_changes_while_idle(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(file_indexer, "SETTLE", 0.05)
    box: list[Indexer] = []

    def run() -> None:  # SQLite impose de tout faire dans le même thread
        box.append(make(home))
        box[0].run()

    thread = threading.Thread(target=run)
    thread.start()

    def wait_for(query: str, count: int) -> bool:
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if len(search_index(query, path=home.parent / "index.db") or []) == count:
                return True
            time.sleep(0.02)
        return False

    try:
        assert wait_for("rapport", 2)
        time.sleep(0.2)  # le service est maintenant au repos
        (home / "Documents/tout-neuf.txt").touch()
        assert wait_for("tout-neuf", 1)
        (home / "Documents/tout-neuf.txt").rename(home / "Documents/renomme.txt")
        assert wait_for("renomme", 1)
    finally:
        box[0].stopping = True
        thread.join(5)
    assert not thread.is_alive()


def test_folders_and_files_are_told_apart(home: Path) -> None:
    (home / "Documents/genre-dossier").mkdir()
    (home / "Documents/genre-fichier").write_text("x")
    (home / "Documents/genre-lien").symlink_to(home / "Documents/genre-dossier")
    ix = make(home)
    scan(ix)
    hits = {h.name: h.is_dir for h in search_index("genre", path=ix.db_path)}
    assert hits == {"genre-dossier": True, "genre-fichier": False, "genre-lien": True}
    assert [h.name for h in search_index("genre", path=ix.db_path, only_dirs=True)] == ["genre-dossier"]
    assert "genre-dossier" not in [h.name for h in search_index("genre", path=ix.db_path, only_dirs=False)]
