"""
spotlight_extensions.py — Extensions de Spotlight, listées en tapant « > » (sans GTK).
"""

from __future__ import annotations

from dataclasses import dataclass

from units import CATEGORIES, plain


@dataclass(frozen=True)
class Extension:
    key: str
    label: str
    description: str
    icon: str
    placeholder: str
    keywords: str = ""


UNITS = "convertir"

EXTENSIONS: tuple[Extension, ...] = (
    Extension("presse", "Presse-papiers", "Retrouver un texte copié", "edit-paste-symbolic", "Filtrer les textes copiés", "clipboard copier historique"),
    Extension(UNITS, "Convertisseur", "Devises, distance, masse, volume, température…", "object-flip-horizontal-symbolic",
              "Que voulez-vous convertir ?", "conversion unites"),
    Extension("calcul", "Calculatrice", "Faire un calcul", "accessories-calculator-symbolic", "Exemple : 12 * (3 + 4)", "maths"),
    Extension("dico", "Dictionnaire", "Définition d'un mot", "accessories-dictionary-symbolic", "Tapez un mot", "definition mot wiktionnaire"),
    Extension("web", "Recherche Google", "Suggestions et recherche sur Internet", "web-browser-symbolic", "Rechercher sur Google", "internet"),
    Extension("terminal", "Commande", "Exécuter une commande dans le terminal", "utilities-terminal-symbolic", "Commande à exécuter", "shell"),
    Extension("systeme", "Actions système", "Verrouiller, mettre en veille, redémarrer, éteindre", "system-shutdown-symbolic", "Filtrer les actions", "ordinateur"),
)

# Une extension par catégorie d'unités, accessible depuis le convertisseur
UNIT_EXTENSIONS: tuple[Extension, ...] = tuple(
    Extension(f"{UNITS}:{c.key}", c.label, ", ".join(u.symbol for u in c.units[:6]), c.icon, f"Exemple : {c.example}",
              "monnaie argent change" if c.key == "devise" else "longueur" if c.key == "distance" else "poids" if c.key == "masse" else "")
    for c in CATEGORIES
)


def get_extension(key: str) -> Extension:
    return next(e for e in (*EXTENSIONS, *UNIT_EXTENSIONS) if e.key == key)


def _matches(extension: Extension, word: str) -> bool:
    names = plain(f"{extension.label} {extension.keywords}")
    return names.startswith(word) or any(name.startswith(word) for name in names.replace("-", " ").split())


def find_extensions(text: str, min_length: int = 0) -> list[Extension]:
    """Extensions dont le nom ou un mot-clé commence par `text` ; toutes si `text` est vide."""
    word = plain(text)
    if len(word) < min_length:
        return []
    if not word:
        return list(EXTENSIONS)
    return [e for e in (*EXTENSIONS, *UNIT_EXTENSIONS) if _matches(e, word)]


def find_categories(text: str) -> list[Extension]:
    word = plain(text)
    return [e for e in UNIT_EXTENSIONS if _matches(e, word)]
