"""
git_history_window.py — Fenêtre « Commits récents » : liste par jour et détail d'un commit.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from finder_dialogs import MacDialog, push_button
from git_integration import Commit, CommitDetail, commit_detail_async, recent_commits_async

PAGE_SIZE = 30
MONTHS = (
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
)


def day_label(day: date, today: date) -> str:
    if day == today:
        return "Aujourd'hui"
    if day == today - timedelta(days=1):
        return "Hier"
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def _label(text: str, css: str = "", **props: object) -> Gtk.Label:
    label = Gtk.Label(label=text, xalign=0, **props)
    if css:
        label.add_css_class(css)
    return label


class GitHistoryWindow(MacDialog):
    """Lecture seule : aucune commande lancée d'ici ne modifie le dépôt."""

    def __init__(self, parent: Gtk.Window, repo_root: str, branch: str) -> None:
        super().__init__(parent, f"Commits récents — {branch}", 720, modal=False)
        self.set_resizable(True)
        self.set_default_size(720, 600)
        self._repo = repo_root
        self._commits: list[Commit] = []
        self._last_day: Optional[date] = None
        self._load_token = 0
        self.connect("close-request", self._on_close)

        self._stack = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.body.append(self._stack)
        self._stack.add_named(self._build_list(), "list")
        self._stack.add_named(self._build_detail(), "detail")
        self._load_more()

    # -- Liste ---------------------------------------------------------------

    def _build_list(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._list.add_css_class("disk-list")
        self._list.connect("row-activated", self._on_row_activated)
        page.append(Gtk.ScrolledWindow(child=self._list, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        self._message = _label("Chargement…", "meta-dim", wrap=True)
        page.append(self._message)
        self._more = push_button("Afficher plus", self._load_more)
        self._more.set_halign(Gtk.Align.CENTER)
        self._more.set_visible(False)
        page.append(self._more)
        return page

    def _load_more(self) -> None:
        self._more.set_sensitive(False)
        # Toujours depuis le même commit : un pull entre deux pages ne décale pas la liste
        start = self._commits[0].sha if self._commits else "HEAD"
        recent_commits_async(self._repo, start, len(self._commits), PAGE_SIZE, self._on_commits)

    def _on_commits(self, commits: list[Commit], has_more: bool, error: str) -> None:
        self._more.set_sensitive(True)
        if error:
            self._message.set_text(error)
            self._message.set_visible(True)
            self._more.set_visible(bool(self._commits))
            return
        today = date.today()
        for commit in commits:
            day = datetime.fromtimestamp(commit.timestamp).date()
            if day != self._last_day:
                self._last_day = day
                header = Gtk.ListBoxRow(activatable=False, selectable=False, can_focus=False)
                header.set_child(_label(day_label(day, today), "sidebar-section-title"))
                self._list.append(header)
            self._list.append(self._commit_row(commit))
        self._commits += commits
        self._more.set_visible(has_more)
        self._message.set_text("Aucun commit dans ce dépôt.")
        self._message.set_visible(not self._commits)

    def _commit_row(self, commit: Commit) -> Gtk.ListBoxRow:
        box = Gtk.Box(spacing=8)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        texts.append(_label(commit.subject or "(sans message)", ellipsize=Pango.EllipsizeMode.END, tooltip_text=commit.subject))
        when = datetime.fromtimestamp(commit.timestamp).strftime("%H:%M")
        texts.append(_label(f"{commit.author} · {when}", "meta-dim", ellipsize=Pango.EllipsizeMode.END))
        box.append(texts)
        box.append(_label(commit.sha[:7], "commit-sha"))
        box.append(self._copy_button(commit.sha))
        row = Gtk.ListBoxRow(child=box)
        row._commit = commit  # type: ignore[attr-defined]
        return row

    def _copy_button(self, sha: str) -> Gtk.Button:
        btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copier l'identifiant du commit", valign=Gtk.Align.CENTER)
        btn.add_css_class("flat")

        def copy(_b: Gtk.Button) -> None:
            self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(sha))
            btn.set_icon_name("object-select-symbolic")

            def restore() -> bool:
                btn.set_icon_name("edit-copy-symbolic")
                return False

            GLib.timeout_add(1200, restore)

        btn.connect("clicked", copy)
        return btn

    # -- Détail --------------------------------------------------------------

    def _build_detail(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        head = Gtk.Box(spacing=8)
        self._back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Retour aux commits", valign=Gtk.Align.START)
        self._back.add_css_class("flat")
        self._back.connect("clicked", lambda _b: self._show_list())
        head.append(self._back)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self._subject = _label("", "preview-section", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
        self._meta = _label("", "meta-dim", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, can_focus=False)
        texts.append(self._subject)
        texts.append(self._meta)
        head.append(texts)
        page.append(head)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._body_label = _label("", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, can_focus=False)
        content.append(self._body_label)
        self._summary = _label("", "meta-dim")
        content.append(self._summary)
        self._files = _label("", "commit-files", wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True, can_focus=False)
        content.append(self._files)
        page.append(Gtk.ScrolledWindow(
            child=content, hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True, max_content_height=190,
        ))

        self._diff = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, left_margin=8, right_margin=8, top_margin=6, bottom_margin=6)
        self._diff.add_css_class("commit-diff")
        buf = self._diff.get_buffer()
        # Fonds translucides : lisibles en clair comme en sombre, le texte garde @fg
        for name, color in (("add", "rgba(46,160,67,0.20)"), ("del", "rgba(248,81,73,0.20)"), ("hunk", "rgba(56,139,253,0.18)")):
            buf.create_tag(name, paragraph_background=color)
        buf.create_tag("file", weight=Pango.Weight.BOLD, paragraph_background="rgba(128,128,128,0.22)")
        page.append(Gtk.ScrolledWindow(child=self._diff, vexpand=True))
        return page

    def _on_row_activated(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        commit = getattr(row, "_commit", None)
        if commit is None:
            return
        self._load_token += 1
        token = self._load_token
        when = datetime.fromtimestamp(commit.timestamp)
        self._subject.set_text(commit.subject or "(sans message)")
        self._meta.set_text(f"{commit.author} · {day_label(when.date(), date.today())} à {when:%H:%M} · {commit.sha}")
        self._body_label.set_text(commit.body)
        self._body_label.set_visible(bool(commit.body))
        self._summary.set_text("Chargement…")
        self._files.set_text("")
        self._diff.get_buffer().set_text("")
        self._stack.set_visible_child_name("detail")
        self._back.grab_focus()

        def on_detail(detail: Optional[CommitDetail], error: str) -> None:
            if token == self._load_token:
                self._show_detail(detail, error)

        commit_detail_async(self._repo, commit.sha, on_detail)

    def _show_detail(self, detail: Optional[CommitDetail], error: str) -> None:
        if detail is None:
            self._summary.set_text(error)
            return
        count = len(detail.files)
        plural = "s" if count > 1 else ""
        added = sum(f.added or 0 for f in detail.files)
        removed = sum(f.removed or 0 for f in detail.files)
        self._summary.set_text(f"{count} fichier{plural} modifié{plural} · +{added} −{removed}")
        lines = [
            f"{f.path}   " + ("binaire" if f.added is None else f"+{f.added} −{f.removed}")
            for f in detail.files[:200]
        ]
        if count > 200:
            lines.append(f"… et {count - 200} autres")
        self._files.set_text("\n".join(lines))

        buf = self._diff.get_buffer()
        in_hunk = False
        for line in detail.diff.splitlines():
            if line.startswith("diff --git "):
                in_hunk, tag = False, "file"
            elif line.startswith("@@"):
                in_hunk, tag = True, "hunk"
            elif in_hunk and line[:1] in ("+", "-"):
                tag = "add" if line[0] == "+" else "del"
            else:
                tag = ""
            if tag:
                buf.insert_with_tags_by_name(buf.get_end_iter(), line + "\n", tag)
            else:
                buf.insert(buf.get_end_iter(), line + "\n")
        if detail.truncated:
            buf.insert(buf.get_end_iter(), "\n… Suite non affichée : ce commit est trop volumineux.\n")

    def _show_list(self) -> None:
        self._load_token += 1
        self._stack.set_visible_child_name("list")

    def _on_key(self, controller: object, keyval: int, code: int, state: object) -> bool:
        if keyval == Gdk.KEY_Escape and self._stack.get_visible_child_name() == "detail":
            self._show_list()
            return True
        return super()._on_key(controller, keyval, code, state)

    def _on_close(self, _w: Gtk.Window) -> bool:
        self._load_token += 1
        return False
