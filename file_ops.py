"""
file_ops.py — Opérations fichiers sécurisées et asynchrones pour Kali macOS Suite.

Gère le presse-papiers interne (copier/couper/coller), le renommage, la création
de dossiers, la mise à la corbeille (via send2trash avec fallback Gio.File.trash),
ainsi que l'ouverture de fichiers et de terminaux.

Garanties de sécurité :
- Aucun écrasement silencieux (y compris pour les liens symboliques cassés via os.path.lexists).
- Interdiction de copier ou déplacer un dossier vers lui-même ou un descendant.
- Pré-validation des lots avant déplacement (cut) et rapport clair des échecs partiels.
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
from typing import Any, Callable, Optional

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

MULTI_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tar.lz")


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

    def remove_paths(self, paths: list[str]) -> None:
        removed = {os.path.abspath(p) for p in paths}
        self.paths = [p for p in self.paths if os.path.abspath(p) not in removed]
        if not self.paths:
            self.mode = None

    def clear(self) -> None:
        self.mode = None
        self.paths.clear()

    def has_items(self) -> bool:
        return bool(self.mode in ("copy", "cut") and self.paths)


# Instance globale partagée entre les fenêtres
clipboard = FileClipboard()


@dataclass
class BatchResult:
    """Résultat détaillé d'une opération portant sur un ou plusieurs éléments."""

    succeeded: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def last_path(self) -> Optional[str]:
        return self.succeeded[-1] if self.succeeded else None

    @property
    def error_summary(self) -> str:
        if not self.failed:
            return ""
        if len(self.failed) == 1:
            src, msg = self.failed[0]
            return f"{Path(src).name} : {msg}"
        details = "; ".join(f"{Path(src).name} ({msg})" for src, msg in self.failed[:3])
        if len(self.failed) > 3:
            details += f" (+{len(self.failed) - 3} autre(s))"
        return f"{len(self.succeeded)} réussi(s), {len(self.failed)} échec(s) — {details}"


def split_filename_stem_suffix(name: str) -> tuple[str, str]:
    """Sépare proprement le nom de base et l'extension (gère .bashrc et .tar.gz)."""
    lower = name.lower()
    for multi in MULTI_SUFFIXES:
        if lower.endswith(multi) and len(name) > len(multi):
            return name[: -len(multi)], name[-len(multi) :]

    # Fichier caché sans extension (ex. .bashrc)
    if name.startswith(".") and name.count(".") == 1:
        return name, ""

    p = Path(name)
    return p.stem, p.suffix


def path_lexists(path: UnionPath) -> bool:
    """True si le chemin existe OU est un lien symbolique (même cassé)."""
    return os.path.lexists(str(path))


UnionPath = str | os.PathLike[str]


def is_same_or_descendant(src: UnionPath, dst_dir: UnionPath) -> bool:
    """Retourne True si dst_dir est src lui-même ou un de ses sous-dossiers."""
    src_abs = os.path.normpath(os.path.realpath(str(src)))
    dst_abs = os.path.normpath(os.path.realpath(str(dst_dir)))
    if src_abs == dst_abs:
        return True
    try:
        return os.path.commonpath([src_abs, dst_abs]) == src_abs
    except ValueError:
        return False


def _validate_target_name(name: str) -> str:
    clean_name = name.strip()
    if not clean_name or "/" in clean_name or "\x00" in clean_name or clean_name in (".", ".."):
        raise ValueError("Nom invalide.")
    return clean_name


def _unique_destination(dest_dir: Path, name: str) -> Path:
    """Génère un nom unique sans jamais écraser un fichier ni un lien symbolique cassé."""
    candidate = dest_dir / name
    if not path_lexists(candidate):
        return candidate

    stem, suffix = split_filename_stem_suffix(name)

    first = dest_dir / f"{stem} (copie){suffix}"
    if not path_lexists(first):
        return first

    idx = 2
    while True:
        alt = dest_dir / f"{stem} (copie {idx}){suffix}"
        if not path_lexists(alt):
            return alt
        idx += 1


