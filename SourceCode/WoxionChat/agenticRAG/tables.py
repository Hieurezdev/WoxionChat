"""Exact calculations on uploaded spreadsheets: the LLM picks the query, this code computes it."""

import csv
import math
import operator
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Literal

import openpyxl
from pydantic import BaseModel, Field

from OCRfeature.extractors import cell_text, fill_merged_cells, header_position, open_office_file, read_csv_rows

TABLE_EXTENSIONS = (".xlsx", ".xlsm", ".csv", ".tsv")
MAX_GROUPS = 50
MAX_ROWS_SHOWN = 5
# Columns with few different values are listed whole, so that the LLM filters on a value that exists.
MAX_LISTED_VALUES = 15

_CURRENCY = re.compile(r"\s|vnđ|vnd|đồng|₫|đ$|usd|\$|€", re.IGNORECASE)
_NUMBER = re.compile(r"[-+]?\d[\d.,]*%?")
# Rows that already hold a total would be counted twice.
_TOTAL_LABEL = re.compile(r"(?:tổng cộng|tổng số|(?:sub|grand )?total)\b.*|(?:tổng|cộng)\s*:?", re.IGNORECASE)
_ISO_DATE = re.compile(r"\d{4}-\d{2}")


class TableQueryError(ValueError):
    """The query does not fit the table. The message is shown to the user."""


class TableFilter(BaseModel):
    column: str
    operator: Literal["=", "!=", ">", ">=", "<", "<=", "contains"]
    value: str = Field(description="Số viết dạng 1250.5, ngày viết dạng 2026-09-30")


class TableQuery(BaseModel):
    table: str = Field(description="Mã bảng, ví dụ T1")
    operation: Literal["sum", "avg", "count", "count_distinct", "max", "min"] = Field(
        description="count: đếm dòng; count_distinct: đếm số giá trị khác nhau của cột"
    )
    column: str = Field(description="Cột cần tính, đúng như tên đã liệt kê")
    group_by: str | None = Field(None, description="Cột để nhóm. Dùng khi hỏi theo từng nhóm, hoặc nhóm nào cao/thấp nhất")
    filters: list[TableFilter] = Field(default_factory=list, description="Các điều kiện, phải thỏa tất cả")


@dataclass(frozen=True)
class Column:
    name: str
    texts: list[str]
    numbers: list[float | None]
    is_percent: bool


@dataclass(frozen=True)
class Table:
    sheet: str
    columns: list[Column]
    row_count: int
    total_rows_skipped: int

    def column(self, name: str) -> Column:
        for column in self.columns:
            if _normalize(column.name) == _normalize(name):
                return column
        raise TableQueryError(f"Bảng không có cột '{name}'. Các cột: {', '.join(c.name for c in self.columns)}.")


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _parse_numbers(texts: list[str]) -> list[float | None]:
    """Read numbers written as text. "1.250" is 1250 or 1.25: the whole column decides."""
    cleaned = [_CURRENCY.sub("", text) for text in texts]
    written = [text.rstrip("%") for text in cleaned if _NUMBER.fullmatch(text)]
    decimal = ""
    for mark, other in ((",", "."), (".", ",")):
        having = [text for text in written if mark in text]
        if any(other in text and text.rfind(mark) > text.rfind(other) for text in having):
            decimal = mark
            break
        # Groups of exactly three digits are thousands, as Vietnamese files write them.
        if having and not any(other in text for text in having) and not all(
            re.fullmatch(rf"[-+]?[1-9]\d{{0,2}}(?:{re.escape(mark)}\d{{3}})+", text) for text in having
        ):
            decimal = mark
            break

    thousands = "".join({".", ","} - {decimal})
    fraction = rf"(?:{re.escape(decimal)}\d+)?" if decimal else ""
    # Anything else made of digits and dots is a date or a code.
    valid = re.compile(rf"[-+]?(?:\d+|\d{{1,3}}(?:[{thousands}]\d{{3}})+){fraction}")
    numbers: list[float | None] = []
    for text in cleaned:
        digits = text.rstrip("%")
        if not valid.fullmatch(digits):
            numbers.append(None)
            continue
        for mark in thousands:
            digits = digits.replace(mark, "")
        numbers.append(float(digits.replace(",", ".")) / (100 if text.endswith("%") else 1))
    return numbers


