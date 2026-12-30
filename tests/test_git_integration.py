"""Tests unitaires pour git_integration.py dans un dépôt temporaire."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from git_integration import get_git_status_sync, switch_branch_sync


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
