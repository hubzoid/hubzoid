"""Spreadsheet and CSV previews (``hubzoid.table_preview``): what the
Documents pane and published pages show for .csv, .tsv and .xlsx files."""
from __future__ import annotations

import datetime as dt
import io
import zipfile

import pytest

from hubzoid import table_preview as tp


def _xlsx(sheets: dict[str, list[list]]) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_csv_with_bom_quotes_and_line_breaks_in_cells():
    data = '﻿Name,Note,Amount\r\n"Ana, A.","two\nlines",12\r\nBen,,-5\r\n\r\n'.encode()
    [sheet] = tp.table("orders.csv", data)["sheets"]
    assert sheet["rows"] == [["Name", "Note", "Amount"], ["Ana, A.", "two\nlines", "12"], ["Ben", "", "-5"]]
    assert sheet["total_rows"] == 3 and sheet["truncated"] is False


@pytest.mark.parametrize("text,delimiter", [("a;b;c\n1;2;3\n", ";"), ("a|b\n1|2\n", "|"), ("a,b\n1,2\n", ",")])
def test_csv_delimiter_is_sniffed(text, delimiter):
    rows = tp.table("x.csv", text.encode())["sheets"][0]["rows"]
    assert rows[0][1] == "b" and len(rows[1]) == len(rows[0])


def test_tsv_uses_tabs_even_with_commas():
    rows = tp.table("x.tsv", b"a,1\tb\nc,2\td\n")["sheets"][0]["rows"]
    assert rows == [["a,1", "b"], ["c,2", "d"]]


def test_windows_encoded_csv_is_read():
    rows = tp.table("x.csv", "Café,€5\n".encode("cp1252"))["sheets"][0]["rows"]
    assert rows == [["Café", "€5"]]


def test_caps_rows_columns_and_cells():
    data = "\n".join(",".join(f"r{r}c{c}" for c in range(80)) for r in range(700)).encode()
    [sheet] = tp.table("big.csv", data)["sheets"]
    assert len(sheet["rows"]) == tp.MAX_ROWS and sheet["total_rows"] == 700 and sheet["truncated"]
    assert len(sheet["rows"][0]) == tp.MAX_COLS and sheet["cols_truncated"]
    long = tp.table("x.csv", ("y" * 2000).encode())["sheets"][0]["rows"][0][0]
    assert len(long) == tp.MAX_CELL and long.endswith("…")


def test_a_huge_csv_is_cut_at_a_line(monkeypatch):
    monkeypatch.setattr(tp, "MAX_CSV_BYTES", 64)
    data = ("abc,def\n" * 40).encode()
    [sheet] = tp.table("x.csv", data)["sheets"]
    assert all(r == ["abc", "def"] for r in sheet["rows"])
    assert sheet["truncated"] and sheet["total_rows"] is None


def test_excel_every_sheet_with_values_not_formulas():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Orders"
    ws.append(["SKU", "Qty", "Price", "Total", "Date", "Paid"])
    ws.append(["A1", 3, 2.5, "=B2*C2", dt.datetime(2026, 12, 1), True])
    ws.append([None, None, None, None, None, None])
    ws.append(["B2", 1, 10.0, None, dt.date(2026, 12, 2), False])
    wb.create_sheet("Notes").append(["only", "one"])
    buf = io.BytesIO()
    wb.save(buf)
    out = tp.table("book.xlsx", buf.getvalue())["sheets"]
    assert [s["name"] for s in out] == ["Orders", "Notes"]
    orders = out[0]["rows"]
    assert orders[0] == ["SKU", "Qty", "Price", "Total", "Date", "Paid"]
    # openpyxl wrote no cached value for the formula: the cell is empty, never "=B2*C2".
    assert orders[1] == ["A1", "3", "2.5", "", "2026-12-01", "TRUE"]
    assert orders[2][:3] == ["B2", "1", "10"] and orders[2][5] == "FALSE"
    assert out[0]["total_rows"] == 3 and out[1]["rows"] == [["only", "one"]]


def test_excel_rows_are_padded_and_trailing_blanks_dropped():
    out = tp.table("x.xlsx", _xlsx({"S": [["a", "b", "c"], ["d", None, None]]}))["sheets"][0]["rows"]
    assert out == [["a", "b", "c"], ["d", "", ""]]


