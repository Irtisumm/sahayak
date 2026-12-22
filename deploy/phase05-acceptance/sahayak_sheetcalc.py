#!/usr/bin/env python3
"""Independent spreadsheet formula parser, evaluator and XLSX cell reader.

Shared by the deterministic workbook generator
(``sahayak_workbook.py``) and the acceptance validator
(``run_acceptance.py``) so a workbook's formulas are *calculated*, not just
structurally inspected. Standard library only (zipfile + ElementTree), so it
runs in the Sandbox host Python as well as inside the worker image.

Supported formula grammar: numbers, quoted text, booleans, cell references and
ranges (optionally sheet-qualified), arithmetic/comparison/concat operators and
the whitelisted functions defined in ``ALLOWED_FUNCTIONS``. Evaluation detects:

* invalid syntax / unknown tokens / unknown functions / unknown sheets,
* circular references (any cycle),
* operand type errors (text used in arithmetic, non-numeric comparisons
  excluded),
* aggregate ranges (SUM/AVERAGE/MIN/MAX) that contain text values but no
  numeric values at all — the classic "sum of text-formatted money" defect.

``check_workbook_formulas(path)`` parses an ``.xlsx`` file and returns a list
of human-readable issues (empty = every formula parsed and evaluated cleanly).
"""

from __future__ import annotations

import math
import re
import zipfile
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree

MAX_ERRORS = 20

ALLOWED_FUNCTIONS = frozenset(
    {
        "SUM",
        "AVERAGE",
        "MIN",
        "MAX",
        "ROUND",
        "ROUNDUP",
        "ROUNDDOWN",
        "IF",
        "IFERROR",
        "ABS",
        "COUNT",
        "COUNTA",
        "SUMIF",
        "SUMIFS",
        "SUMPRODUCT",
        "AND",
        "OR",
        "NOT",
        "INT",
        "MOD",
        "POWER",
        "SQRT",
        "TEXT",
        "CONCATENATE",
        "LEN",
        "LEFT",
        "RIGHT",
        "MID",
        "TRIM",
        "UPPER",
        "LOWER",
    }
)

_CELL_RE = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})$")
_REF_RE = re.compile(r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})")
_SHEET_PREFIX_RE = re.compile(r"(?:'([^']{1,31})'|([A-Za-z_][A-Za-z0-9_.]{0,30}))!\s*")
_NUMBER_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_QUOTED_RE = re.compile(r'"(?:[^"\\\n\r]{0,120})"')


class Text(str):
    """A literal text cell value that must never be treated as a formula."""


