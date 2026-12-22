#!/usr/bin/env python3
"""Deterministic, sandboxed workbook generator for Sahayak tasks.

Builds an ``.xlsx`` workbook from a structured JSON specification with
openpyxl, inside the isolated worker container, without any LLM call. The
host runner ships this script to ``/opt/sahayak/sahayak_workbook.py`` on
every run and may invoke it after a worker session ended (or died on its
context window) when ``/workspace/state/workbook_spec.json`` exists — a
complete dataset is rendered deterministically instead of asking the model
to write spreadsheet code again.

Specification schema (``state/workbook_spec.json``)::

    {
      "title": "optional workbook title",
      "output": "report.xlsx",              # plain file name in the working dir
      "sheets": [
        {
          "name": "Inputs",
          "headers": ["Item", "Amount", "Note"],   # optional, row 1
          "rows": [["Rent", 1200, "monthly"]],
          "formulas": {"B8": "=SUM(B2:B7)"},       # cell -> Excel formula
          "inputs": ["B2:B7"],                     # editable-input styling
          "widths": [28, 14, 40],
          "number_formats": {"B2:B8": "#,##0.00"},
          "freeze": "A2",
          "validations": [
            {"range": "C2:C10", "values": ["Low", "Medium", "High"]}
          ]
        }
      ],
      "sources": [{"title": "Annual report", "url": "https://...", "note": "p. 12"}],
      "assumptions": ["All figures in USD", "Shipping estimated at 15%"]
    }

Safety rules (a violation exits with status 2 and writes nothing):

* ``output`` is a plain ``*.xlsx`` file name — no path separators, no ``..``.
* Text values are stored as explicit strings: a string starting with ``=``
  (or ``+``/``-``/``@``) can never become a live formula in the workbook.
* Formulas are limited to cell/range references, numbers, arithmetic and
  comparison operators, quoted text (bounded), and a whitelist of common
  spreadsheet functions; external references, newlines and over-long
  formulas are rejected; a formula may not reference its own cell.
* Unknown top-level or sheet keys, non-finite numbers and oversized inputs
  are rejected.

CLI::

    sahayak_workbook.py SPEC [--output PATH] [--if-missing] [--validate-only]

Prints one JSON line and exits 0 (ok / skipped / validated) or 2 (unsafe or
invalid specification) or 3 (write / reopen verification failure).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

# The calculation engine lives next to this script (shipped together into the
# Sandbox); make sure the sibling module is importable however this file runs.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from sahayak_sheetcalc import (  # noqa: E402
    Evaluator,
    SheetError,
    Text,
    check_workbook_formulas,
    column_index,
    column_letter,
    evaluate_model,
    parse_cell_ref,
)

EXIT_OK = 0
EXIT_INVALID_SPEC = 2
EXIT_WRITE_FAILED = 3

MAX_SHEETS = 12
MAX_ROWS_PER_SHEET = 5000
MAX_CELLS_PER_ROW = 60
MAX_TEXT_CHARS = 32000
MAX_FORMULA_CHARS = 500
MAX_SOURCES = 200
MAX_ASSUMPTIONS = 100
MAX_SHEET_NAME = 31

_ALLOWED_SPEC_KEYS = {"title", "output", "sheets", "sources", "assumptions", "meta", "verification"}
_ALLOWED_SHEET_KEYS = {
    "name",
    "headers",
    "rows",
    "formulas",
    "inputs",
    "widths",
    "number_formats",
    "numeric",
    "freeze",
    "validations",
}
_NUMERIC_KIND_FORMATS = {
    "currency": "$#,##0.00",
    "percent": "0.0%",
    "quantity": "#,##0",
    "number": "#,##0.00",
}
_ALLOWED_FUNCTIONS = frozenset(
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
_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.xlsx$")
_SHEET_NAME_FORBIDDEN = set("[]:*?/\\")
_CELL_RE = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})$")
_RANGE_RE = re.compile(r"^\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6}):\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})$")
_FORMAT_RE = re.compile(r"^[#0.,%\-+()$€£:\s]{1,30}$")
_SHEET_REF_RE = re.compile(
    r"(?:'([^']{1,31})'|([A-Za-z_][A-Za-z0-9_.]{0,30}))?!\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}"
)
_CELL_REF_RE = re.compile(r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})")
_FUNC_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(")
_QUOTED_RE = re.compile(r'"(?:[^"\\\n\r]{0,120})"')
_NUMBER_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*%?")


class SpecError(ValueError):
    """The workbook specification is invalid or unsafe."""


def _column_index(column: str) -> int:
    value = 0
    for char in column:
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value


def _check_cell_ref(ref: str, where: str) -> tuple[str, int]:
    match = _CELL_RE.match(ref.strip().upper())
    if match is None:
        raise SpecError(f"{where}: invalid cell reference {ref!r}")
    column, row = match.group(1), int(match.group(2))
    if column != match.group(1) or row < 1 or row > 1_048_576:
        raise SpecError(f"{where}: invalid cell reference {ref!r}")
    return column, row


def _split_range(value: str, where: str) -> tuple[str, int, str, int]:
    match = _RANGE_RE.match(value.strip().upper())
    if match is None:
        raise SpecError(f"{where}: invalid cell range {value!r}")
    start_col, start_row = match.group(1), int(match.group(2))
    end_col, end_row = match.group(3), int(match.group(4))
    if _column_index(start_col) > _column_index(end_col):
        raise SpecError(f"{where}: range columns are reversed {value!r}")
    if start_row > end_row:
        raise SpecError(f"{where}: range rows are reversed {value!r}")
    return start_col, start_row, end_col, end_row


def _validate_sheet_name(name: Any, where: str) -> str:
    if not isinstance(name, str):
        raise SpecError(f"{where}: sheet name must be a string")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_SHEET_NAME:
        raise SpecError(f"{where}: sheet name must be 1..{MAX_SHEET_NAME} characters")
    if any(char in _SHEET_NAME_FORBIDDEN for char in cleaned):
        raise SpecError(f"{where}: sheet name contains a forbidden character")
    if cleaned.startswith("'") or cleaned.endswith("'"):
        raise SpecError(f"{where}: sheet name must not start or end with an apostrophe")
    return cleaned


def _validate_text(value: str, where: str, limit: int = MAX_TEXT_CHARS) -> str:
    if "\x00" in value:
        raise SpecError(f"{where}: text contains a NUL character")
    if len(value) > limit:
        raise SpecError(f"{where}: text exceeds {limit} characters")
    return value


def _validate_value(value: Any, where: str) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SpecError(f"{where}: number is not finite")
        return value
    if isinstance(value, str):
        return _validate_text(value, where)
    raise SpecError(f"{where}: unsupported value type {type(value).__name__}")


def _formula_references_own_cell(
    formula: str, *, sheet: str, cell_ref: str, sheet_names: set[str]
) -> bool:
    own_column, own_row = _check_cell_ref(cell_ref, "formula")
    own_col_index = _column_index(own_column)
    own_sheet = sheet.casefold()
    body = formula[1:]  # strip leading '='
    # Replace each sheet-qualified token with a marker describing its sheet and
    # a placeholder so the bare-reference scan skips it.
    qualified: list[tuple[str, str, int]] = []
    for match in _SHEET_REF_RE.finditer(body):
        target = (match.group(1) or match.group(2) or "").strip()
        token = match.group(0)
        suffix = token.split("!", 1)[1]
        qualified.append((target.casefold(), suffix, match.start()))
    # Check qualified references against the own sheet.
    for target_sheet, suffix, _pos in qualified:
        ref_match = _CELL_REF_RE.fullmatch(suffix)
        if ref_match is None:
            continue
        if target_sheet != own_sheet:
            continue
        column, row = ref_match.group(1), int(ref_match.group(2))
        if _column_index(column) == own_col_index and row == own_row:
            return True
    # Strip quoted strings and sheet-qualified references before scanning bare refs.
    masked = _QUOTED_RE.sub(" ", body)
    masked = _SHEET_REF_RE.sub(" ", masked)
    for start_col, start_row, end_col, end_row in re.findall(
        r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6}):\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})", masked
    ):
        columns = sorted((_column_index(start_col), _column_index(end_col)))
        rows = sorted((int(start_row), int(end_row)))
        if columns[0] <= own_col_index <= columns[1] and rows[0] <= own_row <= rows[1]:
            return True
    masked = re.sub(r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}:\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}", " ", masked)
    for column, row in _CELL_REF_RE.findall(masked):
        if _column_index(column) == own_col_index and int(row) == own_row:
            return True
    # Sheet-qualified references must point at a known sheet.
    for target_sheet, _suffix, _pos in qualified:
        if target_sheet not in sheet_names:
            raise SpecError(f"formula references unknown sheet {target_sheet!r}")
    return False


def validate_formula(formula: Any, *, sheet: str, cell_ref: str, sheet_names: set[str]) -> str:
    """Validate one formula string; returns the normalized formula (with '=')."""

    if not isinstance(formula, str):
        raise SpecError(f"{sheet}!{cell_ref}: formula must be a string")
    text = formula.strip()
    if not text.startswith("="):
        raise SpecError(f"{sheet}!{cell_ref}: formula must start with '='")
    if len(text) > MAX_FORMULA_CHARS:
        raise SpecError(f"{sheet}!{cell_ref}: formula exceeds {MAX_FORMULA_CHARS} characters")
    if any(char in text for char in "\n\r\x00"):
        raise SpecError(f"{sheet}!{cell_ref}: formula contains a line break")
    if text.count("(") != text.count(")"):
        raise SpecError(f"{sheet}!{cell_ref}: unbalanced parentheses")
    if text.count('"') % 2 != 0:
        raise SpecError(f"{sheet}!{cell_ref}: unbalanced quotes")
    body = text[1:]
    # Disallow external workbook references and structured refs early.
    if "[" in body or "]" in body or "{" in body or "}" in body:
        raise SpecError(f"{sheet}!{cell_ref}: external or structured references are not allowed")
    # Token walk: reject any content that is not numeric, operator, quoted text,
    # allowed function call, or cell/range reference.
    cursor = 0
    masked_tokens: list[str] = []
    length = len(body)
    while cursor < length:
        char = body[cursor]
        if char.isspace():
            cursor += 1
            continue
        quoted = _QUOTED_RE.match(body, cursor)
        if quoted is not None:
            cursor = quoted.end()
            masked_tokens.append('""')
            continue
        sheet_ref = re.match(
            r"(?:'[^']{1,31}'|[A-Za-z_][A-Za-z0-9_.]{0,30})?!\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}",
            body[cursor:],
        )
        if sheet_ref is not None:
            cursor += sheet_ref.end()
            masked_tokens.append("REF")
            continue
        number = _NUMBER_RE.match(body, cursor)
        if number is not None:
            cursor = number.end()
            masked_tokens.append("1")
            continue
        ref_or_range = re.match(
            r"\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6}(?::\$?[A-Z]{1,3}\$?[1-9][0-9]{0,6})?",
            body[cursor:],
        )
        if ref_or_range is not None:
            cursor += ref_or_range.end()
            masked_tokens.append("REF")
            continue
        function = _FUNC_RE.match(body, cursor)
        if function is not None:
            name = function.group(1).upper()
            if name not in _ALLOWED_FUNCTIONS:
                raise SpecError(f"{sheet}!{cell_ref}: function {name} is not allowed")
            cursor = function.end() - 1  # leave '(' for the operator branch
            masked_tokens.append(name)
            continue
        if char in "+-*/^&=<>(),%":
            cursor += 1
            masked_tokens.append(char)
            continue
        boolean = re.match(r"(?i)(TRUE|FALSE)(?![A-Za-z0-9_])", body[cursor:])
        if boolean is not None:
            cursor += boolean.end()
            masked_tokens.append("TRUE")
            continue
        raise SpecError(
            f"{sheet}!{cell_ref}: unsupported token near {body[cursor : cursor + 12]!r}"
        )
    simplified = "".join(masked_tokens)
    if not simplified or simplified == "=":
        raise SpecError(f"{sheet}!{cell_ref}: formula has no expression")
    if _formula_references_own_cell(text, sheet=sheet, cell_ref=cell_ref, sheet_names=sheet_names):
        raise SpecError(f"{sheet}!{cell_ref}: formula references its own cell")
    return text


def _coerce_numeric(text: str, kind: str, where: str) -> float | int:
    """Coerce a textual amount ('$1,800', '6.7%', '1,200') into a real number.

    Monetary amounts, quantities and percentages must be stored as numeric
    values so formulas actually calculate; text numbers silently break SUM.
    """

    raw = text.strip()
    if not raw:
        raise SpecError(f"{where}: empty value in a numeric range")
    percent = raw.endswith("%")
    cleaned = (
        raw.replace("$", "").replace("£", "").replace("€", "").replace(",", "").replace(" ", "")
    )
    if percent:
        cleaned = cleaned[:-1]
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    try:
        number = float(cleaned)
    except ValueError as exc:
        raise SpecError(
            f"{where}: {text!r} is not a numeric value for kind {kind!r} "
            "(store amounts as numbers, not text)"
        ) from exc
    if not math.isfinite(number):
        raise SpecError(f"{where}: {text!r} is not a finite number")
    if negative:
        number = -number
    if percent:
        if kind != "percent":
            raise SpecError(f"{where}: percent value {text!r} is not allowed in a {kind} range")
        number = number / 100.0
    elif kind == "percent":
        if number > 1:
            raise SpecError(
                f"{where}: percent value {text!r} must be written like '15%' or as a fraction"
            )
        return number
    if kind == "quantity" and number != int(number):
        raise SpecError(f"{where}: quantity {text!r} must be a whole number")
    return int(number) if number == int(number) else number


def _spec_cells(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build the cell map (values + formulas) the evaluator verifies."""

    model: dict[str, dict[str, Any]] = {}
    for sheet in spec["sheets"]:
        cells: dict[str, Any] = {}
        row_offset = 1
        headers = sheet.get("headers")
        if headers:
            for index, value in enumerate(headers, 1):
                cells[f"{column_letter(index)}1"] = value
            row_offset = 2
        for row_index, row in enumerate(sheet["rows"]):
            for column, value in enumerate(row, 1):
                if value is None:
                    continue
                # A text value that starts with '=' is stored as literal text
                # in the workbook; keep it out of the formula evaluator.
                if isinstance(value, str) and value.startswith("="):
                    value = Text(value)
                cells[f"{column_letter(column)}{row_index + row_offset}"] = value
        cells.update(sheet["formulas"])
        model[sheet["name"]] = cells
    return model


