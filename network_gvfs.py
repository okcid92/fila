"""
network_gvfs.py — Connexions réseau sftp:// et smb:// via GVfs.

Sécurité :
- Stockage des mots de passe dans le trousseau système (Gio.PasswordSave.PERMANENTLY
  si l'utilisateur choisit de mémoriser, sinon NEVER).
- Vérification explicite de la clé d'hôte (signal `ask-question` de Gio.MountOperation) :
  aucune clé inconnue n'est acceptée automatiquement.
- Annulation possible via Gio.Cancellable passé en paramètre.
"""

from __future__ import annotations

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk

from gio_location import is_remote_location, to_gfile


def normalize_network_uri(raw: str) -> tuple[Optional[str], str]:
    """Valide et normalise une URI sftp:// ou smb://."""
    text = raw.strip()
    if not text:
        return None, "Veuillez saisir une adresse (ex. sftp://user@host/ ou smb://serveur/partage)."
    lower = text.lower()
    if not lower.startswith(("sftp://", "smb://")):
        return None, "Schéma non pris en charge. Utilisez sftp:// ou smb://."
    if len(text.split("://", 1)[1].strip("/")) == 0:
        return None, "Nom d'hôte manquant dans l'adresse."
    return text, ""


def _build_password_dialog(
    parent: Optional[Gtk.Window],
    message: str,
    default_user: str,
    default_domain: str,
    flags: Gio.AskPasswordFlags,
    mount_op: Gio.MountOperation,
) -> None:
    dialog = Gtk.Window(
        title="Authentification réseau",
        transient_for=parent,
        modal=True,
        default_width=410,
        resizable=False,
    )
    dialog.add_css_class("mac-window")

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(18)
    box.set_margin_bottom(16)
    box.set_margin_start(18)
    box.set_margin_end(18)

    box.append(Gtk.Label(label=message or "Identifiants requis :", xalign=0, wrap=True))

    user_entry = Gtk.Entry()
    user_entry.set_placeholder_text("Utilisateur")
    if default_user:
        user_entry.set_text(default_user)
    if flags & Gio.AskPasswordFlags.NEED_USERNAME:
        box.append(user_entry)

    domain_entry = Gtk.Entry()
    domain_entry.set_placeholder_text("Domaine (optionnel)")
    if default_domain:
        domain_entry.set_text(default_domain)
    if flags & Gio.AskPasswordFlags.NEED_DOMAIN:
        box.append(domain_entry)

    pass_entry = Gtk.PasswordEntry()
    pass_entry.set_show_peek_icon(True)
    if flags & Gio.AskPasswordFlags.NEED_PASSWORD:
        box.append(pass_entry)

    save_check = Gtk.CheckButton(label="Mémoriser dans le trousseau système")
    if flags & Gio.AskPasswordFlags.SAVING_SUPPORTED:
        box.append(save_check)

    btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
    cancel_btn = Gtk.Button(label="Annuler")
    ok_btn = Gtk.Button(label="Se connecter")
    ok_btn.add_css_class("suggested-action")

    def on_cancel(*_a: object) -> None:
        mount_op.reply(Gio.MountOperationResult.ABORTED)
        dialog.close()

    def on_ok(*_a: object) -> None:
        if flags & Gio.AskPasswordFlags.NEED_USERNAME:
            mount_op.set_username(user_entry.get_text().strip())
        if flags & Gio.AskPasswordFlags.NEED_DOMAIN:
            mount_op.set_domain(domain_entry.get_text().strip())
        if flags & Gio.AskPasswordFlags.NEED_PASSWORD:
            mount_op.set_password(pass_entry.get_text())
        if flags & Gio.AskPasswordFlags.SAVING_SUPPORTED:
            mount_op.set_password_save(
                Gio.PasswordSave.PERMANENTLY if save_check.get_active() else Gio.PasswordSave.NEVER
            )
        mount_op.reply(Gio.MountOperationResult.HANDLED)
        dialog.close()

    cancel_btn.connect("clicked", on_cancel)
    ok_btn.connect("clicked", on_ok)
    pass_entry.connect("activate", on_ok)
    btns.append(cancel_btn)
    btns.append(ok_btn)
    box.append(btns)
    dialog.set_child(box)
    dialog.present()


