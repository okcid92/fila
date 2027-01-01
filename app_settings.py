"""
app_settings.py — Réglages persistés de la suite (~/.config/fila/settings.json).

Sans dépendance GTK. Les valeurs inconnues ou invalides sont remplacées par les
valeurs par défaut : un fichier abîmé ne doit jamais empêcher le démarrage.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

from app_paths import CONFIG_DIR

SETTINGS_PATH = CONFIG_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "appearance": "auto",       # auto | light | dark
    "accent": "blue",
    "reduce_transparency": False,  # fenêtres opaques au lieu du verre (Liquid Glass)
    "view_mode": "icons",       # icons | list | columns | gallery
    "icon_size": 64,
    "sort_by": "name",          # name | kind | mtime | created | size | tags
    "sort_desc": False,
    "group_by": "none",         # none | kind | mtime | size | tags
    "folders_first": True,
    "show_hidden": False,
    "show_extensions": True,
    "show_sidebar": True,
    "show_path_bar": True,
    "show_status_bar": True,
    "show_preview": False,
    "show_menu_bar": False,
    "return_renames": False,    # Entrée renomme (macOS) au lieu d'ouvrir
    "web_suggestions": True,    # Spotlight : envoie le texte tapé à Google
    "clipboard_history": True,  # Spotlight : textes copiés, en mémoire seulement
    "new_tab_location": "home",  # home | current | recents
}

CHOICES: dict[str, tuple[str, ...]] = {
    "appearance": ("auto", "light", "dark"),
    "accent": ("blue", "purple", "pink", "red", "orange", "yellow", "green", "graphite"),
    "view_mode": ("icons", "list", "columns", "gallery"),
    "sort_by": ("name", "kind", "mtime", "created", "size", "tags"),
    "group_by": ("none", "kind", "mtime", "size", "tags"),
    "new_tab_location": ("home", "current", "recents"),
}

ICON_SIZE_RANGE = (32, 160)


def _is_valid(key: str, value: Any) -> bool:
    if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]):
        return False
    if key in CHOICES:
        return value in CHOICES[key]
    if key == "icon_size":
        return ICON_SIZE_RANGE[0] <= value <= ICON_SIZE_RANGE[1]
    return True


class AppSettings:
    """Dictionnaire validé et persisté, avec notification des changements."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or SETTINGS_PATH
        self._values = dict(DEFAULTS)
        self._listeners: list[Callable[[str, Any], None]] = []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            self._values.update({k: v for k, v in raw.items() if _is_valid(k, v)})

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def set(self, key: str, value: Any) -> None:
        if not _is_valid(key, value):
            raise ValueError(f"Réglage invalide : {key}={value!r}")
        if self._values[key] == value:
            return
        self._values[key] = value
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._values, indent=2), encoding="utf-8")
        except OSError:
            pass  # le réglage reste actif pour la session
        for listener in list(self._listeners):
            listener(key, value)

    def connect(self, listener: Callable[[str, Any], None]) -> None:
        self._listeners.append(listener)

    def disconnect(self, listener: Callable[[str, Any], None]) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)
