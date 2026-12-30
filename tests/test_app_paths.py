from pathlib import Path

from app_paths import migrate_config


def test_migrate_config_moves_once_and_never_overwrites(tmp_path: Path) -> None:
    old, new = tmp_path / "ancien", tmp_path / "fila"
    assert not migrate_config(old, new)
    old.mkdir()
    (old / "settings.json").write_text("{}")
    assert migrate_config(old, new)
    assert (new / "settings.json").read_text() == "{}" and not old.exists()

    old.mkdir()
    (old / "settings.json").write_text("autre")
    assert not migrate_config(old, new)
    assert (new / "settings.json").read_text() == "{}"
    assert (old / "settings.json").read_text() == "autre"
