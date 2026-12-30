"""
web_answers.py — Taux de change et définitions pour Spotlight (sans GTK).

Taux : open.er-api.com, téléchargés au plus deux fois par jour ; le montant n'est jamais
envoyé. Définitions : Wiktionnaire, seulement sur demande explicite (« def maison »).
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlencode

RATES_URL = "https://open.er-api.com/v6/latest/USD"
RATES_PATH = Path.home() / ".cache" / "fila" / "rates.json"
RATES_MAX_AGE = 12 * 3600
WIKI = "https://fr.wiktionary.org"
TIMEOUT = 5
MAX_BYTES = 3_000_000
MAX_SENSES = 4


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Fila/1.0 (application de bureau)"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
        data = json.loads(reply.read(MAX_BYTES))
    if not isinstance(data, dict):
        raise ValueError("réponse inattendue")
    return data


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.strip().casefold())
    return " ".join("".join(ch for ch in decomposed if not unicodedata.combining(ch)).split())


# ---------------------------------------------------------------------------
# Devises
# ---------------------------------------------------------------------------

_NAMES = {
    "USD": "$ us$ dollar dollars", "EUR": "€ euro euros", "GBP": "£", "JPY": "¥ yen yens", "CNY": "yuan yuans",
    "XOF": "fcfa cfa f.cfa", "GNF": "fg", "NGN": "₦ naira nairas", "GHS": "cedi cedis",
    "MAD": "dirham dirhams", "INR": "₹ roupie roupies", "BRL": "real reais", "RUB": "₽ rouble roubles",
    "TRY": "₺", "KRW": "₩ won",
}
_PHRASES = {"f cfa": "XOF", "franc cfa": "XOF", "francs cfa": "XOF", "franc guineen": "GNF", "francs guineens": "GNF",
            "franc suisse": "CHF", "francs suisses": "CHF", "livre sterling": "GBP", "livres sterling": "GBP",
            "dollar canadien": "CAD", "dollars canadiens": "CAD", "dollar us": "USD", "dollars us": "USD"}
_CODES = set("USD EUR GBP JPY CNY XOF XAF GNF NGN GHS MAD DZD TND EGP ZAR KES CHF CAD AUD NZD INR BRL RUB TRY KRW SEK NOK "
             "DKK PLN CZK HUF RON AED SAR QAR ILS MXN ARS SGD HKD THB VND IDR MYR PHP MRU GMD SLE LRD CDF RWF UGX TZS ETB".split())
_ALIASES = {word: code for code, words in _NAMES.items() for word in words.split()} | _PHRASES | {c.casefold(): c for c in _CODES}
_MONEY_RE = re.compile(r"^\s*(\d[\d\s\u202f\u00a0.,]*?)\s*([^\d\s.,][^\d]*?)\s+(?:en|vers|to|in)\s+(\D+?)\s*$", re.IGNORECASE)
_PREFIX_RE = re.compile(r"^\s*([$€£¥₦₹])\s*(\d[\d\s\u202f\u00a0.,]*?)(\s+(?:en|vers|to|in)\s+.*)$", re.IGNORECASE)


@dataclass(frozen=True)
class MoneyQuery:
    amount: float
    source: str
    target: str


def _number(text: str) -> Optional[float]:
    text = re.sub(r"\s", "", text)
    if "," in text and "." in text:  # le dernier séparateur est celui des décimales
        thousands = "," if text.rfind(".") > text.rfind(",") else "."
        text = text.replace(thousands, "")
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return None


def parse_money(query: str) -> Optional[MoneyQuery]:
    """« 100 $ en fcfa » → MoneyQuery(100, USD, XOF)."""
    query = _PREFIX_RE.sub(r"\2 \1\3", query)
    match = _MONEY_RE.match(query)
    if match is None:
        return None
    amount = _number(match[1])
    source, target = _ALIASES.get(_plain(match[2])), _ALIASES.get(_plain(match[3]))
    if amount is None or source is None or target is None:
        return None
    return MoneyQuery(amount, source, target)


def _read_rates(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data["rates"], dict) and float(data["fetched"]) else None
    except (OSError, ValueError, LookupError, TypeError):
        return None


def load_rates_sync(path: Optional[Path] = None) -> Optional[dict]:
    """Taux du jour, ou les derniers connus hors ligne. À appeler hors du thread GTK."""
    path = path or RATES_PATH
    known = _read_rates(path)
    if known is not None and 0 <= time.time() - known["fetched"] < RATES_MAX_AGE:
        return known
    try:
        data = _get_json(RATES_URL)
        fresh = {"fetched": time.time(), "updated": float(data["time_last_update_unix"]), "rates": dict(data["rates"])}
    except (OSError, ValueError, LookupError, TypeError):
        return known
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fresh), encoding="utf-8")
    except OSError:
        pass  # sera retéléchargé
    return fresh


def format_amount(value: float) -> str:
    text = f"{value:,.2f}" if abs(value) >= 0.01 or value == 0 else f"{value:.4g}"
    if text.endswith(".00"):
        text = text[:-3]
    return text.replace(",", "\u202f").replace(".", ",")


def currency_code(text: str) -> Optional[str]:
    """Code ISO d'une devise écrite en clair : « $ », « francs CFA », « eur »…"""
    return _ALIASES.get(_plain(text))


