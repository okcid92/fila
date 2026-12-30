import pytest

from spotlight_extensions import EXTENSIONS, UNIT_EXTENSIONS, find_categories, find_extensions, get_extension
from units import CATEGORIES, MONEY, category, convert, convert_units, find_unit, format_number, matching_units, split_measure
from web_answers import currency_code


@pytest.mark.parametrize("query, expected", [
    ("10 km en mi", "6,2137 mi"), ("5 litres en ml", "5000 mL"), ("1 m3 en litres", "1000 L"), ("90 km/h en m/s", "25 m/s"),
    ("2 hectares en m2", "20\u202f000 m²"), ("-40 c en f", "-40 °F"), ("0 k en c", "-273,15 °C"), ("3 semaines en jours", "21 j"),
    ("1 000 g en kg", "1 kg"), ("10 km en kg", None), ("10 km", None), ("rapport 2026 en pdf", None),
])
def test_convert_units(query: str, expected) -> None:
    assert convert_units(query) == expected


def test_units_are_unambiguous_and_reversible() -> None:
    for group in CATEGORIES:
        forms = [f.casefold() for u in group.units for f in {u.symbol, *u.aliases}]
        assert len(forms) == len(set(forms)), group.key
        assert len(group.units) <= 11  # MAX_RESULTS
        for unit in group.units:
            assert find_unit(group.units, unit.symbol) is unit
            if group.key == MONEY:
                assert currency_code(unit.symbol) is not None
            else:
                assert convert(convert(7, group.units[0], unit), unit, group.units[0]) == pytest.approx(7)


def test_partial_input() -> None:
    assert split_measure("10") == (10, "", "")
    assert split_measure("1 500,5 km en") == (1500.5, "km", "")
    assert split_measure("km") is None
    distance = category("distance").units
    assert [u.symbol for u in matching_units(distance, "kilo")] == ["km"]
    assert matching_units(distance, "") == list(distance)


def test_format_number() -> None:
    assert [format_number(v) for v in (0, 1234, 12345.5, 0.1 + 0.2, 1e-9)] == ["0", "1234", "12\u202f345,5", "0,3", "1e-09"]


def test_find_extensions() -> None:
    assert find_extensions("") == list(EXTENSIONS)
    assert [e.key for e in find_extensions("presse")] == ["presse"]
    assert [e.key for e in find_extensions("conv")] == ["convertir"]
    assert [e.key for e in find_extensions("Températ")] == ["convertir:temperature"]
    assert find_extensions("pre", min_length=4) == []
    assert find_extensions("ls -la") == []
    assert find_categories("") == list(UNIT_EXTENSIONS)
    assert get_extension("convertir:volume").label == "Volume"