def _values_match(actual: Any, expected: Any, tolerance: float) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if isinstance(expected, (int, float)):
        if not isinstance(actual, (int, float)) or isinstance(actual, bool):
            return False
        return abs(float(actual) - float(expected)) <= tolerance * max(1.0, abs(float(expected)))
    if isinstance(expected, str):
        return isinstance(actual, str) and actual.strip() == expected.strip()
    return actual is expected


def _verify_calculations(spec: dict[str, Any], cells: dict[str, dict[str, Any]]) -> int:
    """Evaluate every formula and check spec expectations; returns check count."""

    issues = evaluate_model(cells)
    if issues:
        detail = "; ".join(f"{sheet}!{ref}: {message}" for sheet, ref, message in issues[:5])
        raise SpecError(f"formula evaluation failed: {detail}")
    evaluator = Evaluator(cells)
    checks = spec.get("verification") or []
    for check in checks:
        try:
            actual = evaluator.cell_value(check["sheet"], *parse_cell_ref(check["cell"]))
        except SheetError as exc:
            raise SpecError(
                f"verification failed: {check['sheet']}!{check['cell']}: {exc.message}"
            ) from exc
        if not _values_match(actual, check["expected"], check["tolerance"]):
            raise SpecError(
                f"verification failed: {check['sheet']}!{check['cell']} "
                f"expected {check['expected']!r} got {actual!r}"
            )
    return len(checks)


