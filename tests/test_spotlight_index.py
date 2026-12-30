"""Tests unitaires pour le moteur de recherche Spotlight (spotlight_index.py)."""

from __future__ import annotations

import os
from pathlib import Path

from spotlight_index import (
    FileIndex,
    UsageStore,
    display_path,
    display_text,
    fuzzy_score,
    list_folder_sync,
    match_path_entries,
    parse_path_query,
    relevant_score,
    split_hits,
)


def test_fuzzy_score_ranking() -> None:
    exact = fuzzy_score("firefox", "Firefox")
    prefix = fuzzy_score("fire", "Firefox ESR")
    substr = fuzzy_score("fox", "Firefox")
    subseq = fuzzy_score("ffx", "Firefox")
    miss = fuzzy_score("zzz", "Firefox")

    assert exact > prefix > substr > subseq > 0
    assert miss == 0


def test_usage_store_persists_and_boosts(tmp_path: Path) -> None:
    store_file = tmp_path / "usage.json"
    store = UsageStore(path=store_file)
    assert store.bonus("app:a") == 0

    store.record("app:a")
    store.record("app:a")
    store.record("app:b")

    reloaded = UsageStore(path=store_file)
    assert reloaded.bonus("app:a") > reloaded.bonus("app:b") > 0
    assert reloaded.recent_keys("app:", limit=2) == ["app:b", "app:a"]


def test_file_index_ignores_hidden_and_ranks(tmp_path: Path) -> None:
    (tmp_path / "rapport_2026.pdf").write_text("pdf")
    (tmp_path / "notes_rapport.txt").write_text("txt")
    hidden_dir = tmp_path / ".git"
    hidden_dir.mkdir()
    (hidden_dir / "rapport_hidden").write_text("hidden")

    idx = FileIndex(root=str(tmp_path), max_depth=3)
    count = idx.rebuild()
    assert idx.ready
    assert count == 2

    hits = idx.search("rapport")
    names = [h.name for h in hits]
    assert "rapport_2026.pdf" in names
    assert "notes_rapport.txt" in names
    assert "rapport_hidden" not in names
    assert names[0] == "rapport_2026.pdf"


def test_convert_units() -> None:
    from units import convert_units

    assert convert_units("2 go en mo") == "2048 Mo"
    assert convert_units("100 c in f") == "212 °F"
    assert convert_units("32 f en c") == "0 °C"
    assert convert_units("1 km en m") == "1000 m"
    assert convert_units("2 h in min") == "120 min"
    assert convert_units("10 km en kg") is None
    assert convert_units("bonjour") is None


def test_list_folder_skips_hidden_and_survives_bad_links(tmp_path: Path) -> None:
    for i in range(10):
        (tmp_path / f".cache{i}").mkdir()
    (tmp_path / "b_dossier").mkdir()
    (tmp_path / "a_fichier.txt").write_text("x", encoding="utf-8")
    (tmp_path / "c_lien").symlink_to(tmp_path / "b_dossier")
    (tmp_path / "boucle").symlink_to("boucle")

    entries, err = list_folder_sync(str(tmp_path))
    assert err == ""
    assert [(e.name, e.is_dir) for e in entries] == [
        ("b_dossier", True),
        ("c_lien", True),
        ("a_fichier.txt", False),
        ("boucle", False),
    ]


def test_list_folder_reports_missing_folder(tmp_path: Path) -> None:
    assert list_folder_sync(str(tmp_path / "absent")) == ([], "Dossier introuvable")


def test_display_helpers() -> None:
    assert display_text(os.fsdecode(b"caf\xe9.txt")) == "caf\ufffd.txt"
    assert display_path("/home/bob", home="/home/bob") == "~"
    assert display_path("/home/bob/Docs", home="/home/bob") == "~/Docs"
    assert display_path("/home/bobby", home="/home/bob") == "/home/bobby"


def test_relevant_score_drops_scattered_letters() -> None:
    assert relevant_score("pay", "netcat tcp/ip swiss army knife play") == 0
    assert relevant_score("vsc", "Visual Studio Code") > 0
    assert relevant_score("firefx", "firefox") > 0
    assert relevant_score("fire", "Firefox") > 0
    assert relevant_score("recette de crêpes", "Paramètres") == 0


def test_parse_path_query(tmp_path: Path) -> None:
    home = str(tmp_path)
    (tmp_path / "Documents").mkdir()
    parse = lambda q: parse_path_query(q, home)
    assert parse("/") == ("/", "")
    assert parse("/etc/hos") == ("/etc", "hos")
    assert parse("/etc/") == ("/etc", "")
    assert parse("//etc/hos") == ("/etc", "hos")
    assert parse("~") == (home, "")
    assert parse("~/Doc") == (home, "Doc")
    assert parse("Documents/a b") == (f"{home}/Documents", "a b")
    assert parse("'/etc/ho st'") == ("/etc", "ho st")
    assert parse("file:///tmp/a%20b") == ("/tmp", "a b")
    assert parse("/etc/..") == ("/", "")
    for other in ("firefox", "1/2", "km/h", "~bob", "", "> ls /tmp"):
        assert parse(other) is None


def test_match_path_entries_prefers_exact_then_prefix(tmp_path: Path) -> None:
    for name in ("mes notes", "notes.txt", "notes", ".notes"):
        (tmp_path / name).touch()
    entries, _err = list_folder_sync(str(tmp_path), show_hidden=True)
    assert [e.name for e in match_path_entries(entries, "notes")] == ["notes", "notes.txt", ".notes", "mes notes"]
    assert match_path_entries(entries, "zzz") == []


def test_split_hits_keeps_room_for_folders_and_files() -> None:
    from file_index import IndexHit

    folders = [IndexHit(f"d{i}", f"/d{i}", True) for i in range(9)]
    files = [IndexHit(f"f{i}", f"/f{i}", False) for i in range(9)]
    assert split_hits(folders + files, 5) == (folders[:2], files[:3])
    assert split_hits(folders + files[:1], 5) == (folders[:4], files[:1])
    assert split_hits(files, 5) == ([], files[:5])
    assert split_hits(folders, 5) == (folders[:5], [])
    assert split_hits(folders + files, 0) == ([], [])