def _copy_entry(src: Path, dst: Path) -> None:
    """Copie un fichier, un lien symbolique (même cassé) ou un dossier sans suivre les liens."""
    if src.is_symlink():
        link_target = os.readlink(src)
        os.symlink(link_target, dst)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def create_folder_sync(parent_dir: str, folder_name: str) -> str:
    """Crée un nouveau dossier dans parent_dir (version synchrone testable)."""
    clean_name = _validate_target_name(folder_name)
    target = Path(parent_dir) / clean_name
    if path_lexists(target):
        raise FileExistsError(str(target))
    target.mkdir(parents=False, exist_ok=False)
    return str(target)


def rename_item_sync(src_path: str, new_name: str) -> str:
    """Renomme un fichier ou dossier sans écraser (détecte les liens symboliques cassés)."""
    clean_name = _validate_target_name(new_name)
    src = Path(src_path)
    if not path_lexists(src):
        raise FileNotFoundError(str(src))
    dst = src.parent / clean_name
    if str(dst) == str(src):
        return str(dst)
    if path_lexists(dst):
        raise FileExistsError(str(dst))
    src.rename(dst)
    return str(dst)


def copy_item_sync(src_path: str, dest_dir: str) -> str:
    """Copie un élément vers dest_dir avec garde anti-récursion et nom unique."""
    src = Path(src_path)
    dst_dir = Path(dest_dir)
    if not path_lexists(src):
        raise FileNotFoundError(str(src))
    if not dst_dir.is_dir():
        raise NotADirectoryError(str(dst_dir))
    if src.is_dir() and not src.is_symlink() and is_same_or_descendant(src, dst_dir):
        raise ValueError("Impossible de copier un dossier dans lui-même ou l'un de ses sous-dossiers.")
    dst = _unique_destination(dst_dir, src.name)
    _copy_entry(src, dst)
    return str(dst)


def move_item_sync(src_path: str, dest_dir: str) -> str:
    """Déplace un élément vers dest_dir avec garde anti-récursion et anti-écrasement."""
    src = Path(src_path)
    dst_dir = Path(dest_dir)
    if not path_lexists(src):
        raise FileNotFoundError(str(src))
    if not dst_dir.is_dir():
        raise NotADirectoryError(str(dst_dir))
    if src.is_dir() and not src.is_symlink() and is_same_or_descendant(src, dst_dir):
        raise ValueError("Impossible de déplacer un dossier dans lui-même ou l'un de ses sous-dossiers.")
    dst = dst_dir / src.name
    if os.path.normpath(os.path.abspath(str(src))) == os.path.normpath(os.path.abspath(str(dst))):
        return str(dst)
    if path_lexists(dst):
        raise FileExistsError(str(dst))
    shutil.move(str(src), str(dst))
    return str(dst)


def paste_batch_sync(mode: str, sources: list[str], dest_dir: str) -> BatchResult:
    """Exécute un lot de copies ou déplacements avec pré-validation stricte.

    En mode `cut`, tous les éléments sont vérifiés avant le premier déplacement
    afin d'éviter un état partiel sur une collision ou un dossier descendant.
    """
    result = BatchResult()
    dst_dir = Path(dest_dir)
    if not dst_dir.is_dir():
        for src_str in sources:
            result.failed.append((src_str, f"Dossier de destination introuvable : {dest_dir}"))
        return result

    if mode == "cut":
        # Pré-validation complète avant toute mutation disque
        for src_str in sources:
            src = Path(src_str)
            if not path_lexists(src):
                result.failed.append((src_str, "Élément introuvable"))
                continue
            if src.is_dir() and not src.is_symlink() and is_same_or_descendant(src, dst_dir):
                result.failed.append((src_str, "Impossible de déplacer un dossier dans lui-même ou un sous-dossier"))
                continue
            dst = dst_dir / src.name
            if os.path.normpath(os.path.abspath(str(src))) != os.path.normpath(os.path.abspath(str(dst))):
                if path_lexists(dst):
                    result.failed.append((src_str, f"« {src.name} » existe déjà à destination"))
        if result.failed:
            return result

    for src_str in sources:
        try:
            if mode == "copy":
                dst = copy_item_sync(src_str, dest_dir)
            elif mode == "cut":
                dst = move_item_sync(src_str, dest_dir)
            else:
                raise ValueError(f"Mode inconnu : {mode}")
            result.succeeded.append(dst)
        except PermissionError as exc:
            result.failed.append((src_str, f"Permission refusée ({exc.filename or exc})"))
        except Exception as exc:
            result.failed.append((src_str, str(exc)))

    return result


