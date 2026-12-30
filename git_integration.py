"""
git_integration.py — Intégration Git sûre et asynchrone pour la barre d'état du Finder.

Fonctionnalités :
- Détecte le dépôt Git actif, la branche courante (ou HEAD détaché), la liste des
  branches locales ET distantes, l'état de l'arbre de travail.
- Bascule de branche exclusivement via `git switch <branche>` (jamais de --force).
- Récupère les changements distants avec `git pull --ff-only` : jamais de fusion ni
  de rebase, donc jamais de conflit laissé dans le dépôt.
- Lit les commits récents et le détail d'un commit (fichiers, diff).
- Tous les appels subprocess sont sans shell=True et sans --force.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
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
    upstream: str = ""  # branche distante suivie, vide s'il n'y en a pas


@dataclass
class Commit:
    sha: str
    author: str
    timestamp: int
    subject: str
    body: str = ""


@dataclass
class FileChange:
    path: str
    added: Optional[int]  # None pour un fichier binaire
    removed: Optional[int]


@dataclass
class CommitDetail:
    files: list[FileChange]
    diff: str
    truncated: bool = False


PULL_TIMEOUT = 120.0
MAX_DIFF_BYTES = 300_000
MAX_DIFF_LINES = 4000
MAX_LINE_CHARS = 500  # une ligne de code minifié figerait l'affichage


def has_git() -> bool:
    return shutil.which("git") is not None


def _run_git(cwd: str, args: list[str], timeout: float = 4.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def _upstream(repo_root: str) -> str:
    proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _run_git_network(cwd: str, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Commande Git qui passe par le réseau, sans jamais attendre une saisie au terminal.

    Dans sa propre session, ssh n'a pas de terminal où poser une question : il passe par
    la fenêtre du système (askpass) ou échoue, sans accepter seul une clé d'hôte. En cas de délai dépassé, tout le groupe est
    arrêté, sinon ssh survivrait à git.
    """
    proc = subprocess.Popen(
        ["git", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)  # git retire ainsi ses fichiers de verrou
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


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
            upstream=_upstream(repo_root),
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


def pull_sync(repo_root: str, timeout: float = PULL_TIMEOUT) -> tuple[bool, str]:
    """Récupère les changements de la branche suivie, en avance rapide uniquement."""
    if not has_git():
        return False, "git n'est pas installé sur ce système."
    try:
        if not _run_git(repo_root, ["branch", "--show-current"]).stdout.strip():
            return False, "Aucune branche active (HEAD détaché) : choisissez d'abord une branche."
        upstream = _upstream(repo_root)
        if not upstream:
            return False, "Cette branche ne suit aucune branche distante."

        before = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()
        # --no-rebase : le réglage pull.rebase de l'utilisateur ne doit pas réécrire ses commits
        proc = _run_git_network(repo_root, ["pull", "--ff-only", "--no-rebase"], timeout)
        if proc.returncode != 0:
            counts = _run_git(repo_root, ["rev-list", "--left-right", "--count", "HEAD...@{upstream}"])
            ahead, behind = (counts.stdout.split() + ["0", "0"])[:2]
            if ahead != "0" and behind != "0":
                return False, (
                    f"La branche a divergé de {upstream} ({ahead} commit(s) en local, {behind} à distance). "
                    "Rien n'a été modifié : fusionnez ou rebasez depuis un terminal."
                )
            return False, (proc.stderr or proc.stdout or "Échec de `git pull`.").strip()

        count = _run_git(repo_root, ["rev-list", "--count", f"{before}..HEAD"]).stdout.strip()
        if count in ("", "0"):
            return True, f"Déjà à jour avec {upstream}"
        return True, f"{count} commit{'s' if count != '1' else ''} récupéré{'s' if count != '1' else ''} depuis {upstream}"
    except subprocess.TimeoutExpired:
        return False, "Délai dépassé lors de `git pull`."
    except Exception as exc:
        return False, f"Erreur Git : {exc}"


def pull_async(repo_root: str, on_done: Callable[[bool, str], None]) -> None:
    def worker() -> None:
        ok, msg = pull_sync(repo_root)
        GLib.idle_add(on_done, ok, msg)

    threading.Thread(target=worker, daemon=True).start()


def recent_commits_sync(repo_root: str, start: str = "HEAD", skip: int = 0, limit: int = 30) -> tuple[list[Commit], bool]:
    """Commits à partir de `start`, du plus récent au plus ancien, et s'il en reste d'autres."""
    if start != "HEAD" and not re.fullmatch(r"[0-9a-f]{40,64}", start):
        raise ValueError("Identifiant de commit invalide.")
    if _run_git(repo_root, ["rev-parse", "--verify", "--quiet", "HEAD"]).returncode != 0:
        return [], False  # dépôt sans aucun commit
    proc = _run_git(
        repo_root,
        [
            "log", "--no-show-signature", "--no-color", f"--max-count={limit + 1}", f"--skip={skip}",
            "--format=%H%x1f%an%x1f%ct%x1f%s%x1f%b%x1e", start, "--",
        ],
        timeout=15.0,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "Échec de `git log`.")
    commits = []
    for record in proc.stdout.split("\x1e"):
        parts = record.lstrip("\n").split("\x1f", 4)
        if len(parts) == 5:
            sha, author, timestamp, subject, body = parts
            commits.append(Commit(sha, author, int(timestamp), subject, body.strip()))
    return commits[:limit], len(commits) > limit


def _parse_numstat(raw: str) -> list[FileChange]:
    """Sortie de `--numstat -z` ; un renommage y occupe trois champs."""
    fields = iter(raw.split("\0"))
    files = []
    for entry in fields:
        parts = entry.lstrip("\n").split("\t", 2)
        if len(parts) != 3:
            continue
        added, removed, path = parts
        if not path:
            path = f"{next(fields, '')} → {next(fields, '')}"
        binary = added == "-"
        files.append(FileChange(path, None if binary else int(added), None if binary else int(removed)))
    return files


def commit_detail_sync(repo_root: str, sha: str) -> CommitDetail:
    """Fichiers et diff d'un commit ; une fusion est comparée à son premier parent."""
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise ValueError("Identifiant de commit invalide.")
    show = [
        "show", "--no-show-signature", "--format=", "--no-color", "--no-ext-diff", "--no-textconv",
        "-M", "-m", "--first-parent",
    ]
    stats = _run_git(repo_root, [*show, "--numstat", "-z", sha, "--"], timeout=20.0)
    if stats.returncode != 0:
        raise RuntimeError(stats.stderr.strip() or "Échec de `git show`.")

    # Lecture bornée : le diff d'un gros commit peut peser des centaines de Mo
    with subprocess.Popen(
        ["git", *show, "--patch", sha, "--"], cwd=repo_root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdout is not None
        raw = proc.stdout.read(MAX_DIFF_BYTES + 1)
        if len(raw) > MAX_DIFF_BYTES:
            proc.kill()
    lines = raw[:MAX_DIFF_BYTES].decode("utf-8", "replace").replace("\0", "\ufffd").split("\n")
    truncated = len(raw) > MAX_DIFF_BYTES or len(lines) > MAX_DIFF_LINES
    diff = "\n".join(
        line if len(line) <= MAX_LINE_CHARS else line[:MAX_LINE_CHARS] + "…" for line in lines[:MAX_DIFF_LINES]
    )
    return CommitDetail(_parse_numstat(stats.stdout), diff, truncated)


def recent_commits_async(
    repo_root: str, start: str, skip: int, limit: int, on_done: Callable[[list[Commit], bool, str], None],
) -> None:
    def worker() -> None:
        try:
            commits, has_more = recent_commits_sync(repo_root, start, skip, limit)
        except Exception as exc:
            GLib.idle_add(on_done, [], False, f"Erreur Git : {exc}")
        else:
            GLib.idle_add(on_done, commits, has_more, "")

    threading.Thread(target=worker, daemon=True).start()


def commit_detail_async(
    repo_root: str, sha: str, on_done: Callable[[Optional[CommitDetail], str], None],
) -> None:
    def worker() -> None:
        try:
            detail = commit_detail_sync(repo_root, sha)
        except Exception as exc:
            GLib.idle_add(on_done, None, f"Erreur Git : {exc}")
        else:
            GLib.idle_add(on_done, detail, "")

    threading.Thread(target=worker, daemon=True).start()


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
