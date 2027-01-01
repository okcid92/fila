"""
finder_dialogs.py — Fenêtres secondaires façon macOS : lire les informations,
renommage par lot, réglages, confirmations et saisie d'un nom.
"""

from __future__ import annotations

import grp
import os
import pwd
import threading
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from app_settings import AppSettings
from file_extras import access_of, compute_batch_names, folder_size_sync, mode_with_access
from file_model import FileItem, kind_label
from file_index import status_text
from file_ops import format_mtime, format_size, run_async, run_command_in_terminal, split_filename_stem_suffix
from file_tags import TAG_CSS, TAGS
from finder_views import ThumbImage
from gdrive_rclone import SETUP_GUIDE, GuideAction, GuideStep
from theme import ACCENTS

CONTROLS_LAYOUT = "close,minimize,maximize:"


def window_controls(layout: str = CONTROLS_LAYOUT) -> Gtk.WindowControls:
    """Pastilles rouge, jaune et verte, à gauche."""
    controls = Gtk.WindowControls(side=Gtk.PackType.START, decoration_layout=layout, valign=Gtk.Align.CENTER)
    controls.add_css_class("mac-controls")
    return controls


def push_button(label: str, handler: Callable[[], object], css: str = "") -> Gtk.Button:
    btn = Gtk.Button(label=label)
    btn.add_css_class("push")
    if css:
        btn.add_css_class(css)
    btn.connect("clicked", lambda _b: handler())
    return btn


class MacDialog(Gtk.Window):
    """Fenêtre secondaire : barre de titre à pastille, contenu dans `self.body`."""

    def __init__(self, parent: Optional[Gtk.Window], title: str, width: int = 400, modal: bool = True) -> None:
        super().__init__(title=title, transient_for=parent, modal=modal, default_width=width, resizable=False)
        self.add_css_class("mac-window")
        bar = Gtk.CenterBox()
        bar.set_start_widget(window_controls("close:"))
        label = Gtk.Label(label=title, ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=36)
        label.add_css_class("quicklook-title")
        bar.set_center_widget(label)
        bar.set_size_request(-1, 34)
        bar.set_margin_start(8)
        handle = Gtk.WindowHandle(child=bar)
        self.set_titlebar(handle)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=8, margin_bottom=18, margin_start=20, margin_end=20)
        self.set_child(self.body)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

    def _on_key(self, _c: object, keyval: int, _code: int, _state: object) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def add_buttons(self, *buttons: Gtk.Button) -> None:
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=4)
        for btn in buttons:
            row.append(btn)
        self.body.append(row)


def confirm(
    parent: Gtk.Window, title: str, message: str, action: str, on_confirm: Callable[[], object], destructive: bool = False,
) -> None:
    dialog = MacDialog(parent, title, 380)
    dialog.body.append(Gtk.Label(label=message, wrap=True, xalign=0, max_width_chars=48))
    cancel = push_button("Annuler", dialog.close)
    ok = push_button(action, lambda: (dialog.close(), on_confirm()), "destructive-action" if destructive else "suggested-action")
    dialog.add_buttons(cancel, ok)
    dialog.present()
    (cancel if destructive else ok).grab_focus()


def show_message(parent: Gtk.Window, title: str, message: str) -> None:
    dialog = MacDialog(parent, title, 440)
    dialog.body.append(Gtk.Label(label=message, wrap=True, xalign=0, selectable=True, can_focus=False, max_width_chars=56))
    dialog.add_buttons(push_button("OK", dialog.close, "suggested-action"))
    dialog.present()


def ask_name(
    parent: Gtk.Window, title: str, prompt: str, initial: str, action: str, on_confirm: Callable[[str], object],
) -> None:
    dialog = MacDialog(parent, title, 380)
    dialog.body.append(Gtk.Label(label=prompt, xalign=0, wrap=True))
    entry = Gtk.Entry(text=initial)

    def submit(*_a: object) -> None:
        value = entry.get_text().strip()
        if value:
            dialog.close()
            on_confirm(value)

    entry.connect("activate", submit)
    dialog.body.append(entry)
    dialog.add_buttons(push_button("Annuler", dialog.close), push_button(action, submit, "suggested-action"))
    dialog.present()
    entry.grab_focus()
    entry.select_region(0, len(initial) if "://" in initial else len(split_filename_stem_suffix(initial)[0]))


def _section(title: str) -> Gtk.Label:
    label = Gtk.Label(label=title, xalign=0)
    label.add_css_class("preview-section")
    return label