def _validate_sheet(sheet: Any, index: int, sheet_names: set[str]) -> dict[str, Any]:
    where = f"sheets[{index}]"
    if not isinstance(sheet, dict):
        raise SpecError(f"{where}: sheet must be an object")
    unknown = set(sheet) - _ALLOWED_SHEET_KEYS
    if unknown:
        raise SpecError(f"{where}: unknown key(s): {', '.join(sorted(unknown))}")
    name = _validate_sheet_name(sheet.get("name"), where)
    cleaned: dict[str, Any] = {"name": name}
    headers = sheet.get("headers")
    if headers is not None:
        if not isinstance(headers, list) or len(headers) > MAX_CELLS_PER_ROW:
            raise SpecError(f"{where}.headers: must be a list of at most {MAX_CELLS_PER_ROW}")
        cleaned["headers"] = [
            _validate_text(str(cell), f"{where}.headers[{i}]") if cell is not None else ""
            for i, cell in enumerate(headers)
        ]
    rows = sheet.get("rows") or []
    if not isinstance(rows, list):
        raise SpecError(f"{where}.rows: must be a list")
    if len(rows) > MAX_ROWS_PER_SHEET:
        raise SpecError(f"{where}.rows: exceeds {MAX_ROWS_PER_SHEET} rows")
    cleaned_rows: list[list[Any]] = []
    for row_index, row in enumerate(rows):
        if not isinstance(row, list) or len(row) > MAX_CELLS_PER_ROW:
            raise SpecError(f"{where}.rows[{row_index}]: must be a list of at most 60 cells")
        cleaned_rows.append(
            [
                _validate_value(cell, f"{where}.rows[{row_index}][{cell_index}]")
                for cell_index, cell in enumerate(row)
            ]
        )
    cleaned["rows"] = cleaned_rows
    numeric = sheet.get("numeric") or {}
    if not isinstance(numeric, dict) or len(numeric) > 40:
        raise SpecError(f"{where}.numeric: must be an object of range/cell -> kind (max 40)")
    numeric_formats: dict[str, str] = {}
    row_offset = 2 if cleaned.get("headers") is not None else 1
    for target, kind in numeric.items():
        if not isinstance(kind, str) or kind.strip().lower() not in _NUMERIC_KIND_FORMATS:
            raise SpecError(
                f"{where}.numeric[{target}]: kind must be one of currency, percent, quantity, number"
            )
        kind_name = kind.strip().lower()
        target_text = str(target).strip().upper()
        if ":" in target_text:
            start_col, start_row, end_col, end_row = _split_range(target_text, f"{where}.numeric")
            cells: list[str] = [
                f"{column_letter(column)}{row}"
                for column in range(column_index(start_col), column_index(end_col) + 1)
                for row in range(start_row, end_row + 1)
            ]
        else:
            _check_cell_ref(target_text, f"{where}.numeric")
            cells = [target_text]
        if len(cells) > 2000:
            raise SpecError(f"{where}.numeric[{target}]: range too large")
        for ref in cells:
            numeric_formats[ref] = _NUMERIC_KIND_FORMATS[kind_name]
            _column, row = parse_cell_ref(ref)
            row_index = row - row_offset
            column_index_zero = column_index(ref.rstrip("0123456789")) - 1
            if not (0 <= row_index < len(cleaned_rows)):
                continue
            row_values = cleaned_rows[row_index]
            if not (0 <= column_index_zero < len(row_values)):
                continue
            value = row_values[column_index_zero]
            if value is None:
                continue
            if isinstance(value, bool):
                raise SpecError(f"{where}.numeric[{ref}]: boolean is not a numeric value")
            if isinstance(value, str):
                row_values[column_index_zero] = _coerce_numeric(
                    value, kind_name, f"{where}.numeric[{ref}]"
                )
    cleaned["numeric_formats"] = numeric_formats
    formulas = sheet.get("formulas") or {}
    if not isinstance(formulas, dict):
        raise SpecError(f"{where}.formulas: must be an object of cell -> formula")
    cleaned_formulas: dict[str, str] = {}
    for ref, formula in formulas.items():
        _check_cell_ref(str(ref), f"{where}.formulas")
        cleaned_formulas[str(ref).strip().upper()] = validate_formula(
            formula, sheet=name, cell_ref=str(ref), sheet_names=sheet_names
        )
    cleaned["formulas"] = cleaned_formulas
    inputs = sheet.get("inputs") or []
    if not isinstance(inputs, list) or len(inputs) > 50:
        raise SpecError(f"{where}.inputs: must be a list of at most 50 ranges")
    cleaned_inputs: list[str] = []
    for entry in inputs:
        if isinstance(entry, str):
            _split_range(entry, f"{where}.inputs")
            cleaned_inputs.append(entry.strip().upper())
        else:
            raise SpecError(f"{where}.inputs: entries must be range strings")
    cleaned["inputs"] = cleaned_inputs
    widths = sheet.get("widths") or []
    if not isinstance(widths, list) or len(widths) > 52:
        raise SpecError(f"{where}.widths: must be a list of column widths")
    cleaned_widths: list[float] = []
    for entry in widths:
        if isinstance(entry, bool) or not isinstance(entry, (int, float)):
            raise SpecError(f"{where}.widths: widths must be numbers")
        if not (4 <= float(entry) <= 80):
            raise SpecError(f"{where}.widths: width {entry} out of bounds (4..80)")
        cleaned_widths.append(float(entry))
    cleaned["widths"] = cleaned_widths
    formats = sheet.get("number_formats") or {}
    if not isinstance(formats, dict):
        raise SpecError(f"{where}.number_formats: must be an object of range -> format")
    cleaned_formats: dict[str, str] = {}
    for target, fmt in formats.items():
        target_text = str(target).strip().upper()
        if ":" in target_text:
            _split_range(target_text, f"{where}.number_formats")
        else:
            _check_cell_ref(target_text, f"{where}.number_formats")
        if not isinstance(fmt, str) or not _FORMAT_RE.match(fmt):
            raise SpecError(f"{where}.number_formats[{target}]: invalid number format")
        cleaned_formats[target_text] = fmt
    cleaned["number_formats"] = cleaned_formats
    freeze = sheet.get("freeze")
    if freeze is not None:
        if not isinstance(freeze, str):
            raise SpecError(f"{where}.freeze: must be a cell reference")
        _check_cell_ref(freeze, f"{where}.freeze")
        cleaned["freeze"] = freeze.strip().upper()
    validations = sheet.get("validations") or []
    if not isinstance(validations, list) or len(validations) > 20:
        raise SpecError(f"{where}.validations: must be a list of at most 20 entries")
    cleaned_validations: list[dict[str, Any]] = []
    for entry in validations:
        if not isinstance(entry, dict) or set(entry) - {"range", "values"}:
            raise SpecError(f"{where}.validations: entries need range and values only")
        _split_range(str(entry.get("range", "")), f"{where}.validations")
        values = entry.get("values")
        if not isinstance(values, list) or not 1 <= len(values) <= 50:
            raise SpecError(f"{where}.validations: values must be 1..50 entries")
        cleaned_values: list[str] = []
        for value in values:
            if not isinstance(value, str) or '"' in value or "," in value or len(value) > 60:
                raise SpecError(
                    f"{where}.validations: list values must be short strings without quotes/commas"
                )
            cleaned_values.append(value)
        cleaned_validations.append(
            {"range": str(entry["range"]).strip().upper(), "values": cleaned_values}
        )
    cleaned["validations"] = cleaned_validations
    return cleaned


