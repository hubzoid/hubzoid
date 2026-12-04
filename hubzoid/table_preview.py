"""A spreadsheet or CSV file as a table to look at: the first rows of each
sheet, as plain text cells, for the web app's Documents pane and published
artifact pages. Read on the server with the standard library's ``csv`` and
``openpyxl`` (already a dependency for Excel exports), never in the browser.

Values only: a formula shows the value Excel last saved (openpyxl
``data_only``), never the formula; styles, charts and images are left out.
A preview is capped (rows, columns, characters a cell, sheets) and says what
it left out.

Resource policy: the server's work is bounded, not only what is shown. An
Excel file is refused before parsing when it would expand past
``upload_previews.OFFICE_MAX_EXPANDED_BYTES`` (a zip bomb; this also bounds
the shared strings openpyxl loads up front). Its declared size is ignored
(``reset_dimensions``: a wrong ``<dimension>`` neither hides rows nor makes
millions of empty ones); at most ``MAX_SCAN_ROWS`` rows a sheet and
``MAX_SCAN_TOTAL`` in all are read, ``MAX_SCAN_COLS`` columns of each, and
past that the total is unknown (``total_rows`` None). Before openpyxl reads a
sheet, a streaming pass over its XML (``_plan``) counts cells: openpyxl builds
a whole row in memory, so a row with more cells than Excel allows (16,384) is
refused, and the rows read stop once ``MAX_SCAN_CELLS`` cells are reached.
The same pass notices values past ``MAX_SCAN_COLS``, so they are reported as
left out, never silently dropped. A damaged sheet is a ``TablePreviewError``. A CSV is read up to
``MAX_CSV_BYTES``. All sheets together keep at most ``MAX_TOTAL_CHARS``
characters, so a response stays around a megabyte.

A ``.csv`` file's delimiter is sniffed among comma, semicolon, tab and pipe
(comma when unclear); ``.tsv`` is always tab.

How others do it: sim parses CSV on the server (csv-parse, 1,000 rows,
sniffed delimiter) and caps Excel at 1,000 rows and 200 columns with an
uncompressed-size guard; open-webui and sim show one tab per sheet.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
from pathlib import Path

MAX_ROWS = 500
MAX_COLS = 60
MAX_CELL = 500
MAX_SHEETS = 20
#: bytes of a CSV read for a preview (a larger file shows its first rows)
MAX_CSV_BYTES = 8 * 1024 * 1024
#: rows read from one sheet, and from all sheets, before the count stops
MAX_SCAN_ROWS = 20_000
MAX_SCAN_TOTAL = 60_000
#: columns read of each spreadsheet row (to notice a wider table than shown)
MAX_SCAN_COLS = 256
#: cells openpyxl may build for one preview, and in one row (Excel's own column limit)
MAX_SCAN_CELLS = 2_000_000
MAX_ROW_CELLS = 16_384
#: characters kept across every sheet of one preview
MAX_TOTAL_CHARS = 1_000_000

CSV_SUFFIXES = (".csv", ".tsv")
EXCEL_SUFFIXES = (".xlsx", ".xlsm")
SUFFIXES = CSV_SUFFIXES + EXCEL_SUFFIXES


class TablePreviewError(Exception):
    """The file can't be shown as a table. ``message`` is safe to show."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def supported(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in SUFFIXES


def table(filename: str, payload: bytes, *, max_rows: int = MAX_ROWS, max_cols: int = MAX_COLS) -> dict:
    """``{"sheets": [{"name", "rows", "total_rows", "truncated", "cols_truncated"}]}``.
    ``total_rows`` counts non-empty rows, or is None when it is unknown (a
    CSV cut at ``MAX_CSV_BYTES``, a sheet longer than the rows read). The
    last sheet may carry ``more_sheets``: how many were left out."""
    suffix = Path(filename or "").suffix.lower()
    budget = [MAX_TOTAL_CHARS]
    if suffix in CSV_SUFFIXES:
        return {"sheets": [_csv(payload, "\t" if suffix == ".tsv" else None, max_rows, max_cols, budget)]}
    if suffix in EXCEL_SUFFIXES:
        return {"sheets": _excel(payload, max_rows, max_cols, budget)}
    raise TablePreviewError("There is no table preview for this type of file.")


def _keep(row: list[str], max_cols: int, budget: list[int]) -> list[str] | None:
    """The row's first cells as preview text, or None once all sheets
    together have used ``MAX_TOTAL_CHARS``."""
    cells = [_cell(c) for c in row[:max_cols]]
    size = sum(len(c) for c in cells) + len(cells)
    if size > budget[0]:
        budget[0] = 0
        return None
    budget[0] -= size
    return cells


def _cell(value) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text if len(text) <= MAX_CELL else text[: MAX_CELL - 1] + "…"


def _decode(payload: bytes) -> str:
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel's "CSV" on Windows: cp1252 decodes any byte; no file is refused for its encoding.
        return payload.decode("cp1252", errors="replace")


