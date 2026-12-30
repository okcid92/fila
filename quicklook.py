"""
quicklook.py — Fenêtre d'aperçu rapide inspirée de macOS Quick Look.

Déclenchée par la touche Espace dans le Finder :
- Images (.png, .jpg, .jpeg, .webp, .svg, etc.) : Gtk.Picture redimensionnée.
- Texte / code / scripts : Gtk.TextView en lecture seule (limité à 50 Ko).
- Autres fichiers : icône système, nom, taille, date et type MIME.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from file_ops import (
    format_mtime,
    format_permissions,
    format_size,
    get_file_gicon,
    get_mime_type,
    open_with_default_app,
)

MAX_TEXT_BYTES = 50 * 1024  # 50 Ko max pour éviter tout ralentissement

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".svg",
    ".gif",
    ".bmp",
    ".ico",
}

TEXT_EXTENSIONS = {
    ".txt",
    ".py",
    ".sh",
    ".bash",
    ".zsh",
    ".md",
    ".markdown",
    ".json",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".js",
    ".mjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".rs",
    ".go",
    ".sql",
    ".csv",
    ".desktop",
    ".service",
    ".env",
    ".gitignore",
}


class QuickLookWindow(Gtk.Window):
    """Fenêtre flottante d'aperçu rapide centrée sur la fenêtre Finder parente."""

    def __init__(self, parent: Optional[Gtk.Window] = None, dark_theme: bool = False) -> None:
        super().__init__(
            title="Aperçu rapide",
            transient_for=parent,
            modal=False,
            default_width=760,
            default_height=540,
            destroy_with_parent=True,
        )
        self.add_css_class("quicklook-window")
        if dark_theme:
            self.add_css_class("dark-theme")

        self._current_path: Optional[str] = None
        self._load_token = 0

        # Désactiver la barre de titre native pour un style flottant épuré
        self.set_decorated(True)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(root)

        # Barre d'en-tête personnalisée
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.add_css_class("quicklook-header")
        root.append(header)

        self._title_label = Gtk.Label(label="Aperçu rapide", xalign=0)
        self._title_label.add_css_class("quicklook-title")
        self._title_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self._title_label.set_hexpand(True)
        header.append(self._title_label)

        self._meta_label = Gtk.Label(label="", xalign=1)
        self._meta_label.add_css_class("meta-dim")
        header.append(self._meta_label)

        open_btn = Gtk.Button(label="Ouvrir")
        open_btn.set_tooltip_text("Ouvrir avec l'application par défaut")
        open_btn.connect("clicked", self._on_open_clicked)
        header.append(open_btn)

        # Zone de contenu principale (remplacée dynamiquement selon le type)
        self._content_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            vexpand=True,
            hexpand=True,
        )
        self._content_container.set_margin_top(12)
        self._content_container.set_margin_bottom(12)
        self._content_container.set_margin_start(12)
        self._content_container.set_margin_end(12)
        root.append(self._content_container)

        # Raccourcis clavier : Espace ou Échap ferment l'aperçu
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        # Masquer au lieu de détruire pour un réaffichage instantané
        self.connect("close-request", self._on_close_request)

    @property
    def current_path(self) -> Optional[str]:
        return self._current_path

    def set_dark_theme(self, enabled: bool) -> None:
        if enabled:
            self.add_css_class("dark-theme")
        else:
            self.remove_css_class("dark-theme")

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self.set_visible(False)
        return True

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval in (Gdk.KEY_space, Gdk.KEY_Escape):
            self.set_visible(False)
            return True
        return False

    def _on_open_clicked(self, _btn: Gtk.Button) -> None:
        if self._current_path:
            open_with_default_app(self._current_path)

    def _clear_content(self) -> None:
        child = self._content_container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._content_container.remove(child)
            child = nxt

    def preview_path(self, path: str) -> None:
        """Charge et affiche l'aperçu du fichier ou dossier demandé."""
        self._current_path = path
        self._load_token += 1
        token = self._load_token

        p = Path(path)
        name = p.name or path
        self._title_label.set_text(name)
        self.set_title(f"Quick Look — {name}")
        self._clear_content()

        if not p.exists():
            self._show_message("Élément introuvable ou supprimé.", is_error=True)
            self._meta_label.set_text("")
            self.present()
            return

        try:
            st = p.stat()
        except PermissionError:
            self._show_message("Permission refusée pour lire cet élément.", is_error=True)
            self._meta_label.set_text("Accès refusé")
            self.present()
            return

        if p.is_dir():
            self._meta_label.set_text("Dossier")
            self._show_fallback_card(path, st, "inode/directory")
            self.present()
            return

        ext = p.suffix.lower()
        mime = get_mime_type(path)
        self._meta_label.set_text(f"{format_size(st.st_size)}  •  {mime}")

        if ext in IMAGE_EXTENSIONS or mime.startswith("image/"):
            self._show_image(path)
        elif ext in TEXT_EXTENSIONS or mime.startswith("text/") or mime in (
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-shellscript",
            "application/x-python",
        ):
            self._show_text_loading(path, token)
        else:
            self._show_fallback_card(path, st, mime)

        self.present()

    def _show_message(self, text: str, is_error: bool = False) -> None:
        label = Gtk.Label(label=text, wrap=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        label.set_vexpand(True)
        label.add_css_class("permission-error-label" if is_error else "empty-state-label")
        self._content_container.append(label)

    def _show_image(self, path: str) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        card.add_css_class("quicklook-card")

        picture = Gtk.Picture.new_for_filename(path)
        picture.set_can_shrink(True)
        picture.set_hexpand(True)
        picture.set_vexpand(True)
        if hasattr(Gtk, "ContentFit"):
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)

        card.append(picture)
        self._content_container.append(card)

    def _show_text_loading(self, path: str, token: int) -> None:
        spinner = Gtk.Spinner()
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        spinner.set_vexpand(True)
        spinner.start()
        self._content_container.append(spinner)

        def reader() -> None:
            truncated = False
            error_msg: Optional[str] = None
            text = ""
            try:
                file_size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    raw = fh.read(MAX_TEXT_BYTES)
                if file_size > MAX_TEXT_BYTES:
                    truncated = True
                text = raw.decode("utf-8", errors="replace")
            except PermissionError:
                error_msg = "Permission refusée pour lire ce fichier."
            except Exception as exc:
                error_msg = f"Impossible de lire le fichier : {exc}"

            GLib.idle_add(self._on_text_loaded, token, text, truncated, error_msg)

        threading.Thread(target=reader, daemon=True).start()

    def _on_text_loaded(
        self,
        token: int,
        text: str,
        truncated: bool,
        error_msg: Optional[str],
    ) -> bool:
        if token != self._load_token:
            return False

        self._clear_content()
        if error_msg:
            self._show_message(error_msg, is_error=True)
            return False

        wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, vexpand=True, hexpand=True)

        scrolled = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        text_view = Gtk.TextView()
        text_view.set_editable(False)
        text_view.set_cursor_visible(False)
        text_view.set_monospace(True)
        text_view.set_wrap_mode(Gtk.WrapMode.NONE)
        text_view.add_css_class("quicklook-text")
        text_view.get_buffer().set_text(text)

        scrolled.set_child(text_view)
        wrapper.append(scrolled)

        if truncated:
            notice = Gtk.Label(
                label="Aperçu limité aux 50 premiers Ko pour préserver la fluidité.",
                xalign=0,
            )
            notice.add_css_class("meta-dim")
            wrapper.append(notice)

        self._content_container.append(wrapper)
        return False

    def _show_fallback_card(self, path: str, st: os.stat_result, mime: str) -> None:
        card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            vexpand=True,
        )
        card.add_css_class("quicklook-card")
        card.set_size_request(420, -1)

        icon = Gtk.Image.new_from_gicon(get_file_gicon(path))
        icon.set_pixel_size(96)
        card.append(icon)

        name_lbl = Gtk.Label(label=Path(path).name or path, wrap=True, justify=Gtk.Justification.CENTER)
        name_lbl.add_css_class("preview-filename")
        card.append(name_lbl)

        grid = Gtk.Grid(column_spacing=14, row_spacing=6, halign=Gtk.Align.CENTER)
        rows = [
            ("Type", mime),
            ("Taille", format_size(st.st_size) if not os.path.isdir(path) else "—"),
            ("Modifié", format_mtime(st.st_mtime)),
            ("Permissions", format_permissions(st.st_mode)),
            ("Emplacement", os.path.dirname(path) or "/"),
        ]
        for idx, (key, val) in enumerate(rows):
            k_lbl = Gtk.Label(label=key, xalign=1)
            k_lbl.add_css_class("preview-key")
            v_lbl = Gtk.Label(label=val, xalign=0, wrap=True)
            v_lbl.add_css_class("preview-val")
            v_lbl.set_selectable(True)
            grid.attach(k_lbl, 0, idx, 1, 1)
            grid.attach(v_lbl, 1, idx, 1, 1)

        card.append(grid)
        self._content_container.append(card)