# ---------------------------------------------------------------------------
# Lire les informations
# ---------------------------------------------------------------------------

class InfoWindow(MacDialog):
    """Informations, tags, application par défaut et permissions d'un élément local."""

    def __init__(self, parent: Gtk.Window, item: FileItem, on_toggle_tag: Callable[[list[str], str], None], on_error: Callable[[str], None]) -> None:
        super().__init__(parent, f"Infos sur {item.name}", 330, modal=False)
        self._item = item
        self._on_error = on_error
        self._cancel = threading.Event()
        self.connect("close-request", lambda _w: self._cancel.set())

        head = Gtk.Box(spacing=12)
        thumb = ThumbImage(56)
        thumb.show_item(item)
        head.append(thumb)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, spacing=2)
        name = Gtk.Label(label=item.name, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, max_width_chars=26)
        name.add_css_class("preview-filename")
        text.append(name)
        modified = Gtk.Label(label=f"Modifié le {format_mtime(item.mtime)}", xalign=0)
        modified.add_css_class("meta-dim")
        text.append(modified)
        head.append(text)
        self.body.append(head)

        self.body.append(self._tag_row(on_toggle_tag))

        self.body.append(_section("Général"))
        size_label = "Calcul…" if item.is_dir else f"{format_size(item.size)} ({item.size:,} octets)".replace(",", " ")
        self._size = self._grid([
            ("Type", kind_label(item)),
            ("Taille", size_label),
            ("Emplacement", os.path.dirname(item.path) or "/"),
            ("Création", format_mtime(item.created) if item.created else "—"),
            ("Modification", format_mtime(item.mtime)),
            *([("Original", os.path.realpath(item.path))] if item.is_symlink else []),
        ])["Taille"]
        if item.is_dir:
            threading.Thread(target=self._measure, daemon=True).start()

        if not item.is_dir:
            self._build_open_with()
        self._build_permissions()

    def _grid(self, rows: list[tuple[str, str]]) -> dict[str, Gtk.Label]:
        grid = Gtk.Grid(column_spacing=12, row_spacing=5)
        values: dict[str, Gtk.Label] = {}
        for i, (key, value) in enumerate(rows):
            k = Gtk.Label(label=key, xalign=1, yalign=0)
            k.add_css_class("preview-key")
            v = Gtk.Label(label=value, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, can_focus=False, max_width_chars=30)
            v.add_css_class("preview-val")
            grid.attach(k, 0, i, 1, 1)
            grid.attach(v, 1, i, 1, 1)
            values[key] = v
        self.body.append(grid)
        return values

    def _measure(self) -> None:
        total, items = folder_size_sync(self._item.path, self._cancel)
        if not self._cancel.is_set():
            GLib.idle_add(self._size.set_text, f"{format_size(total)} pour {items} élément(s)")

    def _tag_row(self, on_toggle_tag: Callable[[list[str], str], None]) -> Gtk.Widget:
        row = Gtk.Box(spacing=5)
        for tag, _css in TAGS:
            btn = tag_button(tag, tag in self._item.tags)

            def clicked(b: Gtk.Button, t: str = tag) -> None:
                on_toggle_tag([self._item.path], t)
                b.set_child(None if b.get_child() else Gtk.Image(icon_name="object-select-symbolic"))

            btn.connect("clicked", clicked)
            row.append(btn)
        return row

    def _build_open_with(self) -> None:
        mime = self._item.mime_type
        apps = Gio.AppInfo.get_all_for_type(mime)
        self.body.append(_section("Ouvrir avec"))
        if not apps:
            self.body.append(Gtk.Label(label="Aucune application compatible.", xalign=0))
            return
        default = Gio.AppInfo.get_default_for_type(mime, False)
        dropdown = Gtk.DropDown.new_from_strings([a.get_display_name() for a in apps])
        for i, app in enumerate(apps):
            if default is not None and app.equal(default):
                dropdown.set_selected(i)
        self.body.append(dropdown)

        def set_default() -> None:
            try:
                apps[dropdown.get_selected()].set_as_default_for_type(mime)
                button.set_label("Modifié")
            except GLib.Error as exc:
                self._on_error(f"Modification impossible : {exc.message}")

        button = push_button(f"Utiliser pour tous les « {kind_label(self._item)} »", set_default)
        button.set_halign(Gtk.Align.START)
        button.get_child().set_ellipsize(Pango.EllipsizeMode.END)
        self.body.append(button)

    def _build_permissions(self) -> None:
        path = self._item.path
        try:
            st = os.stat(path)
        except OSError:
            return
        self.body.append(_section("Partage et permissions"))

        def name_of(getter: Callable[[int], object], ident: int) -> str:
            try:
                return getter(ident)[0]  # type: ignore[index]
            except KeyError:
                return str(ident)

        editable = os.geteuid() in (0, st.st_uid)
        labels = ("Accès interdit", "Lecture seule", "Lecture et écriture")
        levels = ("none", "read", "write")
        grid = Gtk.Grid(column_spacing=12, row_spacing=5)
        for i, (who, label) in enumerate((
            ("user", f"{name_of(pwd.getpwuid, st.st_uid)} (propriétaire)"),
            ("group", f"{name_of(grp.getgrgid, st.st_gid)} (groupe)"),
            ("other", "Tout le monde"),
        )):
            grid.attach(Gtk.Label(label=label, xalign=0, hexpand=True), 0, i, 1, 1)
            dd = Gtk.DropDown.new_from_strings(list(labels))
            dd.set_selected(levels.index(access_of(st.st_mode, who)))
            dd.set_sensitive(editable)

            def changed(d: Gtk.DropDown, _p: object, w: str = who) -> None:
                try:
                    mode = os.stat(path).st_mode
                    if access_of(mode, w) != levels[d.get_selected()]:
                        os.chmod(path, mode_with_access(mode, w, levels[d.get_selected()], self._item.is_dir))
                except OSError as exc:
                    self._on_error(f"Permissions non modifiées : {exc.strerror}")

            dd.connect("notify::selected", changed)
            grid.attach(dd, 1, i, 1, 1)
        self.body.append(grid)