class SheetError(Exception):
    """A formula cannot be parsed or evaluated."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class _Range:
    sheet: str
    start_col: int
    start_row: int
    end_col: int
    end_row: int
    label: str

    def cells(self) -> list[tuple[int, int]]:
        return [
            (column, row)
            for row in range(self.start_row, self.end_row + 1)
            for column in range(self.start_col, self.end_col + 1)
        ]


def column_index(column: str) -> int:
    value = 0
    for char in column:
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value


def column_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def parse_cell_ref(ref: str) -> tuple[int, int]:
    match = _CELL_RE.match(ref.strip().upper())
    if match is None:
        raise SheetError("syntax", f"invalid cell reference {ref!r}")
    return column_index(match.group(1)), int(match.group(2))


# ── lexer ─────────────────────────────────────────────────────────────────

_TOKEN_SPEC = (
    ("ws", r"\s+"),
    ("num", r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?%?"),
    ("str", r'"(?:[^"\\\n\r]{0,120})"'),
    # Order matters: sheet-qualified references, ranges and plain references
    # must be tried before bare identifiers (SUM, TRUE, ...).
    (
        "sheet",
        r"(?:'[^']{1,31}'|[A-Za-z_][A-Za-z0-9_.]*)\s*!\s*\$?[A-Za-z]{1,3}\$?[0-9]{1,7}"
        r"(?::\$?[A-Za-z]{1,3}\$?[0-9]{1,7})?",
    ),
    ("range", r"\$?[A-Za-z]{1,3}\$?[0-9]{1,7}:\$?[A-Za-z]{1,3}\$?[0-9]{1,7}"),
    ("ref", r"\$?[A-Za-z]{1,3}\$?[0-9]{1,7}"),
    ("ident", r"[A-Za-z_][A-Za-z0-9_.]*"),
    ("op", r"<=|>=|<>|[+\-*/^&=<>(),%]"),
)
_TOKEN_RE = re.compile(
    "|".join(f"(?P<{name}_{i}>{pattern})" for i, (name, pattern) in enumerate(_TOKEN_SPEC))
)


def _tokenize(body: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    cursor = 0
    length = len(body)
    while cursor < length:
        match = _TOKEN_RE.match(body, cursor)
        if match is None:
            raise SheetError("syntax", f"unsupported token near {body[cursor : cursor + 12]!r}")
        group = match.lastgroup
        if group is None:
            raise SheetError("syntax", f"unsupported token near {body[cursor : cursor + 12]!r}")
        kind, text = group.split("_")[0], match.group(0)
        if kind == "ws":
            cursor = match.end()
            continue
        tokens.append((kind, text))
        cursor = match.end()
    tokens.append(("eof", ""))
    return tokens


# ── parser (AST nodes are tuples) ─────────────────────────────────────────


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> tuple[str, str]:
        return self.tokens[self.pos]

    def next(self) -> tuple[str, str]:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def expect(self, kind: str, text: str | None = None) -> tuple[str, str]:
        token = self.next()
        if token[0] != kind or (text is not None and token[1] != text):
            raise SheetError("syntax", f"expected {text or kind}, found {token[1] or token[0]!r}")
        return token

    def parse(self) -> Any:
        if self.peek()[0] == "eof":
            raise SheetError("syntax", "formula has no expression")
        node = self.comparison()
        if self.peek()[0] != "eof":
            raise SheetError("syntax", f"unexpected trailing token {self.peek()[1]!r}")
        return node

    def comparison(self) -> Any:
        node = self.concat()
        while self.peek()[0] == "op" and self.peek()[1] in {"=", "<>", "<", ">", "<=", ">="}:
            op = self.next()[1]
            node = ("bin", op, node, self.concat())
        return node

    def concat(self) -> Any:
        node = self.additive()
        while self.peek() == ("op", "&"):
            self.next()
            node = ("bin", "&", node, self.additive())
        return node

    def additive(self) -> Any:
        node = self.multiplicative()
        while self.peek()[0] == "op" and self.peek()[1] in {"+", "-"}:
            op = self.next()[1]
            node = ("bin", op, node, self.multiplicative())
        return node

    def multiplicative(self) -> Any:
        node = self.power()
        while self.peek()[0] == "op" and self.peek()[1] in {"*", "/"}:
            op = self.next()[1]
            node = ("bin", op, node, self.power())
        return node

    def power(self) -> Any:
        node = self.unary()
        while self.peek() == ("op", "^"):
            self.next()
            node = ("bin", "^", node, self.unary())
        return node

    def unary(self) -> Any:
        if self.peek()[0] == "op" and self.peek()[1] in {"+", "-"}:
            op = self.next()[1]
            node = self.unary()
            return ("unary", op, node)
        return self.postfix()

    def postfix(self) -> Any:
        node = self.primary()
        while self.peek() == ("op", "%"):
            self.next()
            node = ("pct", node)
        return node

    def primary(self) -> Any:
        kind, text = self.peek()
        if kind == "num":
            self.next()
            if text.endswith("%"):
                return ("num", float(text[:-1]) / 100.0)
            return ("num", float(text))
        if kind == "str":
            self.next()
            return ("str", text[1:-1])
        if kind == "sheet":
            self.next()
            return self._qualified_ref(text)
        if kind == "ident":
            self.next()
            upper = text.upper()
            if self.peek() == ("op", "("):
                if upper not in ALLOWED_FUNCTIONS:
                    raise SheetError("syntax", f"function {text} is not allowed")
                self.next()
                args: list[Any] = []
                if self.peek() != ("op", ")"):
                    while True:
                        args.append(self.comparison())
                        if self.peek() == ("op", ","):
                            self.next()
                            continue
                        break
                self.expect("op", ")")
                return ("call", upper, args)
            if upper in {"TRUE", "FALSE"}:
                return ("bool", upper == "TRUE")
            raise SheetError("syntax", f"unsupported identifier {text!r}")
        if kind == "range":
            self.next()
            start, end = text.split(":", 1)
            start_col, start_row = parse_cell_ref(start)
            end_col, end_row = parse_cell_ref(end)
            return ("range", None, start_col, start_row, end_col, end_row, text.upper())
        if kind == "ref":
            self.next()
            column, row = parse_cell_ref(text)
            return ("ref", None, column, row, text.upper())
        if kind == "op" and text == "(":
            self.next()
            node = self.comparison()
            self.expect("op", ")")
            return node
        raise SheetError("syntax", f"unexpected token {text or kind!r}")

    def _qualified_ref(self, text: str) -> Any:
        match = _SHEET_PREFIX_RE.match(text)
        if match is None:
            raise SheetError("syntax", f"invalid sheet reference {text!r}")
        sheet = (match.group(1) or match.group(2) or "").strip()
        rest = text[match.end() :].strip()
        if ":" in rest:
            start, end = rest.split(":", 1)
            start_col, start_row = parse_cell_ref(start)
            end_col, end_row = parse_cell_ref(end)
            return ("range", sheet, start_col, start_row, end_col, end_row, text.strip())
        column, row = parse_cell_ref(rest)
        return ("ref", sheet, column, row, text.strip())


def parse_formula(formula: str) -> Any:
    text = formula.strip()
    if not text.startswith("="):
        raise SheetError("syntax", "formula must start with '='")
    body = text[1:]
    if not body.strip():
        raise SheetError("syntax", "formula has no expression")
    return _Parser(_tokenize(body)).parse()


# ── evaluator ─────────────────────────────────────────────────────────────


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _num(value: Any, where: str) -> float:
    if _is_number(value):
        return float(value)
    if value is None:
        return 0.0  # blank cells count as zero, like Excel
    if isinstance(value, str) and value.strip() == "":
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    raise SheetError("type", f"{where}: text value {str(value)[:40]!r} used in arithmetic")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if _is_number(value):
        return float(value) != 0.0
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().upper() == "TRUE"
    return bool(value)


def _compare(op: str, left: Any, right: Any) -> bool:
    a: Any
    b: Any
    if _is_number(left) and _is_number(right):
        a, b = float(left), float(right)
    elif isinstance(left, str) and isinstance(right, str):
        a, b = left.casefold(), right.casefold()
    elif isinstance(left, bool) and isinstance(right, bool):
        a, b = left, right
    elif left is None and isinstance(right, str):
        a, b = "", right.casefold()
    elif right is None and isinstance(left, str):
        a, b = left.casefold(), ""
    elif left is None and _is_number(right):
        a, b = 0.0, float(right)
    elif right is None and _is_number(left):
        a, b = float(left), 0.0
    else:
        # Mixed number/text: numbers sort before text, like Excel.
        a = (0, float(left)) if _is_number(left) else (1, str(left).casefold())
        b = (0, float(right)) if _is_number(right) else (1, str(right).casefold())
    comparisons: dict[str, bool] = {
        "=": a == b,
        "<>": a != b,
        "<": a < b,
        ">": a > b,
        "<=": a <= b,
        ">=": a >= b,
    }
    if op not in comparisons:
        raise SheetError("syntax", f"unsupported comparison operator {op!r}")
    return comparisons[op]


class Evaluator:
    """Evaluates a workbook cell map with cycle detection and memoization."""

    def __init__(self, sheets: dict[str, dict[str, Any]]) -> None:
        self.sheets: dict[str, dict[str, Any]] = {}
        self.canonical: dict[str, str] = {}
        for name, cells in sheets.items():
            self.canonical[name.casefold()] = name
            self.sheets[name] = {ref.upper(): value for ref, value in cells.items()}
        self._cache: dict[tuple[str, str], Any] = {}
        self._stack: list[str] = []

    def _sheet(self, name: str) -> str:
        canonical = self.canonical.get(name.casefold())
        if canonical is None:
            raise SheetError("ref", f"unknown sheet reference {name!r}")
        return canonical

    def cell_value(self, sheet: str, column: int, row: int) -> Any:
        canonical = self._sheet(sheet)
        ref = f"{column_letter(column)}{row}"
        key = (canonical, ref)
        if key in self._cache:
            return self._cache[key]
        raw = self.sheets[canonical].get(ref)
        if isinstance(raw, str) and not isinstance(raw, Text) and raw.startswith("="):
            marker = f"{canonical}!{ref}"
            if marker in self._stack:
                cycle = " -> ".join([*self._stack[self._stack.index(marker) :], marker])
                raise SheetError("cycle", f"circular reference: {cycle}")
            self._stack.append(marker)
            try:
                ast = parse_formula(raw)
                value = self._eval(ast, canonical)
            finally:
                self._stack.pop()
            self._cache[key] = value
            return value
        value = raw
        self._cache[key] = value
        return value

    def _range_values(self, node: Any, current_sheet: str) -> tuple[list[Any], _Range]:
        _kind, sheet_name, c1, r1, c2, r2, label = node
        target = self._sheet(sheet_name) if sheet_name else current_sheet
        if c1 > c2:
            c1, c2 = c2, c1
        if r1 > r2:
            r1, r2 = r2, r1
        cell_range = _Range(target, c1, r1, c2, r2, label)
        return [
            self.cell_value(target, column, row) for column, row in cell_range.cells()
        ], cell_range

    def _eval(self, node: Any, sheet: str) -> Any:
        kind = node[0]
        if kind == "num":
            return node[1]
        if kind == "str":
            return node[1]
        if kind == "bool":
            return node[1]
        if kind == "ref":
            _kind, sheet_name, column, row, _label = node
            target = self._sheet(sheet_name) if sheet_name else sheet
            return self.cell_value(target, column, row)
        if kind == "range":
            raise SheetError("syntax", f"range {node[6]} used outside a function")
        if kind == "unary":
            value = _num(self._eval(node[2], sheet), "unary")
            return -value if node[1] == "-" else value
        if kind == "pct":
            return _num(self._eval(node[1], sheet), "percent") / 100.0
        if kind == "bin":
            op = node[1]
            left = self._eval(node[2], sheet)
            right = self._eval(node[3], sheet)
            if op in {"+", "-", "*", "/", "^"}:
                a = _num(left, "arithmetic")
                b = _num(right, "arithmetic")
                if op == "+":
                    return a + b
                if op == "-":
                    return a - b
                if op == "*":
                    return a * b
                if op == "/":
                    if b == 0:
                        raise SheetError("type", "division by zero")
                    return a / b
                return a**b
            if op == "&":
                return _text(left) + _text(right)
            return _compare(op, left, right)
        if kind == "call":
            return self._call(node[1], node[2], sheet)
        raise SheetError("syntax", f"unknown expression node {kind!r}")

    def _values_for_aggregate(
        self, args: list[Any], sheet: str, function: str
    ) -> tuple[list[float], list[tuple[str, int, list[Any], _Range]]]:
        numbers: list[float] = []
        ranges: list[tuple[str, int, list[Any], _Range]] = []
        for arg in args:
            if arg[0] == "range":
                values, cell_range = self._range_values(arg, sheet)
                numeric = sum(1 for v in values if _is_number(v))
                texts = sum(1 for v in values if isinstance(v, str) and v.strip() != "")
                if numeric == 0 and texts > 0:
                    raise SheetError(
                        "range",
                        f"{function} range {cell_range.label} contains text values but no "
                        "numeric values (store amounts as numbers, not text)",
                    )
                numbers.extend(float(v) for v in values if _is_number(v))
                ranges.append((arg[1] or sheet, 0, values, cell_range))
            else:
                value = self._eval(arg, sheet)
                if value is None:
                    continue
                if _is_number(value):
                    numbers.append(float(value))
                elif isinstance(value, str) and value.strip() == "":
                    continue
                elif isinstance(value, bool):
                    numbers.append(1.0 if value else 0.0)
                else:
                    raise SheetError(
                        "type",
                        f"{function} argument is text {str(value)[:40]!r}, not a number",
                    )
        return numbers, ranges

    def _eval_one(self, node: Any, sheet: str) -> Any:
        if node[0] == "range":
            raise SheetError("syntax", f"range {node[6]} cannot be used as a single value")
        return self._eval(node, sheet)

    def _call(self, name: str, args: list[Any], sheet: str) -> Any:
        if name == "IF":
            if not 2 <= len(args) <= 3:
                raise SheetError("syntax", "IF expects 2 or 3 arguments")
            condition = _truthy(self._eval_one(args[0], sheet))
            if condition:
                return self._eval_one(args[1], sheet)
            return self._eval_one(args[2], sheet) if len(args) == 3 else False
        if name == "IFERROR":
            if len(args) != 2:
                raise SheetError("syntax", "IFERROR expects 2 arguments")
            try:
                return self._eval_one(args[0], sheet)
            except SheetError:
                return self._eval_one(args[1], sheet)
        if name == "AND":
            return all(_truthy(self._eval_one(arg, sheet)) for arg in args)
        if name == "OR":
            return any(_truthy(self._eval_one(arg, sheet)) for arg in args)
        if name == "NOT":
            return not _truthy(self._eval_one(args[0], sheet))
        if name == "SUM":
            numbers, _ranges = self._values_for_aggregate(args, sheet, name)
            return sum(numbers)
        if name == "AVERAGE":
            numbers, _ranges = self._values_for_aggregate(args, sheet, name)
            if not numbers:
                raise SheetError("type", "AVERAGE has no numeric values")
            return sum(numbers) / len(numbers)
        if name in {"MIN", "MAX"}:
            numbers, _ranges = self._values_for_aggregate(args, sheet, name)
            if not numbers:
                return 0.0
            return min(numbers) if name == "MIN" else max(numbers)
        if name == "COUNT":
            count_num = 0
            for arg in args:
                if arg[0] == "range":
                    values, _ = self._range_values(arg, sheet)
                    count_num += sum(1 for v in values if _is_number(v))
                elif _is_number(self._eval_one(arg, sheet)):
                    count_num += 1
            return float(count_num)
        if name == "COUNTA":
            count = 0
            for arg in args:
                if arg[0] == "range":
                    values, _ = self._range_values(arg, sheet)
                    count += sum(1 for v in values if v not in (None, ""))
                elif self._eval_one(arg, sheet) not in (None, ""):
                    count += 1
            return float(count)
        if name in {"ROUND", "ROUNDUP", "ROUNDDOWN"}:
            if len(args) != 2:
                raise SheetError("syntax", f"{name} expects 2 arguments")
            value = _num(self._eval_one(args[0], sheet), name)
            digits = int(_num(self._eval_one(args[1], sheet), name))
            factor = 10**digits
            if name == "ROUND":
                return math.floor(abs(value) * factor + 0.5) / factor * (1 if value >= 0 else -1)
            if name == "ROUNDUP":
                return math.ceil(abs(value) * factor) / factor * (1 if value >= 0 else -1)
            return math.floor(abs(value) * factor) / factor * (1 if value >= 0 else -1)
        if name == "ABS":
            return abs(_num(self._eval_one(args[0], sheet), name))
        if name == "INT":
            return float(math.floor(_num(self._eval_one(args[0], sheet), name)))
        if name == "MOD":
            a = _num(self._eval_one(args[0], sheet), name)
            b = _num(self._eval_one(args[1], sheet), name)
            if b == 0:
                raise SheetError("type", "MOD divisor is zero")
            return a % b
        if name == "POWER":
            return _num(self._eval_one(args[0], sheet), name) ** _num(
                self._eval_one(args[1], sheet), name
            )
        if name == "SQRT":
            value = _num(self._eval_one(args[0], sheet), name)
            if value < 0:
                raise SheetError("type", "SQRT of a negative number")
            return math.sqrt(value)
        if name == "SUMPRODUCT":
            if not args:
                raise SheetError("syntax", "SUMPRODUCT needs at least one argument")
            columns: list[list[float]] = []
            length: int | None = None
            for arg in args:
                if arg[0] == "range":
                    values, _ = self._range_values(arg, sheet)
                    nums = [float(v) if _is_number(v) else 0.0 for v in values]
                else:
                    value = self._eval_one(arg, sheet)
                    nums = [float(value) if _is_number(value) else 0.0]
                if length is None:
                    length = len(nums)
                elif len(nums) != length:
                    raise SheetError("type", "SUMPRODUCT ranges differ in size")
                columns.append(nums)
            return sum(math.prod(items) for items in zip(*columns, strict=True))
        if name in {"SUMIF", "SUMIFS"}:
            if name == "SUMIF":
                if not 2 <= len(args) <= 3:
                    raise SheetError("syntax", "SUMIF expects 2 or 3 arguments")
                criteria_range = args[0]
                if criteria_range[0] != "range":
                    raise SheetError("syntax", "SUMIF criteria must be a range")
                criteria = self._eval_one(args[1], sheet)
                if len(args) == 2:
                    sum_values, _ = self._range_values(criteria_range, sheet)
                else:
                    if args[2][0] != "range":
                        raise SheetError("syntax", "SUMIF sum_range must be a range")
                    sum_values, _ = self._range_values(args[2], sheet)
                criteria_values, _ = self._range_values(criteria_range, sheet)
                total = 0.0
                for criterion_value, value in zip(criteria_values, sum_values, strict=False):
                    if _matches_criteria(criterion_value, criteria) and _is_number(value):
                        total += float(value)
                return total
            if len(args) < 3 or len(args) % 2 == 0:
                raise SheetError("syntax", "SUMIFS expects sum_range and criteria pairs")
            if args[0][0] != "range":
                raise SheetError("syntax", "SUMIFS sum_range must be a range")
            sum_values, sum_range = self._range_values(args[0], sheet)
            pairs: list[tuple[list[Any], Any]] = []
            for index in range(1, len(args), 2):
                criterion_range = args[index]
                if criterion_range[0] != "range":
                    raise SheetError("syntax", "SUMIFS criteria must be a range")
                values, _ = self._range_values(criterion_range, sheet)
                if len(values) != len(sum_values):
                    raise SheetError("type", f"SUMIFS ranges differ in size from {sum_range.label}")
                pairs.append((values, self._eval_one(args[index + 1], sheet)))
            total = 0.0
            for position, value in enumerate(sum_values):
                if _is_number(value) and all(
                    _matches_criteria(values[position], criteria) for values, criteria in pairs
                ):
                    total += float(value)
            return total
        if name == "TEXT":
            if len(args) != 2:
                raise SheetError("syntax", "TEXT expects 2 arguments")
            value = self._eval_one(args[0], sheet)
            if _is_number(value):
                digits = 2 if "." in _text(self._eval_one(args[1], sheet)) else 0
                return f"{float(value):,.{digits}f}"
            return _text(value)
        if name == "CONCATENATE":
            return "".join(_text(self._eval_one(arg, sheet)) for arg in args)
        if name == "LEN":
            return float(len(_text(self._eval_one(args[0], sheet))))
        if name in {"LEFT", "RIGHT"}:
            text = _text(self._eval_one(args[0], sheet))
            count = int(_num(self._eval_one(args[1], sheet), name)) if len(args) > 1 else 1
            return text[:count] if name == "LEFT" else (text[-count:] if count > 0 else "")
        if name == "MID":
            text = _text(self._eval_one(args[0], sheet))
            start = int(_num(self._eval_one(args[1], sheet), name))
            count = int(_num(self._eval_one(args[2], sheet), name))
            return text[max(0, start - 1) : max(0, start - 1) + max(0, count)]
        if name == "TRIM":
            return " ".join(_text(self._eval_one(args[0], sheet)).split())
        if name in {"UPPER", "LOWER"}:
            text = _text(self._eval_one(args[0], sheet))
            return text.upper() if name == "UPPER" else text.lower()
        raise SheetError("syntax", f"function {name} is not supported")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if _is_number(value):
        number = float(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.10g}"
    return str(value)


def _matches_criteria(value: Any, criteria: Any) -> bool:
    if isinstance(criteria, str) and criteria[:2] in {">=", "<=", "<>", ">", "<", "="}:
        op = criteria[:2] if criteria[:2] in {">=", "<=", "<>"} else criteria[:1]
        operand_text = criteria[len(op) :].strip()
        try:
            operand: Any = float(operand_text)
        except ValueError:
            operand = operand_text
        try:
            return _compare(op, value, operand)
        except Exception:
            return False
    if isinstance(criteria, str) and isinstance(value, str):
        return value.casefold() == criteria.casefold()
    if _is_number(value) and _is_number(criteria):
        return float(value) == float(criteria)
    return str(value) == str(criteria)


def evaluate_model(sheets: dict[str, dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Evaluate every formula cell; return (sheet, ref, message) error tuples.

    Values for formula cells are memoized on the evaluator; use
    ``Evaluator(sheets).cell_value`` to read calculated values.
    """

    evaluator = Evaluator(sheets)
    issues: list[tuple[str, str, str]] = []
    for name, cells in evaluator.sheets.items():
        for ref, raw in cells.items():
            if isinstance(raw, str) and not isinstance(raw, Text) and raw.startswith("="):
                try:
                    evaluator.cell_value(name, *parse_cell_ref(ref))
                except SheetError as exc:
                    issues.append((name, ref, f"{exc.code}: {exc.message}"))
                except RecursionError:
                    issues.append((name, ref, "cycle: formula nesting too deep"))
            elif raw is None:
                continue
    return issues