def validate_spec(spec: Any) -> dict[str, Any]:
    """Validate and normalize a workbook specification; raises SpecError."""

    if not isinstance(spec, dict):
        raise SpecError("specification must be a JSON object")
    unknown = set(spec) - _ALLOWED_SPEC_KEYS
    if unknown:
        raise SpecError(f"unknown specification key(s): {', '.join(sorted(unknown))}")
    title = spec.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise SpecError("title must be a string of at most 200 characters")
    output = spec.get("output")
    if output is not None:
        if not isinstance(output, str) or not _OUTPUT_NAME_RE.match(output.strip()):
            raise SpecError("output must be a plain *.xlsx file name")
    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise SpecError(f"sheets must be a list of 1..{MAX_SHEETS} entries")
    names = [
        _validate_sheet_name(sheet.get("name") if isinstance(sheet, dict) else None, f"sheets[{i}]")
        for i, sheet in enumerate(sheets)
    ]
    folded = [name.casefold() for name in names]
    if len(set(folded)) != len(folded):
        raise SpecError("sheet names must be unique")
    name_set = set(folded)
    cleaned_sheets = [_validate_sheet(sheet, index, name_set) for index, sheet in enumerate(sheets)]
    sources = spec.get("sources") or []
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES:
        raise SpecError(f"sources must be a list of at most {MAX_SOURCES} entries")
    cleaned_sources: list[dict[str, str]] = []
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or set(source) - {"title", "url", "note"}:
            raise SpecError(f"sources[{index}]: entries allow title, url and note only")
        entry = {
            key: _validate_text(str(source.get(key) or ""), f"sources[{index}].{key}", 500)
            for key in ("title", "url", "note")
        }
        url = entry["url"].strip()
        if url and not re.match(r"^https?://[^\s]{1,480}$", url):
            raise SpecError(f"sources[{index}].url: only http(s) URLs are allowed")
        cleaned_sources.append(entry)
    assumptions = spec.get("assumptions") or []
    if not isinstance(assumptions, list) or len(assumptions) > MAX_ASSUMPTIONS:
        raise SpecError(f"assumptions must be a list of at most {MAX_ASSUMPTIONS} entries")
    cleaned_assumptions = [
        _validate_text(str(item), f"assumptions[{index}]", 800)
        for index, item in enumerate(assumptions)
    ]
    meta = spec.get("meta")
    if meta is not None and (not isinstance(meta, dict) or len(json.dumps(meta)) > 4000):
        raise SpecError("meta must be a small JSON object")
    canonical_sheets = {name.casefold(): name for name in names}
    verification = spec.get("verification") or []
    if not isinstance(verification, list) or len(verification) > 200:
        raise SpecError("verification must be a list of at most 200 expected-value checks")
    cleaned_verification: list[dict[str, Any]] = []
    for index, check in enumerate(verification):
        if not isinstance(check, dict) or set(check) - {"sheet", "cell", "expected", "tolerance"}:
            raise SpecError(
                f"verification[{index}]: allow sheet, cell, expected and tolerance only"
            )
        sheet_key = str(check.get("sheet") or "").strip()
        sheet_name = canonical_sheets.get(sheet_key.casefold())
        if sheet_name is None:
            raise SpecError(f"verification[{index}]: unknown sheet {sheet_key!r}")
        cell_ref = str(check.get("cell") or "").strip().upper()
        _check_cell_ref(cell_ref, f"verification[{index}]")
        if "expected" not in check:
            raise SpecError(f"verification[{index}]: expected is required")
        expected = check["expected"]
        if not isinstance(expected, (int, float, str, bool)) or (
            isinstance(expected, float) and not math.isfinite(expected)
        ):
            raise SpecError(
                f"verification[{index}]: expected must be a finite number, string or bool"
            )
        tolerance = check.get("tolerance", 1e-6)
        if (
            isinstance(tolerance, bool)
            or not isinstance(tolerance, (int, float))
            or not (0 <= float(tolerance) <= 1)
        ):
            raise SpecError(f"verification[{index}]: tolerance must be between 0 and 1")
        cleaned_verification.append(
            {
                "sheet": sheet_name,
                "cell": cell_ref,
                "expected": expected,
                "tolerance": float(tolerance),
            }
        )
    return {
        "title": title.strip() if isinstance(title, str) else "",
        "output": output.strip() if isinstance(output, str) else "",
        "sheets": cleaned_sheets,
        "sources": cleaned_sources,
        "assumptions": cleaned_assumptions,
        "verification": cleaned_verification,
    }


