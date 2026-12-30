import json

import web_suggest
from web_suggest import Suggestion, fetch_suggestions_sync, google_url, parse_suggestions, site_label


def _reply(texts: list, kinds: list) -> str:
    return json.dumps(["q", texts, [], [], {"google:suggesttype": kinds}])


def test_sites_first_then_searches_without_the_query_itself() -> None:
    reply = _reply(["YouTube", "youtube music", "https://www.youtube.com/"], ["QUERY", "QUERY", "NAVIGATION"])
    assert parse_suggestions(reply, "youtube") == [
        Suggestion("youtube.com", "https://www.youtube.com/"), Suggestion("youtube music"),
    ]


def test_unexpected_replies_and_unsafe_links_are_ignored() -> None:
    for bad in ("", "<html>", "[]", "{}", "null", '["q", 3]', '["q", ["a"], [], [], 5]'):
        assert parse_suggestions(bad, "q") == []
    assert parse_suggestions(_reply(["file:///etc/passwd", "javascript:x"], ["NAVIGATION"] * 2), "q") == []


def test_urls() -> None:
    assert google_url("gazo & co é") == "https://www.google.com/search?q=gazo+%26+co+%C3%A9"
    assert site_label("https://www.youtube.com/feed/") == "youtube.com/feed"


def test_offline_gives_nothing_and_is_not_cached(monkeypatch) -> None:
    def offline(*_a, **_k):
        raise OSError("hors ligne")

    monkeypatch.setattr(web_suggest.urllib.request, "urlopen", offline)
    assert fetch_suggestions_sync("mot-hors-ligne") == []
    assert "mot-hors-ligne" not in web_suggest._cache
    assert fetch_suggestions_sync("x" * 101) == []
