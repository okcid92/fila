"""
file_ops.py — Opérations fichiers sécurisées et asynchrones pour Kali macOS Suite.

Gère le presse-papiers interne (copier/couper/coller), le renommage, la création
de dossiers, la mise à la corbeille (via send2trash avec fallback Gio.File.trash),
ainsi que l'ouverture de fichiers et de terminaux.
"""

from __future__ import annotations

import datetime
import mimetypes
import os
import shutil
import stat
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib

# send2trash est recommandé (installé via apt/pip). Si absent, fallback Gio natif.
try:
    from send2trash import send2trash as _send2trash  # type: ignore

    HAS_SEND2TRASH = True
except ImportError:
    _send2trash = None
    HAS_SEND2TRASH = False

SuccessCallback = Callable[[Optional[str]], None]
ErrorCallback = Callable[[str], None]


@dataclass
class FileClipboard:
    """Presse-papiers interne pour les opérations Copier / Couper / Coller."""

    mode: Optional[str] = None  # "copy" ou "cut"
    paths: list[str] = field(default_factory=list)

    def set_copy(self, paths: list[str]) -> None:
        self.mode = "copy"
        self.paths = [str(p) for p in paths]

    def set_cut(self, paths: list[str]) -> None:
        self.mode = "cut"
        self.paths = [str(p) for p in paths]

    def clear(self) -> None:
        self.mode = None
        self.paths.clear()

    def has_items(self) -> bool:
        return bool(self.mode in ("copy", "cut") and self.paths)


# Instance globale partagée entre les fenêtres
clipboard = FileClipboard()