def _build_table(sheet: str, rows: list[list[object]], percent_cells: set[tuple[int, int]]) -> Table | None:
    header = header_position(rows)
    if header + 1 >= len(rows):
        return None
    width = max(len(row) for row in rows)
    body: list[tuple[int, list[object]]] = []
    skipped = 0
    for position, row in enumerate(rows[header + 1:], start=header + 1):
        texts = [cell_text(value, "") for value in row]
        label = next((text for text in texts if text.strip()), None)
        if label is None:
            continue
        if _TOTAL_LABEL.fullmatch(_normalize(label)):
            skipped += 1
            continue
        body.append((position, [*row, *[None] * (width - len(row))]))
    if not body:
        return None

    columns: list[Column] = []
    names: dict[str, int] = {}
    titles = [*rows[header], *[None] * (width - len(rows[header]))]
    for index in range(width):
        values = [row[index] for _, row in body]
        texts = [" ".join(cell_text(value, "").split()) for value in values]
        name = " ".join(cell_text(titles[index], "").split())
        if not name and not any(texts):
            continue
        name = name or f"Cột {index + 1}"
        names[name] = names.get(name, 0) + 1
        if names[name] > 1:
            name = f"{name} ({names[name]})"
        is_number = [isinstance(value, (int, float)) and not isinstance(value, bool) for value in values]
        parsed = _parse_numbers(["" if number else text for number, text in zip(is_number, texts)])
        columns.append(Column(
            name=name,
            texts=texts,
            numbers=[float(value) if number else other for value, number, other in zip(values, is_number, parsed)],
            is_percent=any((position, index) in percent_cells for position, _ in body)
            or any(text.endswith("%") and number is not None for text, number in zip(texts, parsed)),
        ))
    return Table(sheet, columns, len(body), skipped)


def load_tables(filename: str, content: bytes) -> list[Table]:
    """One table per sheet. The header is the first row with several filled cells."""
    if PurePath(filename).suffix.lower() in (".csv", ".tsv"):
        table = _build_table("", [list(row) for row in read_csv_rows(content)], set())
        return [table] if table else []

    tables = []
    for sheet in openpyxl.load_workbook(open_office_file(content), data_only=True).worksheets:
        cells = list(sheet.iter_rows())
        rows = fill_merged_cells(sheet, [[cell.value for cell in row] for row in cells])
        percent_cells = {
            (r, c) for r, row in enumerate(cells) for c, cell in enumerate(row) if "%" in cell.number_format
        }
        table = _build_table(sheet.title, rows, percent_cells)
        if table:
            tables.append(table)
    return tables


def describe_table(table: Table) -> str:
    """Columns and example values, for the LLM that writes the query."""
    lines = []
    for column in table.columns:
        distinct = list(dict.fromkeys(text for text in column.texts if text))
        is_number = any(number is not None for number in column.numbers)
        shown = distinct if len(distinct) <= MAX_LISTED_VALUES and not is_number else distinct[:3]
        label = "các giá trị" if len(shown) == len(distinct) else "ví dụ"
        lines.append(f"- {column.name} ({'số' if is_number else 'chữ'}); {label}: {', '.join(t[:60] for t in shown)}")
    return "\n".join(lines)


_COMPARE: dict[str, Callable[[object, object], bool]] = {
    ">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le,
}


def _matching_rows(table: Table, condition: TableFilter) -> set[int]:
    column = table.column(condition.column)
    wanted = _normalize(condition.value)
    if condition.operator == "contains":
        return {i for i, text in enumerate(column.texts) if wanted in _normalize(text)}

    try:
        number = float(wanted.rstrip("%")) / (100 if wanted.endswith("%") else 1)
    except ValueError:
        number = None
    if condition.operator in ("=", "!="):
        equal = {
            i for i, text in enumerate(column.texts)
            if _normalize(text) == wanted
            or (number is not None and column.numbers[i] is not None and math.isclose(column.numbers[i], number))
        }
        return equal if condition.operator == "=" else set(range(table.row_count)) - equal

    compare = _COMPARE[condition.operator]
    if number is not None and any(value is not None for value in column.numbers):
        return {i for i, value in enumerate(column.numbers) if value is not None and compare(value, number)}
    # Dates of Excel cells are ISO text, which sorts by time.
    if _ISO_DATE.match(wanted) and all(_ISO_DATE.match(text) for text in column.texts if text):
        return {i for i, text in enumerate(column.texts) if text and compare(text[:len(wanted)], wanted)}
    raise TableQueryError(f"Không so sánh lớn/nhỏ được trên cột '{column.name}' với '{condition.value}'.")