def tag_button(tag: str, active: bool) -> Gtk.Button:
    btn = Gtk.Button(tooltip_text=tag, valign=Gtk.Align.CENTER)
    btn.add_css_class("tag-toggle")
    btn.add_css_class(TAG_CSS[tag])
    if active:
        btn.set_child(Gtk.Image(icon_name="object-select-symbolic"))
    return btn


# ---------------------------------------------------------------------------
# Renommage par lot
# ---------------------------------------------------------------------------

class DriveGuideWindow(MacDialog):
    """Guide de connexion à Google Drive, une étape par page.

    `on_check(report)` relance la détection du Drive ; `report` affiche un problème dans le guide.
    """

    def __init__(self, parent: Gtk.Window, on_check: Callable[[Callable[[str], None]], object], problem: str = "") -> None:
        super().__init__(parent, "Connecter Google Drive", 580, modal=False)
        self._on_check = on_check
        self._index = 0
        self._progress = Gtk.Label(xalign=0)
        self._progress.add_css_class("meta-dim")
        self.body.append(self._progress)
        self._pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT, transition_duration=180)
        for i, step in enumerate(SETUP_GUIDE):
            self._pages.add_named(self._page(step), str(i))
        self.body.append(self._pages)
        self._status = Gtk.Label(xalign=0, wrap=True, max_width_chars=70)
        self._status.add_css_class("guide-status")
        self.body.append(self._status)
        self._back = push_button("Précédent", lambda: self._go(-1))
        self._check = push_button("Vérifier et ouvrir mon Drive", self._run_check)
        self._next = push_button("Suivant", lambda: self._go(1), "suggested-action")
        self.add_buttons(self._check, self._back, self._next)
        self._go(0)
        self._report(problem)

    def _page(self, step: GuideStep) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        title = Gtk.Label(label=step.title, xalign=0)
        title.add_css_class("guide-title")
        page.append(title)
        page.append(Gtk.Label(label=step.intro, use_markup=True, wrap=True, xalign=0, max_width_chars=70))
        for n, text in enumerate(step.points, 1):
            row = Gtk.Box(spacing=10)
            number = Gtk.Label(label=str(n), valign=Gtk.Align.START)
            number.add_css_class("guide-number")
            row.append(number)
            row.append(Gtk.Label(label=text, use_markup=True, wrap=True, xalign=0, hexpand=True, max_width_chars=66))
            page.append(row)
        if step.actions:
            buttons = Gtk.Box(spacing=8, margin_top=4)
            for action in step.actions:
                buttons.append(push_button(action.label, lambda a=action: self._run_action(a)))
            page.append(buttons)
        if step.note:
            note = Gtk.Label(label=step.note, wrap=True, xalign=0, max_width_chars=74)
            note.add_css_class("meta-dim")
            page.append(note)
        return page

    def _go(self, delta: int) -> None:
        last = len(SETUP_GUIDE) - 1
        self._index = max(0, min(last, self._index + delta))
        self._pages.set_visible_child_name(str(self._index))
        self._progress.set_text(f"Étape {self._index + 1} sur {last}" if self._index < last else "Aide")
        self._back.set_sensitive(self._index > 0)
        self._next.set_visible(self._index < last)
        final = self._index >= last - 1
        self._next.set_label("Un problème ?" if final else "Suivant")
        for btn, primary in ((self._check, final), (self._next, not final)):
            (btn.add_css_class if primary else btn.remove_css_class)("suggested-action")
        self._report("")

    def _report(self, message: str) -> None:
        self._status.set_text(message)
        self._status.set_visible(bool(message))
        self._check.set_sensitive(True)

    def _run_action(self, action: GuideAction) -> None:
        if action.kind == "copy":
            self.get_clipboard().set(action.value)
            self._report(f"Copié : {action.value}")
        elif action.kind == "terminal":
            ok, err = run_command_in_terminal(action.value)
            self._report("" if ok else err)
        else:
            try:
                Gio.AppInfo.launch_default_for_uri(action.value, None)
                self._report("")
            except GLib.Error:
                self._report(f"Impossible d'ouvrir le navigateur. Adresse : {action.value}")

    def _run_check(self) -> None:
        self._report("Recherche de votre Drive…")
        self._check.set_sensitive(False)
        self._on_check(self._report)


