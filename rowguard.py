#!/usr/bin/env python3
"""Validate CSV files against small, explicit JSON contracts."""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_SCHEMA_BYTES = 1024 * 1024
MAX_ROWS = 100_000
MAX_COLUMNS = 256
MAX_FIELD_CHARS = 1_000_000
MAX_ERRORS = 1_000
_TYPES = {"string", "integer", "decimal", "boolean", "date"}
_INT = re.compile(r"^[+-]?[0-9]+$")
_DECIMAL = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
# Cells may carry tab/LF/CR (quoted multiline fields); every other C0/C1 control is hostile.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ANY_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ContractError(ValueError):
    """The contract is malformed or asks for unsupported validation."""


class InputError(ValueError):
    """The input cannot safely be read or parsed as CSV."""


@dataclass(frozen=True)
class Column:
    name: str
    kind: str
    required: bool
    nullable: bool
    unique: bool
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    min_length: int | None = None
    max_length: int | None = None
    choices: tuple[str, ...] | None = None


@dataclass
class Finding:
    code: str
    message: str
    row: int | None = None
    line: int | None = None
    column: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {key: value for key, value in {
            "code": self.code, "message": self.message, "row": self.row,
            "line": self.line, "column": self.column,
        }.items() if value is not None}


class Findings(list[Finding]):
    """Bounded diagnostics that remember whether another finding was omitted."""

    truncated = False


@dataclass
class Report:
    rows: int
    errors: list[Finding]
    truncated: bool = False

    @property
    def valid(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "rows_checked": self.rows,
                "error_count": len(self.errors), "truncated": self.truncated,
                "errors": [item.as_dict() for item in self.errors]}