def format_number(value: float, is_percent: bool = False) -> str:
    """Vietnamese notation: 1.250,5"""
    if is_percent:
        return format_number(value * 100) + "%"
    rounded = round(value, 2) if abs(value) >= 1 else float(f"{value:.4g}")
    return f"{rounded:,.15g}".translate(str.maketrans(",.", ".,"))


_LABELS = {
    "sum": "Tổng", "avg": "Trung bình", "count": "Số dòng", "count_distinct": "Số giá trị khác nhau",
    "max": "Lớn nhất", "min": "Nhỏ nhất",
}


def _calculate(operation: str, column: Column, rows: list[int]) -> float:
    if operation == "count":
        return len(rows)
    if operation == "count_distinct":
        return len({_normalize(column.texts[i]) for i in rows if column.texts[i]})
    numbers = [number for i in rows if (number := column.numbers[i]) is not None]
    if operation == "sum":
        return math.fsum(numbers)
    if operation == "avg":
        return math.fsum(numbers) / len(numbers)
    return max(numbers) if operation == "max" else min(numbers)


def run_query(table: Table, query: TableQuery) -> str:
    """The result, with what is needed to check it: conditions, row counts, skipped cells."""
    column = table.column(query.column)
    selected = set(range(table.row_count))
    for condition in query.filters:
        selected &= _matching_rows(table, condition)
    rows = sorted(selected)
    lines = [f"Đã xét toàn bộ {table.row_count} dòng của bảng."]
    if query.filters:
        conditions = "; ".join(f"{f.column} {f.operator} {f.value}" for f in query.filters)
        lines.append(f"Có {len(rows)} dòng khớp điều kiện: {conditions}.")
    if table.total_rows_skipped:
        lines.append(f"Đã bỏ {table.total_rows_skipped} dòng tổng có sẵn trong bảng để không cộng hai lần.")
    if not rows:
        return "\n".join([*lines, "Không có dòng nào khớp điều kiện."])

    needs_numbers = query.operation not in ("count", "count_distinct")
    if needs_numbers:
        usable = [i for i in rows if column.numbers[i] is not None]
        if not usable:
            raise TableQueryError(f"Cột '{column.name}' không có số để tính.")
        if len(usable) < len(rows):
            lines.append(f"Bỏ qua {len(rows) - len(usable)} ô trống hoặc không phải số.")
        rows = usable

    is_percent = column.is_percent and needs_numbers
    label = _LABELS[query.operation] + ("" if query.operation == "count" else f" {column.name}")
    if query.group_by:
        by = table.column(query.group_by)
        groups: dict[str, list[int]] = {}
        for i in rows:
            groups.setdefault(by.texts[i] or "(trống)", []).append(i)
        results = {name: _calculate(query.operation, column, members) for name, members in groups.items()}
        ordered = sorted(results, key=lambda name: results[name], reverse=True)
        lines.append(f"{label} theo {by.name}, từ cao xuống thấp ({len(ordered)} nhóm):")
        if len(ordered) > MAX_GROUPS:
            half = MAX_GROUPS // 2
            lines[-1] = lines[-1][:-1] + f", chỉ hiện {half} nhóm đầu và {half} nhóm cuối:"
            ordered = ordered[:half] + ordered[-half:]
        lines += [f"- {name}: {format_number(results[name], is_percent)}" for name in ordered]
        return "\n".join(lines)

    result = _calculate(query.operation, column, rows)
    lines.append(f"{label}: {format_number(result, is_percent)}")
    if query.operation in ("max", "min"):
        found = [i for i in rows if column.numbers[i] == result]
        lines.append(f"Đây là giá trị của một dòng, không phải tổng của một nhóm. Có {len(found)} dòng đạt giá trị này:")
        lines += ["- " + "; ".join(f"{c.name}: {c.texts[i]}" for c in table.columns if c.texts[i]) for i in found[:MAX_ROWS_SHOWN]]
    return "\n".join(lines)
