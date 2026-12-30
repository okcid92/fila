"""
quicklook.py — Fenêtre d'aperçu rapide inspirée de macOS Quick Look.

Fonctionnalités :
- Images (.png, .jpg, .jpeg, .webp, .svg, etc.) chargées en arrière-plan (GdkPixbuf → Gdk.Texture).
- Fichiers texte / code / scripts : Gtk.TextView en lecture seule (limité à 50 Ko, asynchrone).
- PDF : rendu de la 1re page via `pdftoppm` en arrière-plan (sans dépendance lourde).
- Audio / Vidéo : lecture intégrée via GTK4 `Gtk.Video`.
- Autres fichiers / dossiers : icône système, nom, taille, date, permissions et type MIME.
- Suit la sélection du Finder en direct lorsque la fenêtre reste ouverte.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

from finder_dialogs import window_controls
from file_ops import (
    format_mtime,
    format_permissions,
    format_size,
    get_file_gicon,
    get_mime_type,
    open_with_default_app,
)

MAX_TEXT_BYTES = 50 * 1024  # 50 Ko max pour éviter tout ralentissement

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".bmp", ".ico"}
AUDIO_EXTENSIONS = {".mp3", ".ogg", ".opus", ".wav", ".flac", ".m4a", ".aac"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".ogv"}
TEXT_EXTENSIONS = {
    ".txt", ".py", ".sh", ".bash", ".zsh", ".md", ".markdown", ".json", ".log",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml", ".html", ".htm",
    ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".c", ".h", ".cpp", ".hpp",
    ".rs", ".go", ".sql", ".csv", ".desktop", ".service", ".env", ".gitignore",
}


class QuickLookWindow(Gtk.Window):
    """Fenêtre flottante d'aperçu rapide centrée sur la fenêtre Finder parente."""

    def __init__(self, parent: Optional[Gtk.Window] = None, on_navigate: Optional[Callable[[int], None]] = None) -> None:
        super().__init__(
            title="Aperçu rapide",
            transient_for=parent,
            modal=False,
            default_width=780,
            default_height=560,
            destroy_with_parent=True,
        )
        self.add_css_class("quicklook-window")
        self._on_navigate = on_navigate

        self._current_path: Optional[str] = None
        self._load_token = 0
        self._active_media: Optional[Gtk.Video] = None
        self._temp_files: list[str] = []

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_child(root)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.add_css_class("quicklook-header")
        header.append(window_controls("close,maximize:"))
        self.set_titlebar(Gtk.WindowHandle(child=header))

        self._title_label = Gtk.Label(label="Aperçu rapide", xalign=0)
        self._title_label.add_css_class("quicklook-title")
        self._title_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self._title_label.set_hexpand(True)
        header.append(self._title_label)

        self._meta_label = Gtk.Label(label="", xalign=1)
        self._meta_label.add_css_class("meta-dim")
        header.append(self._meta_label)

        open_btn = Gtk.Button(label="Ouvrir", valign=Gtk.Align.CENTER)
        open_btn.add_css_class("push")
        open_btn.set_tooltip_text("Ouvrir avec l'application par défaut")
        open_btn.connect("clicked", self._on_open_clicked)
        header.append(open_btn)

        # Zone de contenu principale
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

        key_ctrl = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        self.connect("close-request", self._on_close_request)

    @property
    def current_path(self) -> Optional[str]:
        return self._current_path

    def _cleanup_temp(self) -> None:
        while self._temp_files:
            tf = self._temp_files.pop()
            try:
                if os.path.exists(tf):
                    os.unlink(tf)
            except OSError:
                pass

    def _stop_media(self) -> None:
        if self._active_media is not None:
            ms = self._active_media.get_media_stream()
            if ms is not None:
                ms.set_playing(False)
            self._active_media = None

    def _hide_window(self) -> None:
        self._stop_media()
        self._cleanup_temp()
        self.set_visible(False)

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        self._hide_window()
        return True

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval in (Gdk.KEY_space, Gdk.KEY_Escape):
            self._hide_window()
            return True
        # Les flèches parcourent la sélection du Finder, comme sur macOS
        step = {Gdk.KEY_Down: 1, Gdk.KEY_Right: 1, Gdk.KEY_Up: -1, Gdk.KEY_Left: -1}.get(keyval)
        if step is not None and self._on_navigate is not None:
            self._on_navigate(step)
            return True
        return False

    def _on_open_clicked(self, _btn: Gtk.Button) -> None:
        if not self._current_path:
            return
        ok, err = open_with_default_app(self._current_path)
        if not ok:
            self._meta_label.set_text(err)
            self._clear_content()
            self._show_message(err, is_error=True)

    def _clear_content(self) -> None:
        self._stop_media()
        child = self._content_container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._content_container.remove(child)
            child = nxt

    def _show_spinner(self, text: str = "Chargement…") -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, vexpand=True)
        spinner = Gtk.Spinner()
        spinner.start()
        lbl = Gtk.Label(label=text)
        lbl.add_css_class("empty-state-label")
        box.append(spinner)
        box.append(lbl)
        self._content_container.append(box)

    def preview_path(self, path: str, present: bool = True) -> None:
        """Charge et affiche l'aperçu du fichier ou dossier demandé."""
        self._current_path = path
        self._load_token += 1
        token = self._load_token
        self._cleanup_temp()

        p = Path(path)
        name = p.name or path
        self._title_label.set_text(name)
        self.set_title(f"Quick Look — {name}")
        self._clear_content()

        if not os.path.lexists(path):
            self._show_message("Élément introuvable ou supprimé.", is_error=True)
            self._meta_label.set_text("")
            if present:
                self.present()
            return

        try:
            st = os.stat(path)
        except PermissionError:
            self._show_message("Permission refusée pour lire cet élément.", is_error=True)
            self._meta_label.set_text("Accès refusé")
            if present:
                self.present()
            return
        except FileNotFoundError:
            self._show_message("Lien symbolique cassé.", is_error=True)
            self._meta_label.set_text("Lien cassé")
            if present:
                self.present()
            return

        if os.path.isdir(path):
            self._meta_label.set_text("Dossier")
            self._show_fallback_card(path, st, "inode/directory")
            if present:
                self.present()
            return

        ext = p.suffix.lower()
        mime = get_mime_type(path)
        self._meta_label.set_text(f"{format_size(st.st_size)}  •  {mime}")

        if ext in IMAGE_EXTENSIONS or mime.startswith("image/"):
            self._show_image_async(path, token)
        elif ext == ".pdf" or mime == "application/pdf":
            self._show_pdf_async(path, token, st, mime)
        elif ext in AUDIO_EXTENSIONS or ext in VIDEO_EXTENSIONS or mime.startswith(("audio/", "video/")):
            self._show_media(path)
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

        if present:
            self.present()

    def _show_message(self, text: str, is_error: bool = False) -> None:
        label = Gtk.Label(label=text, wrap=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        label.set_vexpand(True)
        label.add_css_class("permission-error-label" if is_error else "empty-state-label")
        self._content_container.append(label)

    def _show_image_async(self, path: str, token: int) -> None:
        self._show_spinner("Chargement de l'image…")

        def loader() -> None:
            pixbuf: Optional[GdkPixbuf.Pixbuf] = None
            err: Optional[str] = None
            try:
                # Limiter la taille décodée pour préserver la mémoire
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 1400, 1000, True)
            except Exception as exc:
                err = f"Impossible de décoder l'image : {exc}"
            GLib.idle_add(self._on_image_loaded, token, pixbuf, err)

        threading.Thread(target=loader, daemon=True).start()

    def _on_image_loaded(
        self,
        token: int,
        pixbuf: Optional[GdkPixbuf.Pixbuf],
        error: Optional[str],
    ) -> bool:
        if token != self._load_token:
            return False
        self._clear_content()
        if error or pixbuf is None:
            self._show_message(error or "Image illisible.", is_error=True)
            return False

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True, hexpand=True)
        card.add_css_class("quicklook-card")

        texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        picture = Gtk.Picture.new_for_paintable(texture)
        picture.set_can_shrink(True)
        picture.set_hexpand(True)
        picture.set_vexpand(True)
        if hasattr(Gtk, "ContentFit"):
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        card.append(picture)
        self._content_container.append(card)
        return False

    def _show_pdf_async(self, path: str, token: int, st: os.stat_result, mime: str) -> None:
        if not shutil.which("pdftoppm"):
            self._show_fallback_card(path, st, mime)
            return

        self._show_spinner("Rendu de la page 1 du PDF…")

        def renderer() -> None:
            out_png: Optional[str] = None
            err: Optional[str] = None
            try:
                with tempfile.NamedTemporaryFile(prefix="kali_ql_", suffix="", delete=False) as tf:
                    prefix = tf.name
                os.unlink(prefix)
                proc = subprocess.run(
                    ["pdftoppm", "-png", "-r", "140", "-f", "1", "-l", "1", "-singlefile", path, prefix],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                candidate = f"{prefix}.png"
                if proc.returncode == 0 and os.path.exists(candidate):
                    out_png = candidate
                else:
                    err = (proc.stderr or "Échec du rendu PDF").strip()
            except Exception as exc:
                err = f"Aperçu PDF indisponible : {exc}"
            GLib.idle_add(self._on_pdf_rendered, token, out_png, err, path, st, mime)

        threading.Thread(target=renderer, daemon=True).start()

    def _on_pdf_rendered(
        self,
        token: int,
        png_path: Optional[str],
        error: Optional[str],
        orig_path: str,
        st: os.stat_result,
        mime: str,
    ) -> bool:
        if token != self._load_token:
            if png_path and os.path.exists(png_path):
                try:
                    os.unlink(png_path)
                except OSError:
                    pass
            return False

        if png_path:
            self._temp_files.append(png_path)
            self._show_image_async(png_path, token)
        else:
            self._clear_content()
            self._show_fallback_card(orig_path, st, f"{mime} ({error or 'rendu indisponible'})")
        return False

    def _show_media(self, path: str) -> None:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, vexpand=True, hexpand=True)
        card.add_css_class("quicklook-card")
        video = Gtk.Video.new_for_filename(path)
        video.set_hexpand(True)
        video.set_vexpand(True)
        video.set_autoplay(False)
        self._active_media = video
        card.append(video)
        self._content_container.append(card)

    def _show_text_loading(self, path: str, token: int) -> None:
        self._show_spinner("Lecture du fichier…")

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
