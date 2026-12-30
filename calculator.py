"""
calculator.py — Évaluateur mathématique sécurisé basé sur AST (sans eval()).

Gère :
- Les opérateurs arithmétiques (+, -, *, /, //, %, **)
- Les fonctions usuelles (abs, round, sqrt, sin, cos, tan, log, log10, floor, ceil)
- Les constantes (pi, e)
- Les virgules décimales françaises (ex. `2,5 * 3`) ET les arguments de fonction
  (ex. `round(3.14159, 2)` ou `round(3,14159; 2)`)
- La préservation des entiers (`int`) pour les fonctions qui l'exigent (ex. `round`)
- Des limites strictes sur les puissances pour éviter tout blocage CPU/mémoire.
"""

from __future__ import annotations

import ast
import math
import operator
import re
from typing import Any, Callable, Optional, Union

Number = Union[int, float]

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_SAFE_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": round,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "floor": math.floor,
    "ceil": math.ceil,
}

_SAFE_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}

_MATH_HINT_RE = re.compile(r"^[\d\s+\-*/()%.,;^a-zA-Z_]+$")

# Bornes anti-DoS sur les puissances
MAX_EXPONENT = 100
MAX_RESULT_LOG10 = 100.0  # Résultats plafonnés à ~1e100
MAX_EXPR_LENGTH = 160
MAX_RESULT_LENGTH = 32


def _check_power_bounds(left: Number, right: Number) -> None:
    """Refuse les puissances trop grandes avant exécution."""
    if abs(right) > MAX_EXPONENT:
        raise ValueError("Exposant trop grand")
    if left == 0:
        if right < 0:
            raise ValueError("Division par zéro")
        return
    try:
        estimated_log10 = abs(float(right)) * math.log10(abs(float(left)))
    except (ValueError, OverflowError):
        raise ValueError("Puissance hors limites")
    if estimated_log10 > MAX_RESULT_LOG10:
        raise ValueError("Résultat hors limites")


def _eval_ast(node: ast.AST) -> Number:
    """Évalue récursivement un arbre AST en préservant int vs float."""
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name) and node.id in _SAFE_CONSTS:
        return _SAFE_CONSTS[node.id]
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left = _eval_ast(node.left)
        right = _eval_ast(node.right)
        if isinstance(node.op, ast.Pow):
            _check_power_bounds(left, right)
        result = _BIN_OPS[type(node.op)](left, right)
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            return result
        raise ValueError("Type de résultat non pris en charge")
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_ast(node.operand))
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _SAFE_FUNCS
        and not node.keywords
    ):
        args = [_eval_ast(arg) for arg in node.args]
        if node.func.id == "round":
            if len(args) not in (1, 2):
                raise ValueError("Nombre d'arguments invalide pour round")
            if len(args) == 2:
                ndigits = args[1]
                if not isinstance(ndigits, int):
                    raise ValueError("Le second argument de round doit être un entier")
                return round(args[0], ndigits)
            return round(args[0])
        result = _SAFE_FUNCS[node.func.id](*args)
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            return result
        raise ValueError("Résultat invalide")
    raise ValueError("Expression non autorisée")


def _format_number(value: Number) -> Optional[str]:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, int):
        text = str(value)
        if len(text) > MAX_RESULT_LENGTH:
            return f"{float(value):.6e}"
        return text
    if abs(value - round(value)) < 1e-12 and abs(value) < 1e15:
        return str(int(round(value)))
    formatted = f"{value:.10g}"
    if len(formatted) > MAX_RESULT_LENGTH:
        return f"{value:.6e}"
    return formatted


def _parse_and_eval(expr: str) -> Optional[str]:
    tree = ast.parse(expr, mode="eval")
    value = _eval_ast(tree)
    return _format_number(value)


def safe_calculate(expression: str) -> Optional[str]:
    """Évalue une expression mathématique via AST de façon sécurisée.

    Stratégie pour la virgule décimale française :
    1. Si `;` est présent (ex. `round(3,14159; 2)`), remplace `,` → `.` et `;` → `,`.
    2. Sinon, tente d'abord l'évaluation directe (ex. `round(3.14159, 2)`).
    3. En cas d'échec (ex. `2,5 * 3`), convertit uniquement les virgules entre
       chiffres (`(?<=\\d),(?=\\d)`) en points décimaux et réessaie.
    """
    raw = expression.strip()
    if not raw or len(raw) > MAX_EXPR_LENGTH:
        return None
    if not _MATH_HINT_RE.match(raw):
        return None
    if not any(ch in raw for ch in "+-*/%(") and not any(fn in raw for fn in _SAFE_FUNCS):
        return None

    base = raw.replace("^", "**")

    # Cas explicite : point-virgule comme séparateur d'arguments (style FR)
    if ";" in base:
        fr_expr = base.replace(",", ".").replace(";", ",")
        try:
            return _parse_and_eval(fr_expr)
        except Exception:
            return None

    # Tentative 1 : syntaxe standard (point décimal, virgule = séparateur d'arguments)
    try:
        return _parse_and_eval(base)
    except Exception:
        pass

    # Tentative 2 : virgule décimale française (uniquement entre deux chiffres)
    if "," in base:
        decimal_fixed = re.sub(r"(?<=\d),(?=\d)", ".", base)
        try:
            return _parse_and_eval(decimal_fixed)
        except Exception:
            return None

    return None
