// Table copy formats (src/app/chat/tableCopy.ts): the HTML table, tab-separated
// text, Markdown and CSV a table becomes, all from the same cleaned cells.
//   node --experimental-strip-types tests/app-table-copy.test.mts
import assert from "node:assert/strict";
import { cleanCell, tableCsv, tableHtml, tableMarkdown, tableTsv } from "../src/app/chat/tableCopy.ts";

// Formula-like cells stay text; plain numbers stay numbers.
for (const [input, out] of [
  ["=SUM(A1:A9)", "'=SUM(A1:A9)"],
  ["+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"],
  ["@SUM(1)", "'@SUM(1)"],
  ["  =1+1", "'=1+1"],
  ["\uFEFF=1", "'=1"],
  ["\uFF1D1+1", "'\uFF1D1+1"],
  ["-5", "-5"],
  ["+3.2", "+3.2"],
  ["-1,234.50", "-1,234.50"],
  ["-12%", "-12%"],
  ["- bullet", "'- bullet"],
  ["plain", "plain"],
  ["a\tb\nc", "a b c"],
])
  assert.equal(cleanCell(input), out, JSON.stringify(input));

const rows = [["Name", "Note", "Amount"], ["Ana <b>", "two\nlines\tand tab", "=2+2"], ["Ben | Co", "", "-5"]];

// Tabs and line breaks inside a cell never make extra columns or rows.
assert.equal(tableTsv(rows), "Name\tNote\tAmount\r\nAna <b>\ttwo lines and tab\t'=2+2\r\nBen | Co\t\t-5");
assert.equal(tableTsv(rows).split("\r\n").length, 3);
assert.ok(tableTsv(rows).split("\r\n").every((line) => line.split("\t").length === 3));

// Quotes: a quoted formula stays text, an unmatched quote can't swallow cells.
assert.equal(tableTsv([['"=1+1"', 'say "hi', "x"]]), '"""=1+1"""\t"say ""hi"\tx');
assert.equal(tableTsv([['"open', "b"], ["c", "d"]]).split("\r\n").length, 2);

// HTML: escaped text only, a header row.
assert.equal(
  tableHtml(rows),
  "<table><thead><tr><th>Name</th><th>Note</th><th>Amount</th></tr></thead><tbody>" +
    "<tr><td>Ana &lt;b&gt;</td><td>two lines and tab</td><td>'=2+2</td></tr>" +
    "<tr><td>Ben | Co</td><td></td><td>-5</td></tr></tbody></table>",
);

// Markdown: pipes escaped, short rows padded, a separator after the header.
assert.equal(
  tableMarkdown([["A", "B"], ["x|y"], ["1", "2"]]),
  "| A | B |\n| --- | --- |\n| x\\|y |  |\n| 1 | 2 |",
);

// CSV: quoted where needed, guarded.
assert.equal(tableCsv([["a,b", 'say "hi"', "=1"]]), '"a,b","say ""hi""",\'=1');

assert.equal(tableHtml([]), "<table></table>");
assert.equal(tableMarkdown([]), "");
console.log("table copy: ok");
