// Copying a table out of an answer or a document so it pastes as rows and
// columns: one click writes an HTML table and tab-separated text together
// (Sheets, Excel, Docs and Notion read the HTML; plain-text targets get the
// tabs), plus Markdown and a CSV download. Every format is built from the
// same cleaned cell text, never from the page's own HTML.
//
// Spreadsheet safety follows mastra's table-csv: a cell that starts like a
// formula (= + - @, their full-width forms, or a tab or line break), even
// after spaces or a byte-order mark, gets a leading apostrophe so it stays
// text. A plain number such as -5 or +3.2 is left as a number.

const FORMULA = /^[\s\uFEFF]*[=+\-@\uFF1D\uFF0B\uFF0D\uFF20\t\r\n]/;
const NUMBER = /^[+-]?(\d+([.,]\d+)*|\.\d+)(e[+-]?\d+)?%?$/i;

/** One cell as safe, single-line text. */
export function cleanCell(value: string): string {
  const text = value.replace(/\r\n?|\n|\t/g, " ").replace(/ {2,}/g, " ").trim();
  return FORMULA.test(value) && !NUMBER.test(text) ? `'${text}` : text;
}

const clean = (rows: string[][]) => rows.map((r) => r.map(cleanCell));

/** Rows as tab-separated text (Excel and Sheets split a paste on tabs). A
 * cell with a double quote is quoted, its quotes doubled: Excel reads quotes
 * in pasted text as field delimiters, so a bare `"=1+1"` would become a
 * formula and an unmatched `"` would swallow the following cells. */
export function tableTsv(rows: string[][]): string {
  const cell = (v: string) => (v.includes('"') ? `"${v.replace(/"/g, '""')}"` : v);
  return clean(rows).map((r) => r.map(cell).join("\t")).join("\r\n");
}

/** A spreadsheet-safe CSV: quoted where needed, CRLF rows. */
export function tableCsv(rows: string[][]): string {
  const cell = (v: string) => (/[",\r\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v);
  return clean(rows).map((r) => r.map(cell).join(",")).join("\r\n");
}

const escapeHtml = (v: string) =>
  v.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

/** A text-only HTML table; the first row is the header. */
export function tableHtml(rows: string[][]): string {
  const [head, ...body] = clean(rows);
  if (!head) return "<table></table>";
  const tr = (r: string[], tag: "th" | "td") => `<tr>${r.map((c) => `<${tag}>${escapeHtml(c)}</${tag}>`).join("")}</tr>`;
  return `<table><thead>${tr(head, "th")}</thead><tbody>${body.map((r) => tr(r, "td")).join("")}</tbody></table>`;
}

/** A GitHub-flavoured Markdown table; the first row is the header. */
export function tableMarkdown(rows: string[][]): string {
  const [head, ...body] = clean(rows);
  if (!head) return "";
  const width = Math.max(...[head, ...body].map((r) => r.length));
  const pad = (r: string[]) => [...r, ...Array(width - r.length).fill("")];
  const line = (r: string[]) => `| ${pad(r).map((c) => c.replace(/\\/g, "\\\\").replace(/\|/g, "\\|")).join(" | ")} |`;
  return [line(head), `| ${Array(width).fill("---").join(" | ")} |`, ...body.map(line)].join("\n");
}

/** The text of every cell of a rendered table, row by row. */
export function rowsOf(table: HTMLTableElement | null): string[][] {
  return Array.from(table?.querySelectorAll("tr") ?? []).map((tr) =>
    Array.from(tr.querySelectorAll("th,td")).map((c) => (c.textContent ?? "").trim()));
}

/** Copy both formats in one go. Async Clipboard first; where the browser
 * refuses it (plain-http self-hosting, older browsers), a copy event that
 * sets both formats; last, the tab-separated text alone. */
export async function copyTable(rows: string[][]): Promise<boolean> {
  const html = tableHtml(rows);
  const tsv = tableTsv(rows);
  try {
    if (typeof ClipboardItem !== "undefined" && navigator.clipboard?.write) {
      await navigator.clipboard.write([new ClipboardItem({
        "text/html": new Blob([html], { type: "text/html" }),
        "text/plain": new Blob([tsv], { type: "text/plain" }),
      })]);
      return true;
    }
  } catch {
    // fall through to the copy event
  }
  if (copyWithEvent({ "text/html": html, "text/plain": tsv })) return true;
  const { copyText } = await import("../components/ShareDialog");
  return copyText(tsv);
}

function copyWithEvent(data: Record<string, string>): boolean {
  let done = false;
  const onCopy = (e: ClipboardEvent) => {
    if (!e.clipboardData) return;
    for (const [type, value] of Object.entries(data)) e.clipboardData.setData(type, value);
    e.preventDefault();
    done = true;
  };
  document.addEventListener("copy", onCopy, true);
  try {
    // execCommand fires the copy event only with a selection on some browsers.
    const probe = document.createElement("textarea");
    probe.value = " ";
    probe.setAttribute("readonly", "");
    probe.style.position = "fixed";
    probe.style.opacity = "0";
    document.body.appendChild(probe);
    probe.select();
    const ok = document.execCommand("copy");
    probe.remove();
    return ok && done;
  } catch {
    return false;
  } finally {
    document.removeEventListener("copy", onCopy, true);
  }
}

/** Save the table as a .csv file (with a byte-order mark, so Excel reads UTF-8). */
export function downloadCsv(rows: string[][], name = "table.csv"): void {
  const url = URL.createObjectURL(new Blob(["\uFEFF" + tableCsv(rows)], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
