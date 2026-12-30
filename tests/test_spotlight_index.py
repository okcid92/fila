"""Tests unitaires pour le moteur de recherche Spotlight (spotlight_index.py)."""

from __future__ import annotations

from pathlib import Path

from spotlight_index import FileIndex, UsageStore, convert_units, fuzzy_score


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
    assert convert_units("2 go en mo") == "2048 mo"
    assert convert_units("100 c in f") == "212 f"
    assert convert_units("32 f en c") == "0 c"
    assert convert_units("1 km en m") == "1000 m"
    assert convert_units("2 h in min") == "120 min"
    assert convert_units("10 km en kg") is None
    assert convert_units("bonjour") is None