class BatchRenameDialog(MacDialog):
    MODES = (("replace", "Remplacer le texte"), ("add", "Ajouter du texte"), ("format", "Format : nom et numéro"))

    def __init__(self, parent: Gtk.Window, paths: list[str], on_confirm: Callable[[list[tuple[str, str]]], object]) -> None:
        super().__init__(parent, f"Renommer {len(paths)} éléments", 430)
        self._paths = paths
        self._on_confirm = on_confirm
        self._mode = Gtk.DropDown.new_from_strings([label for _k, label in self.MODES])
        self._text = Gtk.Entry(hexpand=True)
        self._replacement = Gtk.Entry(hexpand=True, placeholder_text="Remplacer par")
        self._position = Gtk.DropDown.new_from_strings(["après le nom", "avant le nom"])
        self._start = Gtk.SpinButton.new_with_range(0, 99999, 1)
        self._start.set_value(1)
        self.body.append(self._mode)
        row = Gtk.Box(spacing=8)
        for w in (self._text, self._replacement, self._position, self._start):
            row.append(w)
        self.body.append(row)
        self._example = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self._example.add_css_class("meta-dim")
        self.body.append(self._example)
        self._ok = push_button("Renommer", self._submit, "suggested-action")
        self.add_buttons(push_button("Annuler", self.close), self._ok)
        for w, signal in ((self._mode, "notify::selected"), (self._position, "notify::selected"),
                          (self._text, "changed"), (self._replacement, "changed"), (self._start, "value-changed")):
            w.connect(signal, self._update)
        self._update()

    def _names(self) -> list[str]:
        return compute_batch_names(
            [Path(p).name for p in self._paths],
            self.MODES[self._mode.get_selected()][0],
            self._text.get_text(),
            self._replacement.get_text(),
            "before" if self._position.get_selected() == 1 else "after",
            self._start.get_value_as_int(),
        )

    def _update(self, *_a: object) -> None:
        mode = self.MODES[self._mode.get_selected()][0]
        self._replacement.set_visible(mode == "replace")
        self._position.set_visible(mode != "replace")
        self._start.set_visible(mode == "format")
        self._text.set_placeholder_text({"replace": "Rechercher", "add": "Texte à ajouter", "format": "Nom"}[mode])
        names = self._names()
        self._example.set_text(f"Exemple : {names[0]}")
        self._ok.set_sensitive(names != [Path(p).name for p in self._paths])

    def _submit(self) -> None:
        pairs = [(p, os.path.join(os.path.dirname(p), n)) for p, n in zip(self._paths, self._names())]
        self.close()
        self._on_confirm(pairs)


# ---------------------------------------------------------------------------
# Réglages
# ---------------------------------------------------------------------------

