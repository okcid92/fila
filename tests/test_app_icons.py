"""Icônes d'applications converties en images, et phrase d'avancement de l'index."""

from pathlib import Path

from app_icons import render_icon_sync
from file_index import progress_text

ICONS = Path(__file__).resolve().parent.parent / "icons"


def test_svg_icon_becomes_a_texture() -> None:
    texture = render_icon_sync(str(next(ICONS.rglob("kms-folder.svg"))), 48)
    assert texture is not None
    assert max(texture.get_width(), texture.get_height()) == 48


def test_unreadable_icon_is_ignored(tmp_path: Path) -> None:
    broken = tmp_path / "x.svg"
    broken.write_text("pas une image")
    assert render_icon_sync(str(broken), 48) is None
    assert render_icon_sync(str(tmp_path / "absent.svg"), 48) is None


def test_progress_text_only_while_indexing() -> None:
    assert progress_text((1000, 0, 0)) == ""
    text = progress_text((602682, 12, 4))
    assert "Indexation en cours" in text and "le système et les disques" in text and "602\u202f682" in text
    assert "Indexation en cours" in progress_text(None)
