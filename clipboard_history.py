"""
clipboard_history.py — Historique des textes copiés, gardé en mémoire uniquement.

GNOME ne laisse pas une application en arrière-plan lire le presse-papiers Wayland, mais
le recopie côté X11 : un thread y attend les changements, sans rien consommer entre deux.
Rien n'est écrit sur disque, et les copies marquées secrètes par un gestionnaire de mots
de passe sont ignorées.
"""

from __future__ import annotations

import re
import select
import threading
import time
from typing import Callable, Optional

MAX_ENTRIES = 40
MAX_CHARS = 100_000
SECRET_TARGETS = {"x-kde-passwordManagerHint", "application/x-nspasteboard-concealed-type"}

_KEYWORDS = ("presse-papiers", "presse papiers", "clipboard")
_MIN_KEYWORD = 6  # « presse », « clipbo »


def parse_clipboard_query(query: str) -> Optional[str]:
    """Filtre demandé après « presse-papiers », ou None si la recherche parle d'autre chose."""
    text = query.strip().lower()
    for word in _KEYWORDS:
        if text == word or text.startswith(word + " "):
            return text[len(word):].strip()
        if len(text) >= _MIN_KEYWORD and word.startswith(text):
            return ""
    return None


class ClipboardHistory:
    """Textes copiés, du plus récent au plus ancien, sans doublon."""

    def __init__(self) -> None:
        self._items: list[str] = []
        self._lock = threading.Lock()

    def add(self, text: str) -> None:
        if not text.strip() or len(text) > MAX_CHARS:
            return
        with self._lock:
            self._items = [text, *(t for t in self._items if t != text)][:MAX_ENTRIES]

    def search(self, words: str = "") -> list[str]:
        wanted = words.casefold().split()
        with self._lock:
            return [t for t in self._items if all(w in t.casefold() for w in wanted)]

    def clear(self) -> None:
        with self._lock:
            self._items = []


def one_line(text: str, limit: int = 120) -> str:
    """Résumé d'un texte sur une ligne."""
    flat = re.sub(r"\s+", " ", text[: limit * 4]).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def watch_clipboard(on_text: Callable[[str], None], enabled: Callable[[], bool]) -> bool:
    """Surveille le presse-papiers dans un thread. False sans X11 ni python3-xlib."""
    try:
        from Xlib import X, Xatom, display
        from Xlib.ext import xfixes

        conn = display.Display()
        if not conn.has_extension("XFIXES"):
            conn.close()
            return False
        conn.xfixes_query_version()
        window = conn.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        clip, prop = conn.get_atom("CLIPBOARD"), conn.get_atom("FILA_CLIPBOARD")
        targets, utf8 = conn.get_atom("TARGETS"), conn.get_atom("UTF8_STRING")
        conn.xfixes_select_selection_input(window, clip, xfixes.XFixesSetSelectionOwnerNotifyMask)
        conn.flush()
    except Exception:
        return False

    def ask(target: int):
        """Contenu du presse-papiers dans le format demandé, None s'il n'arrive pas à temps."""
        window.convert_selection(clip, target, prop, X.CurrentTime)
        conn.flush()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if not conn.pending_events():
                select.select([conn], [], [], 0.2)
                continue
            event = conn.next_event()
            if event.type == X.SelectionNotify and event.target == target:
                if event.property == X.NONE:
                    return None
                return window.get_full_property(prop, X.AnyPropertyType)
        return None

    def read() -> None:
        kinds = ask(targets)
        if kinds is None or kinds.property_type != Xatom.ATOM or utf8 not in kinds.value:
            return
        if any(conn.get_atom_name(atom) in SECRET_TARGETS for atom in kinds.value):
            return
        reply = ask(utf8)
        if reply is not None and reply.property_type == utf8:  # sinon : envoi par morceaux, trop gros
            data = reply.value
            on_text(data if isinstance(data, str) else bytes(data).decode("utf-8", "replace"))

    def loop() -> None:
        try:
            while True:
                event = conn.next_event()  # bloque jusqu'au prochain changement
                if event.type != X.SelectionNotify and enabled():
                    read()
        except Exception:
            return  # session X11 fermée

    threading.Thread(target=loop, daemon=True, name="presse-papiers").start()
    return True