def _build_question_dialog(
    parent: Optional[Gtk.Window],
    message: str,
    choices: list[str],
    mount_op: Gio.MountOperation,
) -> None:
    """Dialogue de vérification explicite (ex. empreinte de clé d'hôte SSH)."""
    dialog = Gtk.Window(
        title="Vérification de sécurité",
        transient_for=parent,
        modal=True,
        default_width=460,
        resizable=False,
    )
    dialog.add_css_class("mac-window")

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_margin_top(18)
    box.set_margin_bottom(16)
    box.set_margin_start(18)
    box.set_margin_end(18)

    lbl = Gtk.Label(label=message, xalign=0, wrap=True)
    lbl.set_selectable(True)
    box.append(lbl)

    btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)

    def reply_choice(idx: int) -> None:
        mount_op.set_choice(idx)
        mount_op.reply(Gio.MountOperationResult.HANDLED)
        dialog.close()

    def reply_abort() -> None:
        mount_op.reply(Gio.MountOperationResult.ABORTED)
        dialog.close()

    if not choices:
        cancel_btn = Gtk.Button(label="Refuser")
        cancel_btn.connect("clicked", lambda _b: reply_abort())
        btns.append(cancel_btn)
    else:
        for idx, choice in enumerate(choices):
            btn = Gtk.Button(label=choice)
            btn.connect("clicked", lambda _b, i=idx: reply_choice(i))
            btns.append(btn)

    box.append(btns)
    dialog.set_child(box)
    dialog.present()


def mount_network_uri_async(
    uri: str,
    parent: Optional[Gtk.Window],
    on_success: Callable[[str], None],
    on_error: Callable[[str], None],
    cancellable: Optional[Gio.Cancellable] = None,
) -> Gio.Cancellable:
    """Monte un volume GVfs sftp:// ou smb:// avec demande d'identifiants et clé d'hôte.

    Retourne le Gio.Cancellable utilisé pour permettre l'annulation depuis l'appelant.
    """
    if not is_remote_location(uri):
        on_error("URI réseau invalide (attendu : sftp:// ou smb://).")
        return Gio.Cancellable()

    cancel = cancellable or Gio.Cancellable()
    gfile = to_gfile(uri)
    mount_op = Gio.MountOperation.new()

    mount_op.connect(
        "ask-password",
        lambda op, msg, user, domain, flags: _build_password_dialog(parent, msg, user, domain, flags, op),
    )
    mount_op.connect(
        "ask-question",
        lambda op, msg, choices: _build_question_dialog(parent, msg, list(choices), op),
    )

    def on_mount_done(source: Gio.File, res: Gio.AsyncResult) -> None:
        try:
            source.mount_enclosing_volume_finish(res)
        except GLib.Error as exc:
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            if exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.ALREADY_MOUNTED):
                on_success(uri)
                return
            on_error(f"Connexion réseau échouée : {exc.message}")
            return
        on_success(uri)

    gfile.mount_enclosing_volume(Gio.MountMountFlags.NONE, mount_op, cancel, on_mount_done)
    return cancel


def unmount_uri_async(
    uri: str,
    on_success: Callable[[], None],
    on_error: Callable[[str], None],
) -> None:
    """Démonte proprement un volume GVfs monté (sftp://, smb://)."""
    gfile = to_gfile(uri)

    def on_found_enclosing(source: Gio.File, res: Gio.AsyncResult) -> None:
        try:
            mount = source.find_enclosing_mount_finish(res)
        except GLib.Error as exc:
            on_error(f"Volume introuvable : {exc.message}")
            return

        def on_unmounted(_mount: Gio.Mount, res2: Gio.AsyncResult) -> None:
            try:
                _mount.unmount_with_operation_finish(res2)
                on_success()
            except GLib.Error as exc2:
                on_error(f"Déconnexion échouée : {exc2.message}")

        mount.unmount_with_operation(
            Gio.MountUnmountFlags.NONE,
            Gio.MountOperation.new(),
            None,
            on_unmounted,
        )

    gfile.find_enclosing_mount_async(GLib.PRIORITY_DEFAULT, None, on_found_enclosing)
