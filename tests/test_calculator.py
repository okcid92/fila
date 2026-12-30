"""Tests unitaires pour la calculatrice AST sécurisée (calculator.py)."""

from __future__ import annotations

import pytest

from calculator import safe_calculate


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("254 * 18", "4572"),
        ("(100 + 50) / 3", "50"),
        ("sqrt(16) + 2^3", "12"),
        ("round(3.14159, 2)", "3.14"),
        ("round(3.14159,2)", "3.14"),
        ("round(3,14159; 2)", "3.14"),
        ("2,5 * 4", "10"),
        ("1,5 + 2,25", "3.75"),
        ("round(2.5)", "2"),
        ("abs(-42)", "42"),
        ("10 // 3", "3"),
        ("10 % 3", "1"),
    ],
)
def test_valid_calculations(expr: str, expected: str) -> None:
    assert safe_calculate(expr) == expected


@pytest.mark.parametrize(
    "expr",
    [
        "firefox",
        "42",
        "",
        "   ",
        "__import__('os').system('ls')",
        "open('/etc/passwd')",
        "2 ** 1000",
        "10 ** 400",
        "round(3.14159, 2.5)",
        "1 / 0",
        "2**3**5",
        "(1, 2, 3)",
    ],
)
def test_rejected_or_dangerous_expressions(expr: str) -> None:
    assert safe_calculate(expr) is None
