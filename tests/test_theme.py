"""Palette de l'apparence : verre et repli opaque."""

import re

import pytest

pytest.importorskip("gi")
import theme


@pytest.mark.parametrize("dark", [False, True])
def test_palette_sans_verre_reste_opaque(dark):
    css = theme.palette_css(dark, "blue")
    assert "backdrop-filter" not in css
    assert re.search(r"@define-color bg_window #[0-9a-f]{6};", css)


@pytest.mark.parametrize("dark", [False, True])
def test_palette_verre_translucide_et_floutee(dark):
    css = theme.palette_css(dark, "blue", glass=True)
    assert "backdrop-filter" in css
    assert re.search(r"@define-color bg_window rgba", css)


def test_le_verre_ne_fait_que_remplacer_des_couleurs_existantes():
    assert set(theme.GLASS) <= set(theme.PALETTE)


def test_couleurs_de_la_feuille_de_style_definies():
    css = re.sub(r"/\*.*?\*/", "", (theme.APP_DIR / "style.css").read_text(encoding="utf-8"), flags=re.S)
    used = set(re.findall(r"@(\w+)", css))
    assert used <= set(theme.PALETTE) | {"accent"}
