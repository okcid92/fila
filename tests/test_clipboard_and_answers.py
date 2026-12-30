import json
import time
from pathlib import Path

import pytest

import web_answers
from clipboard_history import MAX_CHARS, MAX_ENTRIES, ClipboardHistory, one_line, parse_clipboard_query
from web_answers import MoneyQuery, convert_money_sync, format_amount, parse_definition, parse_money, parse_senses, word_url


def test_clipboard_keeps_recent_unique_texts() -> None:
    history = ClipboardHistory()
    for text in ("un", "deux", "un", "  ", "x" * (MAX_CHARS + 1)):
        history.add(text)
    assert history.search() == ["un", "deux"]
    assert history.search("DEU") == ["deux"]
    for i in range(MAX_ENTRIES + 5):
        history.add(f"t{i}")
    assert len(history.search()) == MAX_ENTRIES
    history.clear()
    assert history.search() == []


def test_clipboard_query() -> None:
    assert parse_clipboard_query("presse") == parse_clipboard_query("Presse-papiers") == ""
    assert parse_clipboard_query("presse-papiers bon jour") == "bon jour"
    assert parse_clipboard_query("press") is None
    assert parse_clipboard_query("presse agrumes") is None
    assert one_line("a\n  b\tc") == "a b c"
    assert len(one_line("mot " * 100)) == 120


@pytest.mark.parametrize("query, expected", [
    ("100 $ en fcfa", MoneyQuery(100, "USD", "XOF")),
    ("$100 en €", MoneyQuery(100, "USD", "EUR")),
    ("1 000,50 euros en francs CFA", MoneyQuery(1000.5, "EUR", "XOF")),
    ("1,000.50 usd to gnf", MoneyQuery(1000.5, "USD", "GNF")),
    ("50€ en dollars", MoneyQuery(50, "EUR", "USD")),
    ("10 km en mi", None), ("100 $", None), ("rapport en pdf", None), ("3 livres en cours", None),
])
def test_parse_money(query: str, expected) -> None:
    assert parse_money(query) == expected


def test_convert_money_uses_cache_and_survives_offline(tmp_path: Path, monkeypatch) -> None:
    def offline(_url: str) -> dict:
        raise OSError("hors ligne")

    monkeypatch.setattr(web_answers, "_get_json", offline)
    cache = tmp_path / "c" / "rates.json"
    query = MoneyQuery(100, "USD", "XOF")
    assert convert_money_sync(query, cache) is None
    monkeypatch.setattr(web_answers, "_get_json", lambda _u: {"time_last_update_unix": 1798588952, "rates": {"USD": 1, "XOF": 615.8672}})
    text, source = convert_money_sync(query, cache)
    assert text == "61\u202f586,72 FCFA" and "Exchange Rate API" in source
    old = json.loads(cache.read_text())
    old["fetched"] = time.time() - 10 * 86400
    cache.write_text(json.dumps(old))
    monkeypatch.setattr(web_answers, "_get_json", offline)
    assert convert_money_sync(query, cache)[0] == text  # derniers taux connus
    assert format_amount(2.0) == "2" and format_amount(0.00123) == "0,00123"


def test_definitions() -> None:
    assert parse_definition("def maison") == "maison"
    assert parse_definition("Définition de l'eau") == "l'eau"
    assert parse_definition("définition d'arbre") == "arbre"
    assert parse_definition("default") is None and parse_definition("def") is None
    assert word_url("pomme de terre") == "https://fr.wiktionary.org/wiki/pomme_de_terre"
    html = """<h2><span id="fr">Français</span></h2><h3><span>Étymologie</span></h3><dl><dd>Du latin</dd></dl>
    <h3><span id="fr-nom-1">Nom commun</span></h3><ol><li><i>(Construction)</i> Bâtiment.<ul><li>Exemple.</li></ul></li>
    <li>Famille.<ol><li>Sous-sens</li></ol></li></ol>
    <h2><span id="en">Anglais</span></h2><h3>Nom</h3><ol><li>Autre langue</li></ol>"""
    assert parse_senses(html) == [("Nom commun", "(Construction) Bâtiment."), ("Nom commun", "Famille.")]


def test_lock_command_depends_on_the_desktop(monkeypatch) -> None:
    import spotlight_window

    monkeypatch.setattr(spotlight_window.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert "org.gnome.ScreenSaver.Lock" in spotlight_window.lock_command("ubuntu:GNOME")
    assert spotlight_window.lock_command("XFCE") == ["xflock4"]
    monkeypatch.setattr(spotlight_window.shutil, "which", lambda _name: None)
    assert spotlight_window.lock_command("XFCE") == spotlight_window.lock_command("") == ["loginctl", "lock-session"]
