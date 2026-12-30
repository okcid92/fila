"""
units.py — Conversions d'unités par catégorie (sans GTK).

Les devises sont une catégorie comme les autres pour l'affichage, mais leurs taux
viennent de `web_answers.py`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

MONEY = "devise"


@dataclass(frozen=True)
class Unit:
    symbol: str
    name: str
    factor: float = 1.0  # valeur dans l'unité de base de la catégorie
    aliases: tuple[str, ...] = ()
    offset: float = 0.0  # températures : base = valeur * factor + offset


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    icon: str
    example: str
    units: tuple[Unit, ...]


def _u(symbol: str, name: str, factor: float = 1.0, aliases: str = "", offset: float = 0.0) -> Unit:
    return Unit(symbol, name, factor, tuple(a.strip() for a in aliases.split(",") if a.strip()), offset)


CATEGORIES: tuple[Category, ...] = (
    Category(MONEY, "Devises", "x-office-spreadsheet-symbolic", "100 $", (
        _u("FCFA", "Franc CFA"), _u("EUR", "Euro"), _u("USD", "Dollar américain"), _u("GBP", "Livre sterling"),
        _u("GNF", "Franc guinéen"), _u("NGN", "Naira"), _u("MAD", "Dirham marocain"), _u("CAD", "Dollar canadien"),
        _u("CHF", "Franc suisse"), _u("CNY", "Yuan"), _u("JPY", "Yen"))),
    Category("distance", "Distance", "object-flip-horizontal-symbolic", "10 km", (
        _u("km", "Kilomètre", 1000, "kilometre"), _u("m", "Mètre", 1, "metre"), _u("cm", "Centimètre", 0.01, "centimetre"),
        _u("mm", "Millimètre", 0.001, "millimetre"), _u("mi", "Mile", 1609.344, "mile"), _u("yd", "Yard", 0.9144, "yard"),
        _u("ft", "Pied", 0.3048, "pied, pieds, feet, foot"), _u("in", "Pouce", 0.0254, "pouce, inch, inches"),
        _u("nmi", "Mille marin", 1852, "mille marin, milles marins"))),
    Category("masse", "Masse", "kms-units-mass-symbolic", "75 kg", (
        _u("kg", "Kilogramme", 1000, "kilo, kilogramme"), _u("g", "Gramme", 1, "gramme"), _u("mg", "Milligramme", 0.001, "milligramme"),
        _u("t", "Tonne", 1e6, "tonne"), _u("lb", "Livre", 453.59237, "lbs, livre"), _u("oz", "Once", 28.349523125, "once"))),
    Category("volume", "Volume", "kms-units-volume-symbolic", "2 L", (
        _u("L", "Litre", 1, "litre"), _u("cL", "Centilitre", 0.01, "centilitre"), _u("mL", "Millilitre", 0.001, "millilitre, cm3, cm³"),
        _u("m³", "Mètre cube", 1000, "m3, metre cube, metres cubes"), _u("gal", "Gallon américain", 3.785411784, "gallon"),
        _u("pt", "Pinte américaine", 0.473176473, "pinte"), _u("tasse", "Tasse (US)", 0.2365882365, "cup, cups"),
        _u("c.s.", "Cuillère à soupe", 0.015, "cas, cuillere a soupe, cuilleres a soupe"),
        _u("c.c.", "Cuillère à café", 0.005, "cac, cuillere a cafe, cuilleres a cafe"))),
    Category("temperature", "Température", "weather-clear-symbolic", "25 °C", (
        _u("°C", "Celsius", 1, "c", 273.15), _u("°F", "Fahrenheit", 5 / 9, "f", 459.67 * 5 / 9), _u("K", "Kelvin", 1, ""))),
    Category("surface", "Surface", "view-fullscreen-symbolic", "500 m²", (
        _u("m²", "Mètre carré", 1, "m2, metre carre, metres carres"), _u("km²", "Kilomètre carré", 1e6, "km2, kilometre carre, kilometres carres"),
        _u("ha", "Hectare", 1e4, "hectare"), _u("a", "Are", 100, "are"), _u("cm²", "Centimètre carré", 1e-4, "cm2"),
        _u("ac", "Acre", 4046.8564224, "acre"), _u("ft²", "Pied carré", 0.09290304, "ft2, pied carre, pieds carres"))),
    Category("vitesse", "Vitesse", "power-profile-performance-symbolic", "90 km/h", (
        _u("km/h", "Kilomètre par heure", 1 / 3.6, "kmh, kph"), _u("m/s", "Mètre par seconde", 1, "ms"),
        _u("mph", "Mile par heure", 0.44704, "mi/h"), _u("nd", "Nœud", 1852 / 3600, "noeud, kt, kn"))),
    Category("duree", "Durée", "alarm-symbolic", "3 h", (
        _u("s", "Seconde", 1, "sec, seconde"), _u("min", "Minute", 60, "minute, mn"), _u("h", "Heure", 3600, "heure"),
        _u("j", "Jour", 86400, "d, jour"), _u("sem", "Semaine", 604800, "semaine"), _u("an", "Année (365,25 jours)", 31557600, "annee, ans"))),
    Category("donnees", "Données", "drive-harddisk-symbolic", "2 Go", (
        _u("o", "Octet", 1, "b, octet"), _u("Ko", "Kilooctet", 1024, "kb"), _u("Mo", "Mégaoctet", 1024**2, "mb"),
        _u("Go", "Gigaoctet", 1024**3, "gb"), _u("To", "Téraoctet", 1024**4, "tb"))),
)

_NUMBER = r"-?\d[\d\s\u202f\u00a0]*(?:[.,]\d+)?"
_MEASURE_RE = re.compile(rf"^\s*({_NUMBER})\s*(.*?)\s*$")
_TARGET_RE = re.compile(r"^(.*?)\s+(?:en|vers|to|in|->)(?:\s+(.*))?$", re.IGNORECASE)


def plain(text: str) -> str:
    """Minuscules sans accents, espaces réduits."""
    decomposed = unicodedata.normalize("NFD", text.strip().casefold())
    return " ".join("".join(ch for ch in decomposed if not unicodedata.combining(ch)).split())


def category(key: str) -> Category:
    return next(c for c in CATEGORIES if c.key == key)


def find_unit(units: tuple[Unit, ...], text: str) -> Optional[Unit]:
    """Unité désignée exactement par son symbole, son nom ou un alias, singulier ou pluriel."""
    word = plain(text)
    for form in (word, word[:-1] if len(word) > 3 and word.endswith("s") else word):
        for unit in units:
            if form in (plain(unit.symbol), plain(unit.name), *unit.aliases):
                return unit
    return None


def matching_units(units: tuple[Unit, ...], text: str) -> list[Unit]:
    """Unités dont le symbole, le nom ou un alias commence par `text`."""
    word = plain(text)
    return [u for u in units if any(form.startswith(word) for form in (plain(u.symbol), plain(u.name), *u.aliases))]


def split_measure(text: str) -> Optional[tuple[float, str, str]]:
    """« 10 km en m » → (10, "km", "m"). Unité et cible peuvent être vides ; None sans nombre."""
    match = _MEASURE_RE.match(text)
    if match is None:
        return None
    value = float(re.sub(r"\s", "", match[1]).replace(",", "."))
    unit, target = match[2], ""
    parts = _TARGET_RE.match(unit)
    if parts is not None:
        unit, target = parts[1], parts[2] or ""
    return value, unit, target


def convert(value: float, source: Unit, target: Unit) -> float:
    return (value * source.factor + source.offset - target.offset) / target.factor


def format_number(value: float) -> str:
    """Nombre lisible : 4 décimales (6 chiffres sous 1), milliers séparés à partir de 10 000."""
    value = round(value, 4) if abs(value) >= 1 else float(f"{value:.6g}")
    if value and not 1e-6 <= abs(value) < 1e15:
        return f"{value:.6g}".replace(".", ",")
    text = f"{value:,.10f}".rstrip("0").rstrip(".") if value % 1 else f"{value:,.0f}"
    if abs(value) < 10_000:
        text = text.replace(",", "")
    text = text.replace(",", "\u202f").replace(".", ",")
    return "0" if text == "-0" else text


def convert_units(query: str) -> Optional[str]:
    """Convertit une mesure complète (ex. `10 km en mi`, `100 c in f`, `2 go en mo`)."""
    measure = split_measure(query)
    if measure is None or not measure[1] or not measure[2]:
        return None
    value, source_text, target_text = measure
    for group in CATEGORIES:
        if group.key == MONEY:
            continue
        source, target = find_unit(group.units, source_text), find_unit(group.units, target_text)
        if source is not None and target is not None:
            return f"{format_number(convert(value, source, target))} {target.symbol}"
    return None
