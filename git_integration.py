"""
git_integration.py — Intégration Git sûre et asynchrone pour la barre d'état du Finder.

Fonctionnalités :
- Détecte le dépôt Git actif, la branche courante (ou HEAD détaché), la liste des
  branches locales ET distantes, l'état de l'arbre de travail.
- Bascule de branche exclusivement via `git switch <branche>` (jamais de --force).
- Tous les appels subprocess sont sans shell=True et sans --force.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib

from gio_location import is_remote_location


@dataclass
class GitStatus:
    is_repo: bool = False
    repo_root: str = ""
    branch: str = ""
    branches: list[str] = field(default_factory=list)        # branches locales
    branches_remote: list[str] = field(default_factory=list) # branches distantes (origin/…)
    dirty: bool = False


def has_git() -> bool:
    return shutil.which("git") is not None


def _run_git(cwd: str, args: list[str], timeout: float = 4.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def get_git_status_sync(directory: str) -> GitStatus:
    """Inspecte un répertoire et retourne son état Git (sans lever d'exception)."""
    if not has_git() or not directory or is_remote_location(directory):
        return GitStatus(is_repo=False)

    try:
        root_proc = _run_git(directory, ["rev-parse", "--show-toplevel"])
        if root_proc.returncode != 0:
            return GitStatus(is_repo=False)
        repo_root = root_proc.stdout.strip()

        branch_proc = _run_git(repo_root, ["branch", "--show-current"])
        branch = branch_proc.stdout.strip()
        if not branch:
            sha_proc = _run_git(repo_root, ["rev-parse", "--short", "HEAD"])
            sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else "HEAD"
            branch = f"HEAD@{sha}"

        # Branches locales
        local_proc = _run_git(
            repo_root,
            ["for-each-ref", "--format=%(refname:short)", "refs/heads"],
        )
        branches = (
            [l.strip() for l in local_proc.stdout.splitlines() if l.strip()]
            if local_proc.returncode == 0
            else []
        )

        # Branches distantes (sans HEAD symbolique)
        remote_proc = _run_git(
            repo_root,
            ["for-each-ref", "--format=%(refname:short)", "refs/remotes"],
        )
        branches_remote = (
            [
                l.strip()
                for l in remote_proc.stdout.splitlines()
                if l.strip() and not l.strip().endswith("/HEAD")
            ]
            if remote_proc.returncode == 0
            else []
        )

        dirty_proc = _run_git(repo_root, ["status", "--porcelain"])
        dirty = bool(dirty_proc.stdout.strip()) if dirty_proc.returncode == 0 else False

        return GitStatus(
            is_repo=True,
            repo_root=repo_root,
            branch=branch,
            branches=branches,
            branches_remote=branches_remote,
            dirty=dirty,
        )
    except Exception:
        return GitStatus(is_repo=False)


def switch_branch_sync(repo_root: str, branch: str) -> tuple[bool, str]:
    """Bascule vers une branche locale via `git switch` (jamais --force)."""
    clean = branch.strip()
    if not clean or clean.startswith("-") or " " in clean:
        return False, "Nom de branche invalide."
    if not has_git():
        return False, "git n'est pas installé sur ce système."

    try:
        proc = _run_git(repo_root, ["switch", clean], timeout=8.0)
        if proc.returncode == 0:
            return True, f"Branche active : {clean}"
        err = (proc.stderr or proc.stdout or "Échec du changement de branche.").strip()
        return False, err
    except subprocess.TimeoutExpired:
        return False, "Délai dépassé lors de `git switch`."
    except Exception as exc:
        return False, f"Erreur Git : {exc}"


def get_git_status_async(
    directory: str,
    on_done: Callable[[GitStatus], None],
) -> None:
    def worker() -> None:
        status = get_git_status_sync(directory)
        GLib.idle_add(on_done, status)

    threading.Thread(target=worker, daemon=True).start()


def switch_branch_async(
    repo_root: str,
    branch: str,
    on_done: Callable[[bool, str], None],
) -> None:
    def worker() -> None:
        ok, msg = switch_branch_sync(repo_root, branch)
        GLib.idle_add(on_done, ok, msg)

    threading.Thread(target=worker, daemon=True).start()