def _write_text_cell(cell: Any, text: str) -> None:
    """Write a string so it can never become a live formula (no injection)."""

    cell.value = text
    if cell.data_type != "s":
        cell.data_type = "s"


def _style_header(cell: Any, fill: Any, font: Any) -> None:
    _write_text_cell(cell, str(cell.value or ""))
    cell.font = font
    cell.fill = fill


def _iter_target_cells(ws: Any, target: str) -> list[Any]:
    from openpyxl.utils.cell import range_boundaries

    if ":" in target:
        min_col, min_row, max_col, max_row = range_boundaries(target)
        return [
            ws.cell(row=row, column=column)
            for row in range(min_row, max_row + 1)
            for column in range(min_col, max_col + 1)
        ]
    return [ws[target]]


def _apply_sheet(workbook: Any, sheet: dict[str, Any], styles: dict[str, Any]) -> None:
    ws = workbook.create_sheet(title=sheet["name"])
    header_fill, input_fill, header_font, border = (
        styles["header_fill"],
        styles["input_fill"],
        styles["header_font"],
        styles["border"],
    )
    row_offset = 1
    headers = sheet.get("headers")
    if headers:
        for column, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=column)
            _style_header(cell, header_fill, header_font)
            cell.border = border
            cell.value = header
            cell.data_type = "s"
        row_offset = 2
    for row_index, row in enumerate(sheet["rows"]):
        for column, value in enumerate(row, 1):
            cell = ws.cell(row=row_index + row_offset, column=column)
            if isinstance(value, str):
                _write_text_cell(cell, value)
            else:
                cell.value = value
            cell.border = border
            numeric_format = sheet.get("numeric_formats", {}).get(cell.coordinate)
            if numeric_format:
                cell.number_format = numeric_format
    for ref, formula in sheet["formulas"].items():
        ws[ref] = formula
        ws[ref].border = border
        numeric_format = sheet.get("numeric_formats", {}).get(ref)
        if numeric_format:
            ws[ref].number_format = numeric_format
    for range_text in sheet["inputs"]:
        for row in ws[range_text]:
            for cell in row:
                cell.fill = input_fill
    for index, width in enumerate(sheet["widths"], 1):
        ws.column_dimensions[ws.cell(row=1, column=index).column_letter].width = width
    for target, fmt in sheet["number_formats"].items():
        for cell in _iter_target_cells(ws, target):
            cell.number_format = fmt
    if sheet.get("freeze"):
        ws.freeze_panes = sheet["freeze"]
    for validation in sheet["validations"]:
        from openpyxl.worksheet.datavalidation import DataValidation

        rule = DataValidation(
            type="list",
            formula1='"' + ",".join(validation["values"]) + '"',
            allow_blank=True,
        )
        ws.add_data_validation(rule)
        rule.add(validation["range"])


