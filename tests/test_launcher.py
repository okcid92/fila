"""Lanceur fila.sh : action de l'instance en cours, sinon démarrage de Python."""

import os
import subprocess
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parent.parent / "fila.sh"


def run(tmp_path: Path, running: bool, *args: str) -> list[str]:
    """Lance fila.sh avec de faux gapplication et python3 ; renvoie les commandes appelées."""
    log = tmp_path / "log"
    for name, code in (("gapplication", 0 if running else 1), ("python3", 0)):
        fake = tmp_path / name
        fake.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit {code}\n')
        fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin"}
    subprocess.run(["sh", str(LAUNCHER), *args], env=env, check=True)
    return log.read_text().splitlines()


@pytest.mark.parametrize("option", ["--spotlight", "--finder"])
def test_running_instance_is_called_without_python(tmp_path, option):
    calls = run(tmp_path, True, option)
    assert calls == [f"gapplication action org.kali.Fila {option[2:]}"]


def test_falls_back_to_python_when_not_running(tmp_path):
    calls = run(tmp_path, False, "--spotlight")
    assert [c.split()[0] for c in calls] == ["gapplication", "python3"]
    assert calls[1].endswith("main.py --spotlight")


@pytest.mark.parametrize("args", [(), ("--quit",), ("--finder", "--path", "/tmp"), ("/tmp/a b",)])
def test_other_commands_go_to_python(tmp_path, args):
    calls = run(tmp_path, True, *args)
    assert len(calls) == 1 and calls[0].startswith("python3")