class SettingsWindow(MacDialog):
    SWITCHES = (
        ("show_extensions", "Afficher les extensions de fichier"),
        ("show_hidden", "Afficher les fichiers cachés"),
        ("folders_first", "Garder les dossiers en haut"),
        ("return_renames", "Entrée renomme l'élément (comme sur Mac)"),
        ("show_path_bar", "Barre de chemin"),
        ("show_status_bar", "Barre d'état"),
        ("show_menu_bar", "Barre des menus dans la fenêtre"),
    )

    def __init__(self, parent: Gtk.Window, settings: AppSettings) -> None:
        super().__init__(parent, "Réglages", 460, modal=False)
        self._settings = settings

        self.body.append(_section("Apparence"))
        looks = self._group()
        self._row(looks, "Apparence", self._choice("appearance", (("auto", "Automatique"), ("light", "Clair"), ("dark", "Sombre"))))
        self._row(looks, "Couleur d'accentuation", self._accents())
        opaque = Gtk.Switch(active=settings["reduce_transparency"], valign=Gtk.Align.CENTER)
        opaque.set_tooltip_text("Remplace l'effet de verre par des fonds opaques")
        opaque.connect("notify::active", lambda s, _p: settings.set("reduce_transparency", s.get_active()))
        self._row(looks, "Réduire la transparence", opaque)

        self.body.append(_section("Finder"))
        general = self._group()
        self._row(general, "Un nouvel onglet affiche", self._choice(
            "new_tab_location", (("home", "Dossier personnel"), ("current", "Dossier actuel"), ("recents", "Récents"))))
        for key, label in self.SWITCHES:
            switch = Gtk.Switch(active=settings[key], valign=Gtk.Align.CENTER)
            switch.connect("notify::active", lambda s, _p, k=key: settings.set(k, s.get_active()))
            self._row(general, label, switch)

        self.body.append(_section("Recherche"))
        state = Gtk.Label(label="…")
        search = self._group()
        self._row(search, "Index des fichiers", state)
        web = Gtk.Switch(active=settings["web_suggestions"], valign=Gtk.Align.CENTER)
        web.set_tooltip_text("Le texte tapé dans Spotlight est envoyé à Google")
        web.connect("notify::active", lambda s, _p: settings.set("web_suggestions", s.get_active()))
        self._row(search, "Suggestions Google dans Spotlight", web)
        copies = Gtk.Switch(active=settings["clipboard_history"], valign=Gtk.Align.CENTER)
        copies.set_tooltip_text("Les textes copiés restent en mémoire jusqu'à la fermeture de Fila")
        copies.connect("notify::active", lambda s, _p: settings.set("clipboard_history", s.get_active()))
        self._row(search, "Historique du presse-papiers", copies)
        run_async(status_text, state.set_text)

    def _group(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("settings-group")
        self.body.append(box)
        return box

    @staticmethod
    def _row(group: Gtk.Box, label: str, control: Gtk.Widget) -> None:
        row = Gtk.Box(spacing=12)
        row.append(Gtk.Label(label=label, xalign=0, hexpand=True))
        row.append(control)
        group.append(row)

    def _choice(self, key: str, options: tuple[tuple[str, str], ...]) -> Gtk.DropDown:
        dd = Gtk.DropDown.new_from_strings([label for _k, label in options])
        keys = [k for k, _label in options]
        dd.set_selected(keys.index(self._settings[key]))
        dd.connect("notify::selected", lambda d, _p: self._settings.set(key, keys[d.get_selected()]))
        return dd

    def _accents(self) -> Gtk.Widget:
        row = Gtk.Box(valign=Gtk.Align.CENTER)
        buttons: dict[str, Gtk.Button] = {}

        def pick(name: str) -> None:
            self._settings.set("accent", name)
            for key, btn in buttons.items():
                btn.set_child(Gtk.Image(icon_name="object-select-symbolic") if key == name else None)

        for name, (label, light, _dark) in ACCENTS.items():
            btn = Gtk.Button(tooltip_text=label, valign=Gtk.Align.CENTER)
            btn.add_css_class("accent-dot")
            provider = Gtk.CssProvider()
            css = f"button.accent-dot {{ background: {light}; }}"
            provider.load_from_string(css) if hasattr(provider, "load_from_string") else provider.load_from_data(css, -1)
            btn.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
            btn.connect("clicked", lambda _b, n=name: pick(n))
            buttons[name] = btn
            row.append(btn)
        pick(self._settings["accent"])
        return row