def _dispatch(
    fn: Callable[[], Optional[str]],
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Exécute une opération bloquante dans un thread dédié puis notifie GTK."""

    def worker() -> None:
        try:
            result = fn()
        except PermissionError as exc:
            msg = f"Permission refusée : {exc.filename or exc}"
            if on_error:
                GLib.idle_add(on_error, msg)
        except FileNotFoundError as exc:
            msg = f"Élément introuvable : {exc.filename or exc}"
            if on_error:
                GLib.idle_add(on_error, msg)
        except FileExistsError as exc:
            msg = f"Un élément portant ce nom existe déjà : {exc.filename or exc}"
            if on_error:
                GLib.idle_add(on_error, msg)
        except Exception as exc:  # pragma: no cover - filet de sécurité UI
            if on_error:
                GLib.idle_add(on_error, str(exc))
        else:
            if on_success:
                GLib.idle_add(on_success, result)

    threading.Thread(target=worker, daemon=True).start()


def _unique_destination(dest_dir: Path, name: str) -> Path:
    """Génère un nom unique si un fichier/dossier existe déjà à destination."""
    candidate = dest_dir / name
    if not candidate.exists():
        return candidate

    p = Path(name)
    # Conserver le suffixe pour les fichiers (ex. archive.tar.gz géré simplement)
    stem = p.stem if p.suffix else name
    suffix = p.suffix

    first = dest_dir / f"{stem} (copie){suffix}"
    if not first.exists():
        return first

    idx = 2
    while True:
        alt = dest_dir / f"{stem} (copie {idx}){suffix}"
        if not alt.exists():
            return alt
        idx += 1


def create_folder_async(
    parent_dir: str,
    folder_name: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Crée un nouveau dossier dans parent_dir de manière asynchrone."""

    def task() -> str:
        clean_name = folder_name.strip()
        if not clean_name or "/" in clean_name or clean_name in (".", ".."):
            raise ValueError("Nom de dossier invalide.")
        target = Path(parent_dir) / clean_name
        target.mkdir(parents=False, exist_ok=False)
        return str(target)

    _dispatch(task, on_success, on_error)


def rename_item_async(
    src_path: str,
    new_name: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Renomme un fichier ou dossier sans écraser un élément existant."""

    def task() -> str:
        clean_name = new_name.strip()
        if not clean_name or "/" in clean_name or clean_name in (".", ".."):
            raise ValueError("Nom invalide.")
        src = Path(src_path)
        dst = src.parent / clean_name
        if dst == src:
            return str(dst)
        if dst.exists():
            raise FileExistsError(str(dst))
        src.rename(dst)
        return str(dst)

    _dispatch(task, on_success, on_error)


def copy_item_async(
    src_path: str,
    dest_dir: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Copie un fichier ou un dossier vers dest_dir avec nom unique si besoin."""

    def task() -> str:
        src = Path(src_path)
        dst_dir = Path(dest_dir)
        dst = _unique_destination(dst_dir, src.name)
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
        return str(dst)

    _dispatch(task, on_success, on_error)


def move_item_async(
    src_path: str,
    dest_dir: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Déplace un fichier ou dossier vers dest_dir."""

    def task() -> str:
        src = Path(src_path)
        dst_dir = Path(dest_dir)
        dst = dst_dir / src.name
        if src.resolve() == dst.resolve():
            return str(dst)
        if dst.exists():
            raise FileExistsError(str(dst))
        shutil.move(str(src), str(dst))
        return str(dst)

    _dispatch(task, on_success, on_error)


def paste_clipboard_async(
    dest_dir: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Colle les éléments du presse-papiers interne dans dest_dir."""
    if not clipboard.has_items():
        if on_error:
            on_error("Le presse-papiers est vide.")
        return

    mode = clipboard.mode
    sources = list(clipboard.paths)

    def task() -> str:
        dst_dir = Path(dest_dir)
        last_path = dest_dir
        for src_str in sources:
            src = Path(src_str)
            if not src.exists() and not src.is_symlink():
                raise FileNotFoundError(src_str)
            if mode == "copy":
                dst = _unique_destination(dst_dir, src.name)
                if src.is_dir() and not src.is_symlink():
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst, follow_symlinks=False)
                last_path = str(dst)
            elif mode == "cut":
                dst = dst_dir / src.name
                if src.resolve() == dst.resolve():
                    last_path = str(dst)
                    continue
                if dst.exists():
                    raise FileExistsError(str(dst))
                shutil.move(str(src), str(dst))
                last_path = str(dst)
        if mode == "cut":
            GLib.idle_add(clipboard.clear)
        return last_path

    _dispatch(task, on_success, on_error)


def trash_item_async(
    target_path: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Envoie un fichier ou dossier à la corbeille (send2trash ou Gio)."""

    def task() -> str:
        path = str(Path(target_path))
        if HAS_SEND2TRASH and _send2trash is not None:
            _send2trash(path)
        else:
            # Fallback natif GTK/GLib si python3-send2trash n'est pas installé
            gfile = Gio.File.new_for_path(path)
            gfile.trash(None)
        return path

    _dispatch(task, on_success, on_error)


# ---------------------------------------------------------------------------
# Utilitaires d'affichage et de lancement système
# ---------------------------------------------------------------------------


def format_size(size_bytes: int) -> str:
    """Formate une taille en octets de façon lisible (Ko, Mo, Go…)."""
    if size_bytes < 1024:
        return f"{size_bytes} o"
    units = ("Ko", "Mo", "Go", "To")
    value = float(size_bytes)
    for unit in units:
        value /= 1024.0
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}".replace(".", ",")
    return f"{size_bytes} o"


def format_mtime(timestamp: float) -> str:
    """Formate un horodatage Unix en date/heure locale concise."""
    dt = datetime.datetime.fromtimestamp(timestamp)
    return dt.strftime("%d/%m/%Y %H:%M")


def format_permissions(mode: int) -> str:
    """Retourne les permissions POSIX au format rwxr-xr-x (755)."""
    symbolic = stat.filemode(mode)
    octal = oct(stat.S_IMODE(mode))[2:].zfill(3)
    return f"{symbolic} ({octal})"


def get_mime_type(path: str) -> str:
    """Détermine le type MIME d'un fichier via Gio puis mimetypes."""
    if os.path.isdir(path):
        return "inode/directory"
    try:
        gfile = Gio.File.new_for_path(path)
        info = gfile.query_info("standard::content-type", Gio.FileQueryInfoFlags.NONE, None)
        ctype = info.get_content_type()
        if ctype:
            return ctype
    except Exception:
        pass
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "application/octet-stream"


def get_file_gicon(path: str) -> Gio.Icon:
    """Retourne l'icône système Gio adaptée au fichier ou dossier."""
    try:
        gfile = Gio.File.new_for_path(path)
        info = gfile.query_info("standard::icon", Gio.FileQueryInfoFlags.NONE, None)
        icon = info.get_icon()
        if icon is not None:
            return icon
    except Exception:
        pass
    icon_name = "folder-symbolic" if os.path.isdir(path) else "text-x-generic-symbolic"
    return Gio.ThemedIcon.new(icon_name)


def open_with_default_app(path: str) -> tuple[bool, str]:
    """Ouvre un fichier avec l'application par défaut du système."""
    try:
        uri = Gio.File.new_for_path(path).get_uri()
        Gio.AppInfo.launch_default_for_uri(uri, None)
        return True, ""
    except Exception as exc:
        return False, f"Impossible d'ouvrir le fichier : {exc}"


def get_default_terminal() -> Optional[str]:
    """Détecte le terminal installé (xfce4-terminal prioritaire sur Kali)."""
    candidates = [
        "xfce4-terminal",
        "x-terminal-emulator",
        "gnome-terminal",
        "konsole",
        "alacritty",
        "kitty",
        "xterm",
    ]
    for term in candidates:
        resolved = shutil.which(term)
        if resolved:
            return resolved
    return None


def open_terminal_in(directory: str) -> tuple[bool, str]:
    """Ouvre un terminal dans le dossier spécifié."""
    term = get_default_terminal()
    if not term:
        return False, "Aucun émulateur de terminal trouvé."

    target_dir = directory if os.path.isdir(directory) else os.path.dirname(directory) or "/"
    term_name = os.path.basename(term)
    try:
        if "xfce4-terminal" in term_name:
            cmd = [term, f"--working-directory={target_dir}"]
        elif "gnome-terminal" in term_name:
            cmd = [term, f"--working-directory={target_dir}"]
        elif "konsole" in term_name:
            cmd = [term, "--workdir", target_dir]
        elif "alacritty" in term_name:
            cmd = [term, "--working-directory", target_dir]
        elif "kitty" in term_name:
            cmd = [term, "--directory", target_dir]
        else:
            cmd = [term]
        subprocess.Popen(cmd, cwd=target_dir, start_new_session=True)
        return True, ""
    except Exception as exc:
        return False, f"Impossible de lancer le terminal : {exc}"


def run_command_in_terminal(command: str) -> tuple[bool, str]:
    """Exécute une commande shell dans un terminal ouvert et maintenu lisible."""
    term = get_default_terminal()
    if not term:
        return False, "Aucun émulateur de terminal trouvé."

    term_name = os.path.basename(term)
    shell_script = f"{command}; echo; printf 'Appuyez sur Entrée pour fermer… '; read -r _"
    try:
        if "xfce4-terminal" in term_name:
            cmd = [term, "-e", f"sh -c {GLib.shell_quote(shell_script)}"]
        elif "gnome-terminal" in term_name:
            cmd = [term, "--", "sh", "-c", shell_script]
        elif "konsole" in term_name or "alacritty" in term_name:
            cmd = [term, "-e", "sh", "-c", shell_script]
        elif "xterm" in term_name:
            cmd = [term, "-e", "sh", "-c", shell_script]
        else:
            cmd = [term, "-e", "sh", "-c", shell_script]
        subprocess.Popen(cmd, cwd=str(Path.home()), start_new_session=True)
        return True, ""
    except Exception as exc:
        return False, f"Impossible d'exécuter la commande : {exc}"
