"""Convert files that contain real text to Markdown, locally and without a model."""

import codecs
import csv
import re
import unicodedata
import zipfile
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime, time
from io import BytesIO, StringIO

import docx
import openpyxl
from bs4 import BeautifulSoup
from docx.table import Table
from openpyxl.worksheet.worksheet import Worksheet
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

# Office files are zip archives: a small upload can unpack to gigabytes.
MAX_UNPACKED_BYTES = 100 * 1024 * 1024


def _markdown_table(rows: Iterable[Iterable[str]]) -> str:
    """The first row is the header. Empty rows and columns are dropped."""
    cleaned = [[" ".join(cell.split()).replace("|", "\\|") for cell in row] for row in rows]
    cleaned = [row for row in cleaned if any(row)]
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    cleaned = [row + [""] * (width - len(row)) for row in cleaned]
    used = [column for column in range(width) if any(row[column] for row in cleaned)]
    lines = ["| " + " | ".join(row[column] for column in used) + " |" for row in cleaned]
    return "\n".join([lines[0], "|" + " --- |" * len(used), *lines[1:]])


def open_office_file(content: bytes) -> BytesIO:
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            unpacked = sum(entry.file_size for entry in archive.infolist())
    except zipfile.BadZipFile as error:
        # Password-protected Office files are not zip archives either.
        raise ValueError("Tệp bị hỏng, có mật khẩu, hoặc không đúng định dạng của phần mở rộng.") from error
    if unpacked > MAX_UNPACKED_BYTES:
        raise ValueError("Tệp quá lớn sau khi giải nén. Hãy tách thành nhiều tệp nhỏ hơn.")
    return BytesIO(content)


def text_to_markdown(content: bytes) -> str:
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        # Windows Vietnamese stores tones as separate characters: compose them for search.
        return unicodedata.normalize("NFC", content.decode("cp1258"))
    except UnicodeDecodeError as error:
        raise ValueError("Không nhận ra bảng mã của tệp. Hãy lưu lại tệp ở dạng UTF-8.") from error


def read_csv_rows(content: bytes) -> Iterator[list[str]]:
    text = text_to_markdown(content)
    try:
        dialect = csv.Sniffer().sniff(text[:10_000], delimiters=",;\t|")
    except csv.Error:  # A single column has no delimiter to detect.
        dialect = csv.excel
    return csv.reader(StringIO(text), dialect)


def csv_to_markdown(content: bytes) -> str:
    return _markdown_table(read_csv_rows(content))