def convert_money_sync(query: MoneyQuery, path: Optional[Path] = None, rates: Optional[dict] = None) -> Optional[tuple[str, str]]:
    """(« 61 587 XOF », « Taux du … »), ou None sans taux disponible."""
    data = rates or load_rates_sync(path)
    try:
        value = query.amount / float(data["rates"][query.source]) * float(data["rates"][query.target])
        day = datetime.fromtimestamp(data["updated"]).strftime("%d/%m/%Y")
    except (TypeError, LookupError, ValueError, ZeroDivisionError):
        return None
    unit = "FCFA" if query.target in ("XOF", "XAF") else query.target
    return f"{format_amount(value)} {unit}", f"Taux du {day}, par Exchange Rate API"


# ---------------------------------------------------------------------------
# Définitions
# ---------------------------------------------------------------------------

_DEFINE_RE = re.compile(r"^\s*(?:def|déf|dico|définition|definition|définir|definir)\s+(?:de\s+|du\s+|d['’]\s*)?(\S.{0,60}?)\s*$", re.IGNORECASE)


def parse_definition(query: str) -> Optional[str]:
    match = _DEFINE_RE.match(query)
    return match[1] if match else None


def word_url(word: str) -> str:
    return f"{WIKI}/wiki/{quote(word.replace(' ', '_'))}"


class _SenseParser(HTMLParser):
    """Sens principaux d'un mot français : premier niveau des listes numérotées, sans les exemples."""

    def __init__(self) -> None:
        super().__init__()
        self.senses: list[tuple[str, str]] = []
        self._french = False
        self._heading: Optional[str] = None
        self._part = ""
        self._lists: list[str] = []
        self._text: Optional[list[str]] = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "h2":
            self._french = False
        if tag in ("h2", "h3"):
            self._heading = ""
        elif self._heading is not None and dict(attrs).get("id") == "fr":
            self._french = True
        elif tag in ("ol", "ul", "dl"):
            self._lists.append(tag)
        elif tag == "li" and self._lists == ["ol"]:
            self._flush()
            self._text = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h2", "h3"):
            if tag == "h3":
                self._part = (self._heading or "").strip()
            self._heading = None
        elif tag in ("ol", "ul", "dl") and self._lists:
            self._lists.pop()
            if not self._lists:
                self._flush()
        elif tag == "li" and self._lists == ["ol"]:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._heading is not None:
            self._heading += data
        elif self._text is not None and self._lists == ["ol"]:
            self._text.append(data)

    def _flush(self) -> None:
        if self._text is not None:
            sense = " ".join("".join(self._text).split())
            if sense and self._french:
                self.senses.append((self._part, sense))
        self._text = None


def parse_senses(html: str) -> list[tuple[str, str]]:
    parser = _SenseParser()
    parser.feed(html)
    return parser.senses[:MAX_SENSES]


def define_sync(word: str) -> Optional[list[tuple[str, str]]]:
    """[(nature, sens)], liste vide si le mot est inconnu, None hors ligne."""
    for form in dict.fromkeys((word, word.lower())):
        params = urlencode({"action": "query", "prop": "extracts", "format": "json", "formatversion": 2, "redirects": 1, "titles": form})
        try:
            pages = _get_json(f"{WIKI}/w/api.php?{params}")["query"]["pages"]
            senses = parse_senses(pages[0].get("extract") or "")
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            return None
        if senses:
            return senses
    return []