def _object(value: Any, where: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError(f"{where} must be a JSON object")
    unknown = set(value) - allowed
    if unknown:
        raise ContractError(f"{where} has unknown key(s): {', '.join(repr(key) for key in sorted(unknown))}")
    return value


def _bound(value: Any, where: str, kind: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ContractError(f"{where} must be a number")
    text = str(value)
    if not _DECIMAL.fullmatch(text):
        raise ContractError(f"{where} must be a finite decimal number")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ContractError(f"{where} must be a finite number") from exc
    if not result.is_finite():
        raise ContractError(f"{where} must be a finite number")
    if kind == "integer" and result != result.to_integral_value():
        raise ContractError(f"{where} must be a whole number for integer columns")
    return result


def _unique_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def load_contract(text: str) -> tuple[list[Column], bool]:
    """Parse and validate a contract before reading any CSV data."""
    if len(text) > MAX_SCHEMA_BYTES:
        raise ContractError(f"contract exceeds the {MAX_SCHEMA_BYTES}-character limit")
    try:
        raw = json.loads(text, object_pairs_hook=_unique_json_keys,
                         parse_constant=lambda value: (_ for _ in ()).throw(
                             ContractError(f"non-standard JSON number {value} is not allowed")))
    except json.JSONDecodeError as exc:
        raise ContractError(f"invalid JSON at line {exc.lineno}, column {exc.colno}") from exc
    except ContractError:
        raise
    except RecursionError as exc:
        raise ContractError("contract nesting is too deep") from exc
    except ValueError as exc:
        raise ContractError("invalid JSON value") from exc
    root = _object(raw, "contract", {"columns", "allow_extra_columns"})
    specs = root.get("columns")
    if not isinstance(specs, list) or not specs:
        raise ContractError("columns must be a non-empty array")
    if len(specs) > MAX_COLUMNS:
        raise ContractError(f"columns cannot exceed the {MAX_COLUMNS}-column limit")
    allow_extra = root.get("allow_extra_columns", False)
    if not isinstance(allow_extra, bool):
        raise ContractError("allow_extra_columns must be true or false")

    columns: list[Column] = []
    names: set[str] = set()
    keys = {"name", "type", "required", "nullable", "unique", "min", "max",
            "min_length", "max_length", "choices"}
    for index, item in enumerate(specs):
        where = f"columns[{index}]"
        spec = _object(item, where, keys)
        name, kind = spec.get("name"), spec.get("type")
        if (not isinstance(name, str) or not name or name.strip() != name
                or len(name) > 128 or any(ord(char) < 32 or 127 <= ord(char) <= 159
                or 0xD800 <= ord(char) <= 0xDFFF for char in name)):
            raise ContractError(f"{where}.name must be a trimmed, printable string of at most 128 characters")
        if name in names:
            raise ContractError(f"duplicate contract column name: {name!r}")
        names.add(name)
        if not isinstance(kind, str) or kind not in _TYPES:
            raise ContractError(f"{where}.type must be one of: {', '.join(sorted(_TYPES))}")
        flags = {}
        for flag, default in (("required", True), ("nullable", False), ("unique", False)):
            value = spec.get(flag, default)
            if not isinstance(value, bool):
                raise ContractError(f"{where}.{flag} must be true or false")
            flags[flag] = value

        numeric = kind in {"integer", "decimal"}
        if not numeric and ({"min", "max"} & spec.keys()):
            raise ContractError(f"{where}.min/max only apply to numeric columns")
        minimum = _bound(spec["min"], f"{where}.min", kind) if "min" in spec else None
        maximum = _bound(spec["max"], f"{where}.max", kind) if "max" in spec else None
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ContractError(f"{where}.min cannot exceed max")

        lengths = {}
        for key in ("min_length", "max_length"):
            value = spec.get(key)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ContractError(f"{where}.{key} must be a non-negative integer")
            lengths[key] = value
        if kind != "string" and any(v is not None for v in lengths.values()):
            raise ContractError(f"{where}.min_length/max_length only apply to string columns")
        if (lengths["min_length"] is not None and lengths["max_length"] is not None
                and lengths["min_length"] > lengths["max_length"]):
            raise ContractError(f"{where}.min_length cannot exceed max_length")

        choices = spec.get("choices")
        if choices is not None:
            if kind != "string" or not isinstance(choices, list) or not choices:
                raise ContractError(f"{where}.choices requires a non-empty array on a string column")
            if any(not isinstance(value, str) for value in choices) or len(set(choices)) != len(choices):
                raise ContractError(f"{where}.choices must contain distinct strings")
            choices = tuple(choices)
        columns.append(Column(name, kind, flags["required"], flags["nullable"],
                              flags["unique"], minimum, maximum,
                              lengths["min_length"], lengths["max_length"], choices))
    return columns, allow_extra


def _parse_value(raw: str, column: Column) -> Decimal | date | bool | str:
    if column.kind == "string":
        return raw
    if column.kind == "integer":
        if not _INT.fullmatch(raw):
            raise ValueError
        return Decimal(raw)
    if column.kind == "decimal":
        # Accept plain decimal notation (optionally scientific), never separators or spaces.
        if not _DECIMAL.fullmatch(raw):
            raise ValueError
        value = Decimal(raw)
        if not value.is_finite():
            raise ValueError
        return value
    if column.kind == "boolean":
        if raw not in {"true", "false"}:
            raise ValueError
        return raw == "true"
    if column.kind == "date":
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            raise ValueError
        return date.fromisoformat(raw)
    raise ValueError


def _add(errors: Findings, finding: Finding) -> bool:
    """Append unless the report limit is reached; return whether scanning may continue."""
    if len(errors) == MAX_ERRORS:
        errors.truncated = True
        return False
    errors.append(finding)
    return True


def validate_text(csv_text: str, columns: list[Column], allow_extra: bool = False,
                  *, max_rows: int = MAX_ROWS, max_columns: int = MAX_COLUMNS,
                  max_field_chars: int = MAX_FIELD_CHARS) -> Report:
    """Validate decoded CSV text; never include cell contents in diagnostics."""
    errors = Findings()
    rows = 0
    csv_text = csv_text.removeprefix("\ufeff")
    try:
        old_limit = csv.field_size_limit()
        csv.field_size_limit(max_field_chars)
        try:
            reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
            try:
                header = next(reader)
            except StopIteration:
                return Report(0, [Finding("empty_file", "CSV has no header row")])

            if len(header) > max_columns:
                return Report(0, [Finding("too_many_columns", f"header exceeds the {max_columns}-column limit")])
            if not header:
                return Report(0, [Finding("empty_header", "header row is empty")])
            seen: set[str] = set()
            duplicate = False
            for name in header:
                if not name:
                    _add(errors, Finding("empty_header_name", "header names cannot be empty", line=1))
                elif _ANY_CONTROL.search(name):
                    # Reject before echoing the name anywhere; repr() would escape it anyway.
                    _add(errors, Finding("invalid_header_name", "header names cannot contain control characters", line=1, column=name))
                elif name in seen:
                    _add(errors, Finding("duplicate_header", "header names must be unique", line=1, column=name))
                    duplicate = True
                seen.add(name)
            if duplicate or errors:
                return Report(0, errors)

            expected = {column.name for column in columns}
            actual = set(header)
            for column in columns:
                if column.required and column.name not in actual:
                    _add(errors, Finding("missing_column", "required column is missing", line=1, column=column.name))
            if not allow_extra:
                for name in header:
                    if name not in expected:
                        _add(errors, Finding("unexpected_column", "column is not declared in the contract", line=1, column=name))
            if errors:
                return Report(0, errors)

            index_by_name = {name: index for index, name in enumerate(header)}
            unique_values: dict[str, set[Any]] = {c.name: set() for c in columns if c.unique and c.name in actual}
            for record, row in enumerate(reader, start=2):
                rows += 1
                line = reader.line_num
                if rows > max_rows:
                    _add(errors, Finding("too_many_rows", f"CSV exceeds the {max_rows}-row limit", row=record, line=line))
                    break
                if len(row) != len(header):
                    _add(errors, Finding("row_width", "row has a different number of fields than the header", row=record, line=line))
                    if errors.truncated:
                        break
                    continue
                for column in columns:
                    if column.name not in index_by_name:
                        continue
                    raw = row[index_by_name[column.name]]
                    if raw == "":
                        if not column.nullable:
                            _add(errors, Finding("required_value", "value cannot be empty", record, line, column.name))
                        continue
                    if column.kind == "string" and _CONTROL.search(raw):
                        # Terminal escapes and NULs must never reach logs; skip further checks on this cell.
                        _add(errors, Finding("control_char", "value contains control characters", record, line, column.name))
                        if errors.truncated:
                            break
                        continue
                    try:
                        value = _parse_value(raw, column)
                    except (ValueError, InvalidOperation, OverflowError):
                        _add(errors, Finding("invalid_type", f"value is not a valid {column.kind}", record, line, column.name))
                        if errors.truncated:
                            break
                        continue
                    if column.kind == "string":
                        if column.min_length is not None and len(raw) < column.min_length:
                            _add(errors, Finding("too_short", f"string is shorter than {column.min_length} characters", record, line, column.name))
                        if column.max_length is not None and len(raw) > column.max_length:
                            _add(errors, Finding("too_long", f"string exceeds {column.max_length} characters", record, line, column.name))
                        if column.choices is not None and raw not in column.choices:
                            _add(errors, Finding("not_allowed", "value is not one of the declared choices", record, line, column.name))
                    if isinstance(value, Decimal):
                        if column.minimum is not None and value < column.minimum:
                            _add(errors, Finding("below_minimum", "number is below the declared minimum", record, line, column.name))
                        if column.maximum is not None and value > column.maximum:
                            _add(errors, Finding("above_maximum", "number exceeds the declared maximum", record, line, column.name))
                    if column.unique:
                        observed = unique_values[column.name]
                        if value in observed:
                            _add(errors, Finding("not_unique", "value must be unique", record, line, column.name))
                        else:
                            observed.add(value)
                    if errors.truncated:
                        break
                if errors.truncated:
                    break
            return Report(rows, errors, truncated=errors.truncated)
        finally:
            csv.field_size_limit(old_limit)
    except csv.Error as exc:
        _add(errors, Finding("malformed_csv", f"CSV parsing failed: {exc}"))
        return Report(rows, errors, truncated=errors.truncated)


def validate_file(csv_path: str | Path, contract_path: str | Path) -> Report:
    """Read bounded UTF-8 input and validate it; raise InputError on setup failures."""
    try:
        with Path(contract_path).open("rb") as handle:
            schema_bytes = handle.read(MAX_SCHEMA_BYTES + 1)
    except OSError as exc:
        raise InputError(f"cannot read contract: {exc}") from exc
    if len(schema_bytes) > MAX_SCHEMA_BYTES:
        raise InputError(f"contract exceeds the {MAX_SCHEMA_BYTES}-byte limit")
    try:
        schema_text = schema_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise InputError("contract is not valid UTF-8") from exc
    columns, allow_extra = load_contract(schema_text)
    try:
        with Path(csv_path).open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise InputError(f"cannot read CSV: {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise InputError(f"CSV exceeds the {MAX_FILE_BYTES}-byte limit")
    try:
        text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise InputError(f"CSV is not valid UTF-8 (byte {exc.start})") from exc
    return validate_text(text, columns, allow_extra)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a CSV file against a JSON data contract.")
    parser.add_argument("csv_file", help="CSV file to check")
    parser.add_argument("--schema", required=True, help="JSON contract file")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    args = parser.parse_args(argv)
    try:
        report = validate_file(args.csv_file, args.schema)
    except (InputError, ContractError) as exc:
        if args.json:
            print(json.dumps({"valid": False, "fatal": str(exc)}, ensure_ascii=False))
        else:
            print(f"rowguard: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False))
    elif report.valid:
        print(f"OK: {report.rows} data row(s) checked; no issues found.")
    else:
        for error in report.errors:
            location = []
            if error.row is not None:
                location.append(f"record {error.row}")
            if error.line is not None:
                location.append(f"line {error.line}")
            if error.column is not None:
                location.append(f"column {error.column!r}")
            where = f" ({', '.join(location)})" if location else ""
            print(f"{error.code}{where}: {error.message}")
        suffix = " (more issues omitted)" if report.truncated else ""
        print(f"FAILED: {len(report.errors)} issue(s); {report.rows} data row(s) checked{suffix}.")
    return 0 if report.valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