def run_async(
    fn: Callable[[], Any],
    on_success: Optional[Callable[[Any], None]] = None,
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


def create_folder_async(
    parent_dir: str,
    folder_name: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Crée un nouveau dossier dans parent_dir de manière asynchrone."""
    run_async(lambda: create_folder_sync(parent_dir, folder_name), on_success, on_error)


def rename_item_async(
    src_path: str,
    new_name: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Renomme un fichier ou dossier sans écraser un élément existant."""
    run_async(lambda: rename_item_sync(src_path, new_name), on_success, on_error)


def copy_item_async(
    src_path: str,
    dest_dir: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Copie un fichier ou un dossier vers dest_dir avec nom unique si besoin."""
    run_async(lambda: copy_item_sync(src_path, dest_dir), on_success, on_error)


def move_item_async(
    src_path: str,
    dest_dir: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Déplace un fichier ou dossier vers dest_dir."""
    run_async(lambda: move_item_sync(src_path, dest_dir), on_success, on_error)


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

    mode = clipboard.mode or "copy"
    sources = list(clipboard.paths)

    def worker() -> None:
        batch = paste_batch_sync(mode, sources, dest_dir)
        if mode == "cut" and batch.succeeded:
            moved_sources = [s for s in sources if os.path.join(dest_dir, Path(s).name) in batch.succeeded]
            if moved_sources:
                GLib.idle_add(clipboard.remove_paths, moved_sources)
        if batch.failed:
            if on_error:
                GLib.idle_add(on_error, batch.error_summary)
            if batch.succeeded and on_success:
                GLib.idle_add(on_success, batch.last_path)
        else:
            if on_success:
                GLib.idle_add(on_success, batch.last_path)

    threading.Thread(target=worker, daemon=True).start()


def trash_item_sync(target_path: str) -> str:
    path = str(Path(target_path))
    if HAS_SEND2TRASH and _send2trash is not None:
        _send2trash(path)
    else:
        Gio.File.new_for_path(path).trash(None)
    return path


def trash_item_async(
    target_path: str,
    on_success: Optional[SuccessCallback] = None,
    on_error: Optional[ErrorCallback] = None,
) -> None:
    """Envoie un fichier ou dossier à la corbeille (send2trash ou Gio)."""
    run_async(lambda: trash_item_sync(target_path), on_success, on_error)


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
    """Ouvre un fichier (chemin local ou URI) avec l'application par défaut du système."""
    is_uri = "://" in path
    if not is_uri and not path_lexists(path):
        return False, f"Élément introuvable : {path}"
    try:
        uri = path if is_uri else Gio.File.new_for_path(path).get_uri()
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
        if "xfce4-terminal" in term_name or "gnome-terminal" in term_name:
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
        else:
            cmd = [term, "-e", "sh", "-c", shell_script]
        subprocess.Popen(cmd, cwd=str(Path.home()), start_new_session=True)
        return True, ""
    except Exception as exc:
        return False, f"Impossible d'exécuter la commande : {exc}"