def _apply_reference_sheets(workbook: Any, spec: dict[str, Any], styles: dict[str, Any]) -> None:
    existing = {ws.title.casefold() for ws in workbook.worksheets}
    header_fill = styles["header_fill"]
    header_font = styles["header_font"]
    if spec["sources"] and "sources" not in existing:
        ws = workbook.create_sheet(title="Sources")
        for column, header in enumerate(("#", "Title", "URL", "Note"), 1):
            cell = ws.cell(row=1, column=column)
            _style_header(cell, header_fill, header_font)
            _write_text_cell(cell, header)
        for index, source in enumerate(spec["sources"], 1):
            ws.cell(row=index + 1, column=1).value = index
            _write_text_cell(ws.cell(row=index + 1, column=2), source["title"])
            _write_text_cell(ws.cell(row=index + 1, column=3), source["url"])
            _write_text_cell(ws.cell(row=index + 1, column=4), source["note"])
        for letter, width in (("A", 6), ("B", 44), ("C", 52), ("D", 60)):
            ws.column_dimensions[letter].width = width
        ws.freeze_panes = "A2"
    if spec["assumptions"] and "assumptions" not in existing:
        ws = workbook.create_sheet(title="Assumptions")
        cell = ws.cell(row=1, column=1)
        _style_header(cell, header_fill, header_font)
        _write_text_cell(cell, "Assumptions")
        for index, item in enumerate(spec["assumptions"], 2):
            _write_text_cell(ws.cell(row=index, column=1), item)
        ws.column_dimensions["A"].width = 90
        ws.freeze_panes = "A2"


