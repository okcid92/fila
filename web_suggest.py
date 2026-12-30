"""
web_suggest.py — Suggestions de recherche Google pour Spotlight (sans GTK).

Le texte tapé est envoyé à Google, sans compte ni cookie : l'appelant doit respecter
le réglage `web_suggestions` et ne jamais envoyer de chemin, de calcul ni de commande.
"""

from __future__ import annotations

import json
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

ENDPOINT = "https://suggestqueries.google.com/complete/search"
TIMEOUT = 3  # secondes
MAX_QUERY = 100
MAX_BYTES = 200_000
CACHE_ENTRIES = 200

_cache: "OrderedDict[str, list[Suggestion]]" = OrderedDict()


@dataclass(frozen=True)
class Suggestion:
    text: str
    url: str = ""  # adresse d'un site ; vide pour une recherche


def google_url(query: str) -> str:
    return "https://www.google.com/search?" + urlencode({"q": query})


def site_label(url: str) -> str:
    """« youtube.com » pour « https://www.youtube.com/ »."""
    parts = urlsplit(url)
    return parts.netloc.removeprefix("www.") + parts.path.rstrip("/")


def parse_suggestions(payload: str, query: str) -> list[Suggestion]:
    """Lit la réponse de Google : les sites d'abord, puis les recherches."""
    try:
        data = json.loads(payload)
        texts = data[1]
        extra = data[4] if len(data) > 4 else {}
        kinds = extra.get("google:suggesttype", [])
    except (ValueError, LookupError, TypeError, AttributeError):
        return []
    if not isinstance(texts, list) or not isinstance(kinds, list):
        return []
    sites, searches = [], []
    seen = {query.strip().casefold()}
    for i, text in enumerate(texts):
        if not isinstance(text, str) or not text.strip() or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        kind = kinds[i] if i < len(kinds) else "QUERY"
        if kind == "NAVIGATION":
            if text.startswith(("https://", "http://")) and urlsplit(text).netloc:
                sites.append(Suggestion(site_label(text), text))
        elif kind == "QUERY":
            searches.append(Suggestion(text))
    return sites + searches


def fetch_suggestions_sync(query: str) -> list[Suggestion]:
    """Suggestions pour `query`, liste vide hors ligne. À appeler hors du thread GTK."""
    query = query.strip()
    if not query or len(query) > MAX_QUERY:
        return []
    if query in _cache:
        return _cache[query]
    params = urlencode({"client": "chrome", "hl": "fr", "ie": "utf-8", "oe": "utf-8", "q": query})
    request = urllib.request.Request(f"{ENDPOINT}?{params}", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
            found = parse_suggestions(reply.read(MAX_BYTES).decode("utf-8", "replace"), query)
    except (OSError, ValueError):
        return []  # hors ligne : rien n'est gardé, la prochaine frappe réessaiera
    _cache[query] = found
    while len(_cache) > CACHE_ENTRIES:
        _cache.pop(next(iter(_cache)), None)
    return found