def _delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _csv(payload: bytes, delimiter: str | None, max_rows: int, max_cols: int, budget: list[int]) -> dict:
    cut = len(payload) > MAX_CSV_BYTES
    raw = payload[:MAX_CSV_BYTES]
    if cut:
        # Never end inside a multi-byte character: stop at the last line break.
        raw = raw[: raw.rfind(b"\n") + 1] or raw
    text = _decode(raw)
    delimiter = delimiter or _delimiter(text[:65536])
    records: list[list[str]] = []
    total = 0
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            if not any(c.strip() for c in row):
                continue
            total += 1
            if len(records) <= max_rows:      # one spare: the cut may have to drop the last
                records.append(row)
    except csv.Error as exc:
        raise TablePreviewError(f"This file couldn't be read as a table ({exc}).") from None
    if cut and total <= max_rows:
        # A line break is not a record boundary (a quoted cell can hold one):
        # the last record of a cut file may be incomplete, so it is dropped.
        records = records[:-1]
    rows: list[list[str]] = []
    wide = False
    for row in records[:max_rows]:
        kept = _keep(row, max_cols, budget)
        if kept is None:
            break
        wide = wide or len(row) > max_cols
        rows.append(kept)
    return {"name": "", "rows": rows, "total_rows": None if cut else total,
            "truncated": cut or total > len(rows), "cols_truncated": wide}


def _value(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ", timespec="seconds").removesuffix(" 00:00:00")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    return str(v)


def _column(ref: str) -> int:
    """The column number of a cell reference such as ``KN1`` (0 when unknown)."""
    n = 0
    for ch in ref:
        if "A" <= ch <= "Z":
            n = n * 26 + ord(ch) - 64
        elif "a" <= ch <= "z":
            n = n * 26 + ord(ch) - 96
        else:
            break
    return n


def _plan(archive, path: str, limit: int, cells_left: int) -> tuple[int, int, bool, bool]:
    """A streaming pass over one sheet's XML before openpyxl reads it:
    (the last row number openpyxl may read, cells in those rows, whether a
    value lies past ``MAX_SCAN_COLS``, whether rows were left unread). Refuses a row with more cells than
    Excel allows: openpyxl would build all of them in memory."""
    from defusedxml import ElementTree as ET

    last = cells = 0
    far = cut = False
    row_no = row_cells = 0
    sheet_data = None
    with archive.open(path) as src:
        for event, el in ET.iterparse(src, events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if event == "start":
                if tag == "sheetData":
                    sheet_data = el
                elif tag == "row":
                    r = el.get("r")
                    row_no = int(r) if r and r.isdigit() else row_no + 1
                    row_cells = 0
                    if row_no > limit:
                        cut = True
                        break
                elif tag == "c":
                    row_cells += 1
                    if row_cells > MAX_ROW_CELLS:
                        raise TablePreviewError("This spreadsheet has a row with more cells than Excel allows, "
                                                "so it can't be previewed. Download it instead.")
                    if not far and _column(el.get("r") or "") > MAX_SCAN_COLS:
                        far = True
            elif tag == "row":
                if cells + row_cells > cells_left:
                    cut = True
                    break                     # openpyxl stops before this row
                cells += row_cells
                last = row_no
                if sheet_data is not None:
                    sheet_data.clear()        # keep memory flat
    return min(last, limit), cells, far, cut


def _excel(payload: bytes, max_rows: int, max_cols: int, budget: list[int]) -> list[dict]:
    from .upload_previews import _office_too_big

    problem = _office_too_big(payload)
    if problem:
        raise TablePreviewError(f"This spreadsheet can't be previewed: {problem}.")
    try:
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - a damaged or password-protected file
        raise TablePreviewError("This spreadsheet couldn't be opened. Download it to open it in Excel.") from None
    sheets: list[dict] = []
    scan_left, cells_left = MAX_SCAN_TOTAL, MAX_SCAN_CELLS
    names = list(wb.sheetnames)
    try:
        for ws in wb.worksheets[:MAX_SHEETS]:
            if scan_left <= 0 or cells_left <= 0 or budget[0] <= 0:
                break
            limit = min(MAX_SCAN_ROWS, scan_left)
            path = getattr(ws, "_worksheet_path", None)
            if path and getattr(wb, "_archive", None) is not None:
                upto, cells, far, cut = _plan(wb._archive, path, limit, cells_left)
            else:                             # not a read-only sheet (a chartsheet has no rows)
                upto, cells, far, cut = 0, 0, False, False
            cells_left -= cells
            if hasattr(ws, "reset_dimensions"):
                ws.reset_dimensions()      # never trust the declared size (too small hides rows)
            rows: list[list[str]] = []
            total = scanned = 0
            wide = full = False
            if upto > 0:
                for row in ws.iter_rows(min_row=1, max_row=upto, max_col=max(MAX_SCAN_COLS, max_cols + 1),
                                        values_only=True):
                    scanned += 1
                    values = [_value(v) for v in row]
                    while values and values[-1] == "":
                        values.pop()
                    if not values:
                        continue
                    total += 1
                    if len(rows) < max_rows and not full:
                        kept = _keep(values, max_cols, budget)
                        if kept is None:
                            full = True
                            continue
                        wide = wide or len(values) > max_cols
                        rows.append(kept)
            scan_left -= max(scanned, 1)
            # Rows past the ones read, or values past the columns read: the total is unknown.
            more = cut or far
            width = max((len(r) for r in rows), default=0)
            sheets.append({"name": str(ws.title), "rows": [r + [""] * (width - len(r)) for r in rows],
                           "total_rows": None if more else total, "truncated": more or total > len(rows),
                           "cols_truncated": wide or far})
    except TablePreviewError:
        raise
    except Exception:  # noqa: BLE001 - a damaged sheet: a message, never a server error
        raise TablePreviewError("This spreadsheet couldn't be read. Download it to open it in Excel.") from None
    finally:
        wb.close()
    if sheets and len(names) > len(sheets):
        sheets[-1]["more_sheets"] = len(names) - len(sheets)
    return sheets