def _verify_workbook(path: Path, spec: dict[str, Any]) -> dict[str, Any]:
    from openpyxl import load_workbook

    workbook = load_workbook(path, data_only=False)
    try:
        titles = [ws.title for ws in workbook.worksheets]
        expected = [sheet["name"] for sheet in spec["sheets"]]
        for name in expected:
            if name not in titles:
                raise ValueError(f"reopened workbook is missing sheet {name!r}")
        formula_count = 0
        for sheet in spec["sheets"]:
            ws = workbook[sheet["name"]]
            for ref, formula in sheet["formulas"].items():
                value = ws[ref].value
                if not isinstance(value, str) or value.strip() != formula:
                    raise ValueError(f"{sheet['name']}!{ref} formula did not round-trip")
                formula_count += 1
            headers = sheet.get("headers")
            if headers:
                for column, header in enumerate(headers, 1):
                    if str(ws.cell(row=1, column=column).value or "") != header:
                        raise ValueError(f"{sheet['name']} header {column} did not round-trip")
        return {"sheets": titles, "formulas": formula_count}
    finally:
        workbook.close()


def _existing_workbook_valid(path: Path, spec: dict[str, Any]) -> bool:
    """True when an existing workbook is safe to keep under --if-missing.

    Keeps a worker's valid (possibly advanced) workbook untouched, but
    regenerates when the file is corrupt, misses a required sheet, has no
    formulas although the spec defines them, or contains an invalid formula
    (unbalanced parentheses or a self-referencing cell — the 22 Dec failure).
    """

    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        from openpyxl import load_workbook
        from openpyxl.utils.cell import get_column_letter

        workbook = load_workbook(path, data_only=False)
        try:
            titles = {ws.title for ws in workbook.worksheets}
            if not all(sheet["name"] in titles for sheet in spec["sheets"]):
                return False
            spec_has_formulas = any(sheet["formulas"] for sheet in spec["sheets"])
            formula_count = 0
            for ws in workbook.worksheets:
                for row in ws.iter_rows():
                    for cell in row:
                        value = cell.value
                        if not (isinstance(value, str) and value.startswith("=")):
                            continue
                        formula_count += 1
                        if value.count("(") != value.count(")"):
                            return False
                        if value.count('"') % 2 != 0:
                            return False
                        if _formula_references_own_cell(
                            value,
                            sheet=ws.title,
                            cell_ref=f"{get_column_letter(cell.column)}{cell.row}",
                            sheet_names={name.casefold() for name in titles},
                        ):
                            return False
            if spec_has_formulas and formula_count == 0:
                return False
            # Structural checks are not enough: a workbook with invalid,
            # circular or text-operand formulas must be regenerated from the
            # spec (the audited 22 Dec workbook passed structure but failed here).
            if check_workbook_formulas(path):
                return False
            return True
        finally:
            workbook.close()
    except Exception:  # any load problem means: not valid -> regenerate
        return False


