"""Tests unitaires pour git_integration.py dans un dépôt temporaire."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from git_integration import commit_detail_sync, get_git_status_sync, pull_sync, recent_commits_sync, switch_branch_sync


@pytest.mark.skipif(shutil.which("git") is None, reason="git non installé")
def test_git_status_and_switch_no_force(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("v1\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "branch", "feature"], cwd=repo, check=True)

    status = get_git_status_sync(str(repo))
    assert status.is_repo
    assert status.branch == "main"
    assert set(status.branches) == {"main", "feature"}
    # Pas de remote configuré dans le repo de test → liste vide
    assert isinstance(status.branches_remote, list)
    assert not status.dirty

    # Bascule propre via git switch
    ok, msg = switch_branch_sync(str(repo), "feature")
    assert ok, msg
    assert get_git_status_sync(str(repo)).branch == "feature"

    # Nom invalide / option injectée refusée
    ok_bad, _ = switch_branch_sync(str(repo), "--force")
    assert not ok_bad


def test_git_status_outside_repo(tmp_path: Path) -> None:
    status = get_git_status_sync(str(tmp_path))
    assert not status.is_repo


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-m", name)


@pytest.fixture
def clones(tmp_path: Path) -> tuple[Path, Path]:
    """Deux clones d'un même dépôt : le premier publie, le second récupère."""
    if shutil.which("git") is None:
        pytest.skip("git non installé")
    _git(tmp_path, "init", "--bare", "-b", "main", "origin.git")
    result = []
    for name in ("a", "b"):
        _git(tmp_path, "clone", "origin.git", name)
        repo = tmp_path / name
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        if name == "a":
            _commit(repo, "base.txt", "v1\n")
            _git(repo, "push", "-u", "origin", "main")
        result.append(repo)
    return result[0], result[1]


def test_pull_fast_forward_then_up_to_date(clones: tuple[Path, Path]) -> None:
    a, b = clones
    assert get_git_status_sync(str(b)).upstream == "origin/main"
    _commit(a, "nouveau.txt", "x\n")
    _git(a, "push")

    ok, msg = pull_sync(str(b))
    assert ok, msg
    assert msg.startswith("1 commit récupéré")
    assert (b / "nouveau.txt").exists()

    ok, msg = pull_sync(str(b))
    assert ok and msg.startswith("Déjà à jour")


def test_pull_diverged_changes_nothing_even_with_pull_rebase(clones: tuple[Path, Path]) -> None:
    a, b = clones
    _git(b, "config", "pull.rebase", "true")
    _commit(a, "distant.txt", "x\n")
    _git(a, "push")
    _commit(b, "local.txt", "y\n")
    head = _git(b, "rev-parse", "HEAD")

    ok, msg = pull_sync(str(b))
    assert not ok and "divergé" in msg
    assert _git(b, "rev-parse", "HEAD") == head
    assert not get_git_status_sync(str(b)).dirty


def test_pull_keeps_uncommitted_changes(clones: tuple[Path, Path]) -> None:
    a, b = clones
    _commit(a, "base.txt", "v2\n")
    _git(a, "push")
    (b / "base.txt").write_text("travail en cours\n")

    ok, msg = pull_sync(str(b))
    assert not ok and msg
    assert (b / "base.txt").read_text() == "travail en cours\n"


def test_pull_without_upstream_or_branch(clones: tuple[Path, Path]) -> None:
    _a, b = clones
    _git(b, "switch", "-c", "locale")
    assert get_git_status_sync(str(b)).upstream == ""
    assert not pull_sync(str(b))[0]
    _git(b, "switch", "--detach")
    ok, msg = pull_sync(str(b))
    assert not ok and "HEAD détaché" in msg


def test_recent_commits_pages_and_detail(clones: tuple[Path, Path]) -> None:
    a, _b = clones
    (a / "base.txt").rename(a / "renommé.txt")
    (a / "image.bin").write_bytes(b"\0\1\2")
    (a / "latin.txt").write_bytes("été\n".encode("latin-1"))
    _git(a, "add", "-A")
    _git(a, "commit", "-m", "Titre", "-m", "Corps\nsur deux lignes")

    commits, more = recent_commits_sync(str(a), limit=1)
    assert more and len(commits) == 1
    assert (commits[0].subject, commits[0].body, commits[0].author) == ("Titre", "Corps\nsur deux lignes", "Test")
    older, more = recent_commits_sync(str(a), commits[0].sha, skip=1, limit=1)
    assert not more and older[0].subject == "base.txt"

    detail = commit_detail_sync(str(a), commits[0].sha)
    files = {f.path: (f.added, f.removed) for f in detail.files}
    assert files == {"base.txt → renommé.txt": (0, 0), "image.bin": (None, None), "latin.txt": (1, 0)}
    assert "diff --git" in detail.diff and not detail.truncated
    # Le tout premier commit n'a pas de parent
    assert commit_detail_sync(str(a), older[0].sha).files[0].path == "base.txt"


def test_merge_commit_detail_and_large_diff(clones: tuple[Path, Path]) -> None:
    a, _b = clones
    _git(a, "switch", "-c", "autre")
    _commit(a, "gros.txt", "ligne\n" * 10_000)
    _git(a, "switch", "main")
    _git(a, "merge", "--no-ff", "-m", "fusion", "autre")
    detail = commit_detail_sync(str(a), recent_commits_sync(str(a))[0][0].sha)
    assert [f.path for f in detail.files] == ["gros.txt"]
    assert detail.truncated


def test_recent_commits_empty_repo_and_bad_sha(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git non installé")
    _git(tmp_path, "init")
    assert recent_commits_sync(str(tmp_path)) == ([], False)
    with pytest.raises(ValueError):
        commit_detail_sync(str(tmp_path), "--output=x")