def html_to_markdown(content: bytes) -> str:
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "head", "nav"]):
        tag.decompose()
    # Last table first, so that an inner table is converted before the one around it.
    for table in reversed(soup("table")):
        if table.find_parent("table"):
            table.replace_with(" ".join(table.get_text(" ").split()))
            continue
        rows = [
            [cell.get_text(" ") for cell in row.find_all(["th", "td"], recursive=False)] for row in table("tr")
        ]
        table.replace_with(f"\n\n{_markdown_table(rows)}\n\n")
    for tag in soup(re.compile(r"^h[1-6]$")):
        tag.replace_with(f"\n\n{'#' * int(tag.name[1])} {' '.join(tag.get_text(' ').split())}\n\n")
    for tag in soup("br"):
        tag.replace_with("\n")
    for tag in soup("li"):
        tag.insert(0, "\n- ")
    for tag in soup(["p", "div", "section", "article", "ul", "ol", "pre", "blockquote"]):
        tag.insert(0, "\n\n")
        tag.append("\n\n")
    lines = [line.strip() for line in soup.get_text().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def docx_to_markdown(content: bytes) -> str:
    document = docx.Document(open_office_file(content))
    blocks: list[str] = []
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            blocks.append(_markdown_table([cell.text for cell in row.cells] for row in item.rows))
            continue
        text = item.text.strip()
        if not text:
            continue
        style = item.style.name if item.style else ""
        heading = re.match(r"(?:Heading (\d)|Title)", style)
        if heading:
            text = "#" * min(int(heading.group(1) or 1), 6) + " " + " ".join(text.split())
        elif style.startswith("List"):
            text = f"- {text}"
        blocks.append(text)
    return "\n\n".join(filter(None, blocks))


def cell_text(value: object, number_format: str) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime) and value.time() == time():
        value = value.date()
    if isinstance(value, (datetime, date, time)):
        return value.isoformat(" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # 15 digits is what Excel itself keeps; it hides 0.1 + 0.2 = 0.30000000000000004.
        return f"{value * 100:.15g}%" if "%" in number_format else f"{value:.15g}"
    return str(value)


def fill_merged_cells(sheet: Worksheet, rows: list[list]) -> list[list]:
    """Repeat a vertically merged label on each of its rows, or the rows lose their meaning."""
    filled = [list(row) for row in rows]
    for merged in sheet.merged_cells.ranges:
        for row in range(merged.min_row, merged.max_row):
            filled[row][merged.min_col - 1] = rows[merged.min_row - 1][merged.min_col - 1]
    return filled


def header_position(rows: list[list]) -> int:
    """Lines above a table (report title, unit, date) have one filled cell: they are not the header."""
    return next(
        (i for i, row in enumerate(rows) if sum(value is not None and value != "" for value in row) > 1), len(rows)
    )


def _sheet_to_markdown(sheet: Worksheet) -> str:
    rows = [[cell_text(cell.value, cell.number_format) for cell in row] for row in sheet.iter_rows()]
    rows = fill_merged_cells(sheet, rows)
    header = header_position(rows)
    intro = [text for row in rows[:header] for text in row if text]
    return "\n\n".join(filter(None, [*intro, _markdown_table(rows[header:])]))


def xlsx_to_markdown(content: bytes) -> str:
    # data_only: the last computed value instead of the formula.
    workbook = openpyxl.load_workbook(open_office_file(content), data_only=True)
    sheets = [(sheet.title, _sheet_to_markdown(sheet)) for sheet in workbook.worksheets]
    return "\n\n".join(f"# {title}\n\n{body}" for title, body in sheets if body)


def _iter_shapes(shapes: Iterable) -> Iterator:
    """Shapes in reading order, with the content of groups."""
    for shape in sorted(shapes, key=lambda s: (s.top or 0, s.left or 0)):
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _iter_shapes(shape.shapes)
        else:
            yield shape


def _chart_to_markdown(chart) -> str:
    plot = chart.plots[0]
    rows = [["", *(series.name for series in plot.series)]]
    for position, category in enumerate(plot.categories):
        rows.append([str(category), *(cell_text(series.values[position], "") for series in plot.series)])
    return _markdown_table(rows)


def pptx_to_markdown(content: bytes) -> str:
    slides: list[str] = []
    for number, slide in enumerate(Presentation(open_office_file(content)).slides, start=1):
        title = slide.shapes.title
        blocks = [f"## {' '.join(title.text.split())}"] if title is not None and title.text.strip() else []
        for shape in _iter_shapes(slide.shapes):
            if title is not None and shape.shape_id == title.shape_id:
                continue
            if shape.has_text_frame:
                blocks.append("\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip()))
            elif shape.has_table:
                blocks.append(_markdown_table([cell.text for cell in row.cells] for row in shape.table.rows))
            elif shape.has_chart:
                blocks.append(_chart_to_markdown(shape.chart))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            blocks.append(slide.notes_slide.notes_text_frame.text.strip())
        if any(blocks):
            # The chunker reads "## Trang N" as the page of the text that follows.
            slides.append("\n\n".join([f"## Trang {number}", *filter(None, blocks)]))
    return "\n\n".join(slides)


LOCAL_EXTRACTORS: dict[str, Callable[[bytes], str]] = {
    ".docx": docx_to_markdown,
    ".xlsx": xlsx_to_markdown,
    ".xlsm": xlsx_to_markdown,
    ".pptx": pptx_to_markdown,
    ".html": html_to_markdown,
    ".htm": html_to_markdown,
    ".csv": csv_to_markdown,
    ".tsv": csv_to_markdown,
    ".txt": text_to_markdown,
    ".md": text_to_markdown,
}
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
SUPPORTED_EXTENSIONS = (".pdf", *LOCAL_EXTRACTORS, *IMAGE_EXTENSIONS)