def test_excel_zip_bomb_and_damaged_files_are_refused(monkeypatch):
    from hubzoid import upload_previews

    monkeypatch.setattr(upload_previews, "OFFICE_MAX_EXPANDED_BYTES", 1000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/big.xml", "0" * 50_000)
    with pytest.raises(tp.TablePreviewError, match="expands"):
        tp.table("bomb.xlsx", buf.getvalue())
    monkeypatch.undo()
    with pytest.raises(tp.TablePreviewError, match="Office file|couldn't be opened"):
        tp.table("bad.xlsx", b"not a zip")


def test_unsupported_types():
    assert tp.supported("A.XLSX") and tp.supported("b.tsv") and not tp.supported("c.xls")
    with pytest.raises(tp.TablePreviewError):
        tp.table("old.xls", b"\xd0\xcf\x11\xe0")


def _with_sheet_xml(payload: bytes, change) -> bytes:
    """The workbook with its first sheet's XML rewritten by ``change``."""
    src, out = zipfile.ZipFile(io.BytesIO(payload)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = change(data.decode()).encode()
            z.writestr(info, data)
    return out.getvalue()


def _dimension(ref: str):
    import re

    return lambda xml: re.sub(r'<dimension ref="[^"]*"', f'<dimension ref="{ref}"', xml)


def test_a_wrong_declared_size_neither_hides_nor_invents_rows():
    rows = [["h1", "h2", "h3"]] + [[f"r{i}", i, i * 2] for i in range(6)]
    book = _xlsx({"S": rows})
    for ref in ("A1:A1", "A1:XFD1048576"):          # understated, overstated
        [sheet] = tp.table("x.xlsx", _with_sheet_xml(book, _dimension(ref)))["sheets"]
        assert len(sheet["rows"]) == 7 and sheet["rows"][0] == ["h1", "h2", "h3"], ref
        assert sheet["rows"][-1] == ["r5", "5", "10"] and sheet["total_rows"] == 7, ref
        assert not sheet["truncated"] and not sheet["cols_truncated"], ref


def test_a_far_away_row_is_not_read_row_by_row(monkeypatch):
    """A cell at row 1,000,000 would make openpyxl fill in every empty row
    before it: the scan stops at MAX_SCAN_ROWS and the total is unknown."""
    import time

    book = _xlsx({"S": [["a", "b"], ["c", "d"]]})
    far = _with_sheet_xml(book, lambda xml: xml.replace(
        "</sheetData>", '<row r="1000000"><c r="A1000000" t="inlineStr"><is><t>far</t></is></c></row></sheetData>'))
    start = time.monotonic()
    [sheet] = tp.table("x.xlsx", far)["sheets"]
    assert time.monotonic() - start < 5
    assert sheet["rows"] == [["a", "b"], ["c", "d"]]
    assert sheet["total_rows"] is None and sheet["truncated"]


def test_scan_and_size_limits_hold_across_sheets(monkeypatch):
    monkeypatch.setattr(tp, "MAX_SCAN_ROWS", 30)
    monkeypatch.setattr(tp, "MAX_SCAN_TOTAL", 50)
    book = _xlsx({f"S{n}": [[f"{n}-{i}"] for i in range(40)] for n in range(3)})
    sheets = tp.table("x.xlsx", book)["sheets"]
    assert [s["name"] for s in sheets] == ["S0", "S1"] and sheets[-1]["more_sheets"] == 1
    assert sheets[0]["total_rows"] is None and len(sheets[0]["rows"]) == 30
    assert len(sheets[1]["rows"]) == 20 and sheets[1]["truncated"]
    monkeypatch.undo()
    monkeypatch.setattr(tp, "MAX_TOTAL_CHARS", 2000)
    wide = _xlsx({"A": [["x" * 400] * 3 for _ in range(5)], "B": [["y"]]})
    out = tp.table("x.xlsx", wide)["sheets"]
    kept = sum(len(c) for s in out for r in s["rows"] for c in r)
    assert kept <= 2000 and out[0]["truncated"]


def test_a_wider_sheet_than_shown_says_so():
    book = _xlsx({"S": [[f"c{i}" for i in range(tp.MAX_COLS + 5)]]})
    [sheet] = tp.table("x.xlsx", book)["sheets"]
    assert len(sheet["rows"][0]) == tp.MAX_COLS and sheet["cols_truncated"]


def test_a_cut_inside_a_quoted_cell_drops_the_partial_record(monkeypatch):
    head = b'id,note\n1,"short"\n2,"line one\nline two\nline three ' + b"z" * 60 + b'"\n3,end\n'
    monkeypatch.setattr(tp, "MAX_CSV_BYTES", head.index(b"line three") + 4)
    [sheet] = tp.table("x.csv", head)["sheets"]
    assert sheet["rows"] == [["id", "note"], ["1", "short"]]
    assert sheet["total_rows"] is None and sheet["truncated"]


def _rows_xml(rows_xml: str):
    import re

    return lambda xml: re.sub(r"<sheetData>.*</sheetData>|<sheetData/>", f"<sheetData>{rows_xml}</sheetData>", xml,
                              flags=re.S)


def test_a_row_with_more_cells_than_excel_allows_is_refused_before_parsing():
    """openpyxl builds a whole row in memory before any limit applies: a row
    of repeated cells past Excel's 16,384 columns is refused by the
    streaming pre-scan (a few kilobytes compressed, megabytes parsed)."""
    cells = '<c r="A1" t="inlineStr"><is><t>x</t></is></c>' * (tp.MAX_ROW_CELLS + 1)
    book = _with_sheet_xml(_xlsx({"S": [["a"]]}), _rows_xml(f'<row r="1">{cells}</row>'))
    with pytest.raises(tp.TablePreviewError, match="more cells than Excel allows"):
        tp.table("x.xlsx", book)


def test_the_cell_budget_stops_reading_and_says_the_total_is_unknown(monkeypatch):
    monkeypatch.setattr(tp, "MAX_SCAN_CELLS", 25)
    book = _xlsx({"S": [[f"r{i}", i] for i in range(40)]})
    [sheet] = tp.table("x.xlsx", book)["sheets"]
    assert len(sheet["rows"]) == 12 and sheet["total_rows"] is None and sheet["truncated"]


def test_values_past_the_columns_read_are_reported_not_dropped():
    book = _with_sheet_xml(_xlsx({"S": [["a"]]}), _rows_xml(
        '<row r="1"><c r="A1" t="inlineStr"><is><t>shown</t></is></c></row>'
        '<row r="2"><c r="KN2" t="inlineStr"><is><t>far right</t></is></c></row>'))
    [sheet] = tp.table("x.xlsx", book)["sheets"]
    assert sheet["rows"] == [["shown"]]
    assert sheet["cols_truncated"] and sheet["truncated"] and sheet["total_rows"] is None


def test_a_damaged_sheet_is_a_message_not_a_server_error():
    book = _with_sheet_xml(_xlsx({"S": [[1]]}), _rows_xml('<row r="1"><c r="A1"><v>BAD</v></c></row>'))
    with pytest.raises(tp.TablePreviewError, match="couldn't be read"):
        tp.table("x.xlsx", book)