def generate(spec: dict[str, Any], output: Path) -> dict[str, Any]:
    from openpyxl import Workbook
    from openpyxl.styles import Border, Font, PatternFill, Side

    # Independent calculation first: every formula must parse/evaluate cleanly
    # and every expected value in the spec must match before anything is written.
    cells_model = _spec_cells(spec)
    verified_checks = _verify_calculations(spec, cells_model)

    workbook = Workbook()
    workbook.remove(workbook.active)
    thin = Side(style="thin", color="BFBFBF")
    styles = {
        "header_fill": PatternFill("solid", fgColor="1F3864"),
        "input_fill": PatternFill("solid", fgColor="FFF2CC"),
        "header_font": Font(bold=True, color="FFFFFFFF"),
        "border": Border(left=thin, right=thin, top=thin, bottom=thin),
    }
    for sheet in spec["sheets"]:
        _apply_sheet(workbook, sheet, styles)
    _apply_reference_sheets(workbook, spec, styles)
    if spec["title"]:
        workbook.properties.title = spec["title"]
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output.with_name(f".{output.name}.tmp")
    workbook.save(tmp_path)
    os.replace(tmp_path, output)
    summary = _verify_workbook(output, spec)
    written_issues = check_workbook_formulas(output)
    if written_issues:
        raise SpecError(
            "written workbook failed formula verification: " + "; ".join(written_issues[:5])
        )
    summary["evaluated_formulas"] = sum(
        1
        for cells in cells_model.values()
        for value in cells.values()
        if isinstance(value, str) and value.startswith("=")
    )
    summary["verified_checks"] = verified_checks
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sahayak deterministic workbook generator")
    parser.add_argument("spec", help="path to workbook_spec.json")
    parser.add_argument("--output", default="", help="output .xlsx path (overrides spec.output)")
    parser.add_argument(
        "--if-missing",
        action="store_true",
        help="keep an existing valid workbook; generate only when missing or invalid",
    )
    parser.add_argument(
        "--validate-only", action="store_true", help="validate the spec without writing files"
    )
    args = parser.parse_args(argv)
    try:
        try:
            raw = json.loads(Path(args.spec).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SpecError(f"cannot read specification: {type(exc).__name__}") from exc
        spec = validate_spec(raw)
        cells_model = _spec_cells(spec)
        verified_checks = _verify_calculations(spec, cells_model)
        if args.validate_only:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "validated",
                        "sheets": [s["name"] for s in spec["sheets"]],
                        "verified_checks": verified_checks,
                    }
                )
            )
            return EXIT_OK
        if args.output:
            output = Path(args.output)
            if output.suffix.lower() != ".xlsx":
                raise SpecError("output path must end with .xlsx")
        else:
            output = Path(spec["output"] or "workbook.xlsx")
            if not _OUTPUT_NAME_RE.match(output.name) or str(output) != output.name:
                raise SpecError("output must be a plain *.xlsx file name")
        if args.if_missing and _existing_workbook_valid(output, spec):
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "skipped",
                        "output": str(output),
                        "reason": "existing_valid_workbook",
                    }
                )
            )
            return EXIT_OK
        summary = generate(spec, output)
        print(
            json.dumps(
                {
                    "ok": True,
                    "status": "generated",
                    "output": str(output),
                    "sheets": summary["sheets"],
                    "formulas": summary["formulas"],
                    "evaluated_formulas": summary.get("evaluated_formulas", 0),
                    "verified_checks": summary.get("verified_checks", 0),
                }
            )
        )
        return EXIT_OK
    except SpecError as exc:
        print(json.dumps({"ok": False, "status": "invalid_spec", "error": str(exc)[:400]}))
        return EXIT_INVALID_SPEC
    except Exception as exc:  # report a bounded, secret-free failure
        print(json.dumps({"ok": False, "status": "failed", "error": type(exc).__name__}))
        return EXIT_WRITE_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
