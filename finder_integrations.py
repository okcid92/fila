"""
finder_integrations.py — Partie de FinderWindow consacrée à Git, aux serveurs
(sftp/smb via GVfs) et à Google Drive (rclone).
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango

from finder_dialogs import DriveGuideWindow, MacDialog, ask_name, push_button, show_message
from gdrive_rclone import (
    RcloneStatus,
    get_mountpoint,
    is_mounted,
    list_drive_remotes_async,
    mount_remote_async,
    unmount_remote_async,
)
from gio_location import is_remote_location, is_virtual_location, normalize_location
from git_history_window import GitHistoryWindow
from git_integration import GitStatus, get_git_status_async, pull_async, switch_branch_async
from network_gvfs import mount_network_uri_async, normalize_network_uri, unmount_uri_async


class IntegrationsMixin:
    """Méthodes mêlées à FinderWindow, dont elles utilisent l'état."""

    def _refresh_git_status(self, location: str) -> None:
        if is_remote_location(location) or is_virtual_location(location):
            self._git_status = GitStatus(is_repo=False)
            self._git_btn.set_visible(False)
            return

        def on_status(status: GitStatus) -> None:
            if location != self._current_dir:
                return  # l'utilisateur a déjà changé de dossier
            if not status.is_repo:
                self._git_status = status
                self._git_btn.set_visible(False)
                return
            self._git_status = status
            dirty_dot = " •" if status.dirty else ""
            self._git_btn.set_label(f"⎇ {status.branch}{dirty_dot}")
            self._git_btn.set_visible(True)

        get_git_status_async(location, on_status)

    def _on_git_btn_clicked(self, btn: Gtk.Button) -> None:
        status = self._git_status
        if not status.is_repo:
            return
        if self._active_popover is not None:
            old = self._active_popover
            self._active_popover = None
            old.popdown()

        popover = Gtk.Popover()
        popover.set_has_arrow(True)
        popover.set_parent(btn)

        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        shell.set_size_request(300, -1)
        shell.add_css_class("context-menu-box")
        shell.set_margin_top(6)
        shell.set_margin_bottom(6)
        shell.set_margin_start(6)
        shell.set_margin_end(6)

        def _pull() -> None:
            popover.popdown()
            self._pull_git(status.repo_root)

        pull_btn = push_button("Pull en cours…" if self._git_pulling else "Récupérer les changements (git pull)", _pull)
        pull_btn.set_sensitive(bool(status.upstream) and not self._git_pulling)
        shell.append(pull_btn)
        source = Gtk.Label(
            label=f"Depuis {status.upstream}" if status.upstream else "Cette branche ne suit aucune branche distante",
            xalign=0,
            ellipsize=Pango.EllipsizeMode.MIDDLE,
        )
        source.add_css_class("dim-label")
        shell.append(source)

        def _history() -> None:
            popover.popdown()
            GitHistoryWindow(self, status.repo_root, status.branch).present()

        shell.append(push_button("Commits récents…", _history))

        title = Gtk.Label(label="Changer de branche (git switch)", xalign=0)
        title.add_css_class("sidebar-section-title")
        shell.append(title)

        search = Gtk.SearchEntry()
        search.set_placeholder_text("Filtrer les branches…")
        shell.append(search)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(80)
        scroll.set_max_content_height(320)
        scroll.set_propagate_natural_height(True)

        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.NONE)
        lb.add_css_class("context-menu-box")
        scroll.set_child(lb)
        shell.append(scroll)

        all_local = list(status.branches)
        all_remote = list(status.branches_remote)

        # Construit le contenu de lb selon le filtre courant
        def _populate(query: str = "") -> None:
            row = lb.get_row_at_index(0)
            while row is not None:
                lb.remove(row)
                row = lb.get_row_at_index(0)

            q = query.strip().lower()
            local_filtered = [b for b in all_local if q in b.lower()] if q else all_local
            remote_filtered = [b for b in all_remote if q in b.lower()] if q else all_remote

            def _add_section(label: str, branches: list[str], is_remote: bool) -> None:
                if not branches:
                    return
                hdr = Gtk.ListBoxRow()
                hdr.set_selectable(False)
                hdr.set_activatable(False)
                lbl = Gtk.Label(label=label, xalign=0)
                lbl.add_css_class("sidebar-section-title")
                lbl.set_margin_start(4)
                hdr.set_child(lbl)
                lb.append(hdr)

                for branch in branches:
                    is_current = (branch == status.branch)
                    brow = Gtk.ListBoxRow()
                    brow.set_activatable(not is_current)
                    brow.set_selectable(False)

                    bbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    bbox.set_margin_start(8)
                    bbox.set_margin_end(8)
                    bbox.set_margin_top(3)
                    bbox.set_margin_bottom(3)

                    icon_name = (
                        "object-select-symbolic" if is_current
                        else ("network-server-symbolic" if is_remote else "git-branch-symbolic" if _has_branch_icon() else "go-next-symbolic")
                    )
                    ico = Gtk.Image.new_from_icon_name(icon_name)
                    ico.set_pixel_size(14)
                    bbox.append(ico)

                    blbl = Gtk.Label(label=branch, xalign=0, hexpand=True)
                    blbl.set_ellipsize(Pango.EllipsizeMode.END)
                    if is_current:
                        blbl.add_css_class("sidebar-section-title")
                    bbox.append(blbl)

                    brow.set_child(bbox)
                    brow._branch = branch  # type: ignore[attr-defined]
                    lb.append(brow)

            _add_section("Locales", local_filtered, False)
            _add_section("Distantes", remote_filtered, True)

            if not local_filtered and not remote_filtered:
                empty = Gtk.ListBoxRow()
                empty.set_selectable(False)
                empty.set_activatable(False)
                empty.set_child(Gtk.Label(label="Aucune branche trouvée", xalign=0))
                lb.append(empty)

        def _has_branch_icon() -> bool:
            # git-branch-symbolic n'existe pas dans tous les thèmes
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            return theme.has_icon("git-branch-symbolic") if theme else False

        _populate()

        search.connect("search-changed", lambda e: _populate(e.get_text()))

        def _on_row_activated(_lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            branch = getattr(row, "_branch", None)
            if branch is None or branch == status.branch:
                return
            popover.popdown()
            self._switch_git_branch(status.repo_root, branch)

        lb.connect("row-activated", _on_row_activated)

        popover.set_child(shell)
        popover.connect("closed", self._on_popover_closed)
        self._active_popover = popover
        popover.popup()
        # Focus sur la recherche dès l'ouverture
        GLib.idle_add(search.grab_focus)

    def _switch_git_branch(self, repo_root: str, branch: str) -> None:
        self._set_status(f"Bascule Git vers « {branch} »…")

        def on_done(ok: bool, msg: str) -> None:
            self._set_status(msg if ok else f"Erreur Git : {msg}")
            self._refresh_git_status(self._current_dir)
            if ok:
                self._refresh_current_view()

        switch_branch_async(repo_root, branch, on_done)

    def _pull_git(self, repo_root: str) -> None:
        if self._git_pulling:
            return
        self._git_pulling = True
        self._set_status("Récupération des changements (git pull)…")

        def on_done(ok: bool, msg: str) -> None:
            self._git_pulling = False
            self._refresh_git_status(self._current_dir)
            if ok:
                self._set_status(msg)
                self._refresh_current_view()
            else:
                self._set_status("Échec de git pull")
                show_message(self, "Git — Échec du pull", msg)

        pull_async(repo_root, on_done)

    def _prompt_network_connect(self) -> None:
        ask_name(
            self,
            title="Connexion réseau (SSH / SMB)",
            prompt="Adresse distante (sftp://utilisateur@hôte/ ou smb://serveur/partage) :",
            initial="sftp://",
            action="Connecter",
            on_confirm=self._connect_network_uri,
        )

    def _connect_network_uri(self, raw_uri: str) -> None:
        uri, err = normalize_network_uri(raw_uri)
        if uri is None:
            self._set_status(err)
            return
        self._set_status(f"Connexion à {uri}…")

        def on_connected(mounted: str) -> None:
            # Persister le favori réseau si nouveau
            label = uri.split("://", 1)[1].split("/")[0] if "://" in uri else uri
            if self._favorites.add_remote(uri, label):
                self._rebuild_sidebar()
            self._navigate_to(mounted, push_history=True)

        mount_network_uri_async(
            uri=uri,
            parent=self,
            on_success=on_connected,
            on_error=lambda msg: self._set_status(msg),
        )

    def _disconnect_network(self, uri: str) -> None:
        self._set_status(f"Déconnexion de {uri}…")

        def on_ok() -> None:
            self._favorites.remove_remote(uri)
            self._rebuild_sidebar()
            self._set_status(f"Déconnecté de {uri}")
            if normalize_location(self._current_dir) == normalize_location(uri):
                self._navigate_to(str(Path.home()), push_history=True)

        unmount_uri_async(
            uri=uri,
            on_success=on_ok,
            on_error=lambda msg: self._set_status(f"Erreur déconnexion : {msg}"),
        )

    def _open_google_drive(self) -> None:
        self._set_status("Recherche de Google Drive…")

        def on_remotes(status: RcloneStatus) -> None:
            if status.remotes:
                self._open_gdrive_remote(status.remotes)
            elif status.offline:
                self._set_status(status.error)
            else:
                self._set_status(status.error or "Google Drive n'est pas encore configuré.")
                self._show_gdrive_guide(status.error)

        list_drive_remotes_async(on_remotes)

    def _open_gdrive_remote(self, remotes: list[str]) -> None:
        if len(remotes) == 1:
            self._mount_gdrive_remote(remotes[0])
        else:
            self._show_gdrive_remote_picker(remotes)

    def _show_gdrive_guide(self, problem: str = "") -> None:
        if self._gdrive_guide is not None:
            self._gdrive_guide.present()
            return

        def check(report: Callable[[str], None]) -> None:
            def on_remotes(status: RcloneStatus) -> None:
                if self._gdrive_guide is not guide:  # fermé pendant la recherche
                    return
                if status.remotes:
                    guide.close()
                    self._open_gdrive_remote(status.remotes)
                else:
                    report(status.error or "Aucun Drive trouvé. Terminez l'étape « Configurer rclone », puis réessayez.")

            list_drive_remotes_async(on_remotes)

        def closed(_w: Gtk.Window) -> bool:
            self._gdrive_guide = None
            return False

        guide = DriveGuideWindow(self, check, problem)
        guide.connect("close-request", closed)
        self._gdrive_guide = guide
        guide.present()

    def _show_gdrive_remote_picker(self, remotes: list[str]) -> None:
        dialog = MacDialog(self, "Choisir un remote Google Drive", 340)
        box = dialog.body
        box.append(Gtk.Label(label="Sélectionnez un remote :", xalign=0))
        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.SINGLE)
        for r in remotes:
            row = Gtk.ListBoxRow()
            h = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            h.append(Gtk.Image.new_from_icon_name("folder-remote-symbolic"))
            h.append(Gtk.Label(label=r, xalign=0))
            row.set_child(h)
            row._remote = r  # type: ignore[attr-defined]
            lb.append(row)
        box.append(lb)
        btn = Gtk.Button(label="Monter")
        btn.add_css_class("push")
        btn.add_css_class("suggested-action")

        def _mount(_: object) -> None:
            sel = lb.get_selected_row()
            if sel is None:
                return
            dialog.close()
            self._mount_gdrive_remote(sel._remote)  # type: ignore[attr-defined]

        btn.connect("clicked", _mount)
        lb.connect("row-activated", _mount)
        box.append(btn)
        dialog.present()

    def _mount_gdrive_remote(self, remote: str) -> None:
        if is_mounted(remote):
            self._navigate_to(get_mountpoint(remote))
            self._set_status("Google Drive est connecté.")
            return
        self._set_status("Connexion à Google Drive…")

        def on_mounted(mp: str) -> None:
            self._rebuild_sidebar()  # l'entrée Google Drive reçoit son bouton d'éjection
            self._navigate_to(mp)
            self._set_status("Google Drive est connecté.")

        def on_error(msg: str) -> None:
            self._set_status(f"Erreur Drive : {msg}")
            show_message(self, "Google Drive — Erreur de montage", msg)

        mount_remote_async(remote, on_mounted, on_error)

    def _eject_drives(self, mountpoints: list[str]) -> None:
        self._set_status("Déconnexion de Google Drive…")
        for mp in mountpoints:
            self._eject_drive(mp)

    def _eject_drive(self, mp: str) -> None:
        def on_ok() -> None:
            self._rebuild_sidebar()
            if self._current_dir == mp or self._current_dir.startswith(mp + "/"):
                self._navigate_to(str(Path.home()))
            self._set_status("Google Drive déconnecté.")

        unmount_remote_async(
            Path(mp).name,
            on_success=on_ok,
            on_error=lambda msg: self._set_status(f"Erreur de déconnexion : {msg}"),
        )