# ── XLSX reading + workbook formula check ─────────────────────────────────


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        data = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ElementTree.fromstring(data)
    strings: list[str] = []
    for item in root:
        if _local(item.tag) != "si":
            continue
        text = "".join(node.text or "" for node in item.iter() if _local(node.tag) == "t")
        strings.append(text)
    return strings


def read_xlsx_cells(path: Any) -> dict[str, dict[str, Any]]:
    """Parse an .xlsx into {sheet_name: {cell_ref: value_or_'=formula'}}."""

    import posixpath

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        target_by_id: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            for rel in rels:
                if _local(rel.tag) != "Relationship":
                    continue
                target = rel.attrib.get("Target", "")
                rel_id = rel.attrib.get("Id", "")
                if not rel_id or not target:
                    continue
                if target.startswith("/"):
                    full = target.lstrip("/")
                else:
                    full = posixpath.normpath(posixpath.join("xl", target))
                target_by_id[rel_id] = full
        worksheet_parts = sorted(
            name
            for name in names
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        shared = _shared_strings(archive)
        sheets: dict[str, dict[str, Any]] = {}
        ordinal = 0
        for node in workbook.iter():
            if _local(node.tag) != "sheet":
                continue
            sheet_name = node.attrib.get("name", "Sheet")
            rel_id = ""
            for key, value in node.attrib.items():
                if _local(key) == "id":
                    rel_id = value
                    break
            part = target_by_id.get(rel_id, "")
            if (not part or part not in names) and ordinal < len(worksheet_parts):
                # Minimal workbooks without relationships: sheets in order.
                part = worksheet_parts[ordinal]
            ordinal += 1
            if not part or part not in names:
                continue
            root = ElementTree.fromstring(archive.read(part))
            cells: dict[str, Any] = {}
            for cell in root.iter():
                if _local(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "").upper()
                if not ref:
                    continue
                cell_type = cell.attrib.get("t", "")
                formula_node = None
                value_node = None
                inline_text: list[str] = []
                for child in cell:
                    tag = _local(child.tag)
                    if tag == "f":
                        formula_node = child
                    elif tag == "v":
                        value_node = child
                    elif tag == "is":
                        inline_text = [
                            node.text or "" for node in child.iter() if _local(node.tag) == "t"
                        ]
                if formula_node is not None and (formula_node.text or "").strip():
                    formula = (formula_node.text or "").strip()
                    if not formula.startswith("="):
                        formula = "=" + formula
                    cells[ref] = formula
                    continue
                raw_value = value_node.text if value_node is not None else None
                if cell_type == "s" and raw_value is not None:
                    try:
                        text_value = shared[int(raw_value)]
                    except (ValueError, IndexError):
                        text_value = ""
                    cells[ref] = Text(text_value) if text_value.startswith("=") else text_value
                elif cell_type == "inlineStr":
                    text_value = "".join(inline_text)
                    cells[ref] = Text(text_value) if text_value.startswith("=") else text_value
                elif cell_type == "str":
                    text_value = raw_value or ""
                    cells[ref] = Text(text_value) if text_value.startswith("=") else text_value
                elif cell_type == "b":
                    cells[ref] = raw_value == "1"
                elif raw_value is None:
                    continue
                else:
                    try:
                        number = float(raw_value)
                    except ValueError:
                        cells[ref] = raw_value
                    else:
                        cells[ref] = (
                            int(number) if number.is_integer() and "." not in raw_value else number
                        )
            sheets[sheet_name] = cells
        return sheets


def check_workbook_formulas(path: Any) -> list[str]:
    """Return human-readable formula issues for an .xlsx file ([] when clean)."""

    try:
        sheets = read_xlsx_cells(path)
    except Exception as exc:  # unreadable file is reported by caller too
        return [f"cannot read workbook cells: {type(exc).__name__}"]
    issues = evaluate_model(sheets)
    messages = [f"{sheet}!{ref}: {message}" for sheet, ref, message in issues]
    return messages[:MAX_ERRORS]


__all__ = [
    "ALLOWED_FUNCTIONS",
    "Evaluator",
    "SheetError",
    "Text",
    "check_workbook_formulas",
    "column_index",
    "column_letter",
    "evaluate_model",
    "parse_cell_ref",
    "parse_formula",
    "read_xlsx_cells",
]
