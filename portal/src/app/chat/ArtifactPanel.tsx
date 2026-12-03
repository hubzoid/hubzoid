// Documents the agent made in this conversation, beside it: Preview and Source,
// every version (generated or edited, with who and when), Copy, Download,
// full screen, and editing the source as a new version.
//
// Generated pages (HTML, SVG) run only inside the sandboxed artifact frame
// (/api/chat/artifact-frame): an opaque origin, scripts allowed, nothing else,
// and no network. The page's source reaches the frame as a message; this
// window never inserts it into its own document. A page wider than the panel
// is scaled to fit (Fit / Actual size), and a chart library the preview
// blocked or couldn't load is named instead of a blank page.
//
// Spreadsheets and CSV files show as a table (read on the server, one tab per
// sheet, the first rows); PDFs in the browser's own viewer, from a blob this
// window made after checking the bytes are a PDF (as mastra, CopilotKit and
// hermes do: Chromium's viewer is blank inside a sandboxed frame).
import { Select } from "../components/Select";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Download, Maximize2, Pencil, Scaling, X } from "lucide-react";
import { ApiError, enc, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { Button } from "../components/ui";
import { CopyButton, Table } from "./Markdown";
import { copyTable, downloadCsv, tableMarkdown } from "./tableCopy";
import { copyText } from "../components/ShareDialog";

export type ArtifactVersion = {
  version_id: string;
  ordinal: number;
  provenance: "generated" | "edited" | "imported";
  author_id: string;
  run_id: string | null;
  created_at: number;
  size_bytes: number;
  mime_type: string;
  base_version_id: string | null;
};
export type Artifact = {
  artifact_id: string;
  title: string;
  kind: "html" | "svg" | "markdown" | "image" | "pdf" | "text" | "download";
  /** How to show it: the kind, or "table" for a CSV, TSV or Excel file (older servers omit it). */
  preview?: Artifact["kind"] | "table";
  current_version_id: string;
  revision: number;
  updated_at: number;
  versions: ArtifactVersion[];
};

const TEXT_KINDS = new Set(["html", "svg", "markdown", "text"]);
/** Kinds whose source is text: shown, copied and edited in the Source tab (a CSV too). */
const textual = (a: Pick<Artifact, "kind">) => TEXT_KINDS.has(a.kind);
const shownKind = (a: Pick<Artifact, "kind" | "preview">) => a.preview ?? a.kind;

type Sheet = { name: string; rows: string[][]; total_rows: number | null; truncated: boolean; cols_truncated: boolean; more_sheets?: number };
type Blocked = { host: string; why: "blocked" | "failed"; what: "code" | "media" | "connect" | "frame" };

export async function loadArtifacts(apiBase: string, conversationId: string): Promise<Artifact[]> {
  const out = await get<{ items: Artifact[] }>(
    hubUrl(apiBase, `/api/chat/artifacts?conversation_id=${enc(conversationId)}`),
    { quiet401: true },
  );
  return out.items;
}

function contentUrl(apiBase: string, a: Artifact, versionId: string, extra = "") {
  return hubUrl(apiBase, `/api/chat/artifacts/${enc(a.artifact_id)}/versions/${enc(versionId)}/content${extra}`);
}

/** A generated page in the sandboxed frame. */
function SandboxFrame({ apiBase, kind, source, title, fit, onFit, onBlocked }: {
  apiBase: string; kind: string; source: string; title: string; fit: boolean;
  onFit: (wide: boolean, scale: number) => void; onBlocked: (b: Blocked) => void;
}) {
  const ref = useRef<HTMLIFrameElement>(null);
  const [ready, setReady] = useState(false);
  const handlers = useRef({ onFit, onBlocked });
  useEffect(() => {
    handlers.current = { onFit, onBlocked };
  });
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.source !== ref.current?.contentWindow) return;
      const d = (e.data ?? {}) as { type?: string; wide?: unknown; scale?: unknown; host?: unknown; why?: unknown; what?: unknown };
      if (d.type === "hz-frame-ready") setReady(true);
      else if (d.type === "hz-frame-fit" && typeof d.wide === "boolean" && typeof d.scale === "number")
        handlers.current.onFit(d.wide, d.scale);
      else if (d.type === "hz-frame-blocked" && typeof d.host === "string" && /^[a-z0-9.-]{1,253}$/.test(d.host) &&
               (d.why === "blocked" || d.why === "failed") && (d.what === "code" || d.what === "media" || d.what === "connect" || d.what === "frame"))
        handlers.current.onBlocked({ host: d.host, why: d.why, what: d.what });
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);
  useEffect(() => {
    // The frame's origin is opaque ("null"), so "*" is the only target that reaches it.
    if (ready) ref.current?.contentWindow?.postMessage({ type: "hz-render", kind, source }, "*");
  }, [ready, kind, source]);
  useEffect(() => {
    if (ready) ref.current?.contentWindow?.postMessage({ type: "hz-fit", fit }, "*");
  }, [ready, fit]);
  return (
    <iframe
      ref={ref}
      title={title}
      className="hz-artifact-frame"
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      src={hubUrl(apiBase, "/api/chat/artifact-frame")}
    />
  );
}

/** A spreadsheet or CSV file: one tab per sheet, the first rows, the same
 * Copy table, Markdown and CSV tools as a table in an answer. */
function TablePreview({ sheets, title }: { sheets: Sheet[]; title: string }) {
  const [index, setIndex] = useState(0);
  const sheet = sheets[Math.min(index, sheets.length - 1)];
  if (!sheet) return <div className="hz-artifact-empty">{t.artifacts.emptyTable}</div>;
  const base = title.replace(/\.[^.]+$/, "") || "table";
  const name = sheets.length > 1 ? `${base}-${sheet.name}` : base;
  const [head, ...body] = sheet.rows;
  return (
    <div className="hz-artifact-sheet">
      {sheets.length > 1 && (
        <div className="hz-artifact-tabs" role="tablist" aria-label={t.artifacts.sheets}
          onKeyDown={(e) => {
            // Arrow keys, Home and End move between sheets (the tabs pattern).
            const to = e.key === "ArrowRight" ? index + 1 : e.key === "ArrowLeft" ? index - 1
              : e.key === "Home" ? 0 : e.key === "End" ? sheets.length - 1 : null;
            if (to === null) return;
            e.preventDefault();
            const next = (to + sheets.length) % sheets.length;
            setIndex(next);
            (e.currentTarget.children[next] as HTMLElement | undefined)?.focus();
          }}>
          {sheets.map((s, i) => (
            <button key={`${i}-${s.name}`} role="tab" type="button" aria-selected={i === index}
              tabIndex={i === index ? 0 : -1} onClick={() => setIndex(i)}>
              {s.name || t.artifacts.sheet(i + 1)}
            </button>
          ))}
        </div>
      )}
      <div className="hz-artifact-sheet-tools">
        <span className="flex-1 text-[12px] text-mute">
          {sheet.truncated ? t.artifacts.rowsShown(sheet.rows.length, sheet.total_rows) : t.artifacts.rowsAll(sheet.rows.length)}
          {sheet.cols_truncated ? ` ${t.artifacts.colsCut}` : ""}
          {sheet.more_sheets ? ` ${t.artifacts.moreSheets(sheet.more_sheets)}` : ""}
        </span>
        <TableTool label={t.chat.copyTable} hint={t.chat.copyTableHint} run={() => copyTable(sheet.rows)} />
        <TableTool label={t.chat.copyMarkdown} hint={t.chat.copyMarkdownHint} run={() => copyText(tableMarkdown(sheet.rows))} />
        <TableTool label={t.chat.downloadCsv} hint={t.chat.downloadCsvHint} run={() => { downloadCsv(sheet.rows, `${name}.csv`); return true; }} />
      </div>
      <div className="hz-artifact-sheet-wrap" tabIndex={0} role={sheets.length > 1 ? "tabpanel" : "region"} aria-label={sheet.name || title}>
        <table>
          {head && <thead><tr>{head.map((c, i) => <th key={i}>{c}</th>)}</tr></thead>}
          <tbody>{body.map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j}>{c}</td>)}</tr>)}</tbody>
        </table>
      </div>
    </div>
  );
}

function TableTool({ label, hint, run }: { label: string; hint: string; run: () => Promise<boolean> | boolean }) {
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  useEffect(() => {
    if (state === "idle") return;
    const timer = setTimeout(() => setState("idle"), 1600);
    return () => clearTimeout(timer);
  }, [state]);
  return (
    <button type="button" className="hz-artifact-edit" title={state === "failed" ? t.chat.copyFailed : hint}
      aria-label={state === "done" ? t.copied : state === "failed" ? t.chat.copyFailed : hint}
      onClick={async () => setState((await run()) ? "done" : "failed")}>
      {state === "done" ? t.copied : label}
      <span className="sr-only" role="status">{state === "done" ? t.copied : state === "failed" ? t.chat.copyFailed : ""}</span>
    </button>
  );
}

const PDF_MAGIC = [0x25, 0x50, 0x44, 0x46, 0x2d]; // %PDF-

function isPdf(bytes: Uint8Array): boolean {
  // The header may follow a little junk (the PDF reference allows it within 1024 bytes).
  const end = Math.min(bytes.length - PDF_MAGIC.length, 1024);
  for (let i = 0; i <= end; i++) if (PDF_MAGIC.every((b, j) => bytes[i + j] === b)) return true;
  return false;
}

const MD_COMPONENTS = { table: Table };

export function ArtifactPanel({
  apiBase,
  artifacts,
  selectedId,
  onSelect,
  onClose,
  onChanged,
  canEdit,
}: {
  apiBase: string;
  artifacts: Artifact[];
  selectedId: string | null;
  onSelect: (id: string) => void;
  onClose: () => void;
  onChanged: () => void;
  canEdit: boolean;
}) {
  const artifact = artifacts.find((a) => a.artifact_id === selectedId) ?? artifacts[0];
  const [versionId, setVersionId] = useState<string | null>(null);
  const [tab, setTab] = useState<"preview" | "source">("preview");
  const [text, setText] = useState<string | null>(null);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [sheets, setSheets] = useState<Sheet[] | null>(null);
  const [fit, setFit] = useState(true);
  const [frameFit, setFrameFit] = useState<{ wide: boolean; scale: number }>({ wide: false, scale: 1 });
  const [blocked, setBlocked] = useState<Blocked[]>([]);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  // An edit saves against the version it started from, never a newer one a
  // list refresh brought in meanwhile (that one is someone else's: 409).
  const [editBase, setEditBase] = useState<{ versionId: string; revision: number } | null>(null);
  const [editError, setEditError] = useState<string | null>(null);
  const body = useRef<HTMLDivElement>(null);

  const current = versionId ?? artifact?.current_version_id ?? null;
  const version = useMemo(() => artifact?.versions.find((v) => v.version_id === current), [artifact, current]);

  useEffect(() => {
    setVersionId(null);
    setEditing(false);
    setEditError(null);
    setTab("preview");
  }, [artifact?.artifact_id]);

  // Loaded per document version, not per list object: a list refresh (a new
  // reply, another tab's edit) doesn't fetch the document again or redraw it.
  const artifactId = artifact?.artifact_id;
  const kind = artifact ? shownKind(artifact) : undefined;
  const stored = artifact?.kind;
  const mime = version?.mime_type;
  useEffect(() => {
    if (!artifactId || !kind || !current) return;
    let cancelled = false;
    setText(null);
    setFailed(null);
    setBlobUrl(null);
    setSheets(null);
    setBlocked([]);
    setFrameFit({ wide: false, scale: 1 });
    let made: string | null = null;
    (async () => {
      try {
        const ref = { artifact_id: artifactId } as Artifact;
        if (kind === "table") {
          // The source loads on its own: a CSV whose table can't be built still
          // shows and edits as text in the Source tab.
          const [table, source] = await Promise.allSettled([
            get<{ sheets: Sheet[] }>(contentUrl(apiBase, ref, current, "?as=table")),
            TEXT_KINDS.has(stored ?? "") ? get<{ text: string }>(contentUrl(apiBase, ref, current, "?as=text")) : null,
          ]);
          if (!cancelled && source.status === "fulfilled" && source.value) setText(source.value.text);
          if (table.status === "rejected") throw table.reason;
          if (!cancelled) setSheets(table.value.sheets);
        } else if (TEXT_KINDS.has(kind)) {
          const out = await get<{ text: string }>(contentUrl(apiBase, ref, current, "?as=text"));
          if (!cancelled) setText(out.text);
        } else if (kind === "pdf") {
          const res = await fetch(contentUrl(apiBase, ref, current), { credentials: "same-origin" });
          if (!res.ok) throw new Error(String(res.status));
          const bytes = new Uint8Array(await res.arrayBuffer());
          if (!isPdf(bytes)) throw new Error("not a pdf");
          if (cancelled) return;          // switched away meanwhile: make no URL to leak
          // The type is ours, never the file's claim: the browser can only show it as a PDF.
          made = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
          setBlobUrl(made);
        } else if (kind === "image") {
          const res = await fetch(contentUrl(apiBase, ref, current), { credentials: "same-origin" });
          if (!res.ok) throw new Error(String(res.status));
          const data = await res.arrayBuffer();
          if (cancelled) return;
          made = URL.createObjectURL(new Blob([data], { type: mime || "image/png" }));
          setBlobUrl(made);
        }
      } catch (e) {
        if (!cancelled) setFailed(e instanceof ApiError && e.message && kind === "table" ? e.message : t.artifacts.previewFailed);
      }
    })();
    return () => {
      cancelled = true;
      if (made) URL.revokeObjectURL(made);
    };
  }, [apiBase, artifactId, kind, stored, current, mime]);

  const save = useCallback(async () => {
    if (!artifact || !editBase) return;
    setSaving(true);
    setEditError(null);
    try {
      await post(hubUrl(apiBase, `/api/chat/artifacts/${enc(artifact.artifact_id)}/versions`), {
        content: draft,
        base_version_id: editBase.versionId,
        expected_revision: editBase.revision,
      });
      setEditing(false);
      setEditBase(null);
      setVersionId(null);
      onChanged();
    } catch (e) {
      const conflict = e instanceof ApiError && e.status === 409;
      setEditError(conflict ? t.artifacts.conflict : t.artifacts.saveFailed);
      // The newer version is fetched, so Cancel shows it; the text stays here.
      if (conflict) onChanged();
    } finally {
      setSaving(false);
    }
  }, [apiBase, artifact, editBase, draft, onChanged]);

  if (!artifact) return null;
  const shown = shownKind(artifact);
  const isLatest = current === artifact.current_version_id;
  const preview = (() => {
    if (failed && !editing) return <div className="hz-artifact-empty">{failed}</div>;
    if (shown === "html" || shown === "svg")
      return text === null ? <div className="hz-skeleton h-40 w-full" /> : (
        <div className="hz-artifact-framebox">
          {blocked.map((b) => (
            <div key={b.host + b.why + b.what} className="hz-artifact-notice" role="status">
              {b.why === "blocked" ? t.artifacts.blocked(b.host, b.what) : t.artifacts.failedLoad(b.host, b.what)}
            </div>
          ))}
          <SandboxFrame apiBase={apiBase} kind={shown} source={text} title={artifact.title} fit={fit}
            onFit={(wide, scale) => setFrameFit({ wide, scale })}
            onBlocked={(b) => setBlocked((all) => (all.some((x) => x.host === b.host && x.why === b.why && x.what === b.what) ? all : [...all, b].slice(0, 3)))} />
        </div>
      );
    if (shown === "markdown")
      return text === null ? <div className="hz-skeleton h-40 w-full" /> : (
        <div className="hz-md hz-artifact-doc">
          {/* No raw HTML: a markdown document renders as text and structure only. */}
          <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={MD_COMPONENTS}>{text}</ReactMarkdown>
        </div>
      );
    if (shown === "table")
      return sheets === null ? <div className="hz-skeleton h-40 w-full" /> : <TablePreview sheets={sheets} title={artifact.title} />;
    if (shown === "pdf")
      return blobUrl ? <iframe className="hz-artifact-frame" src={blobUrl} title={artifact.title} /> : <div className="hz-skeleton h-40 w-full" />;
    if (shown === "image") return blobUrl ? <img className="hz-artifact-img" src={blobUrl} alt={artifact.title} /> : null;
    if (shown === "text") return <pre className="hz-artifact-source">{text ?? ""}</pre>;
    return <div className="hz-artifact-empty">{t.artifacts.noPreview}</div>;
  })();

  return (
    <aside className="hz-artifact-panel" aria-label={t.artifacts.panel}>
      <div className="hz-artifact-head">
        {artifacts.length > 1 ? (
          <Select className="hz-artifact-select font-semibold" value={artifact.artifact_id} onValueChange={onSelect} aria-label={t.artifacts.choose} options={artifacts.map(a => ({value: a.artifact_id, label: a.title}))} />
        ) : (
          <span className="truncate text-[13px] font-semibold text-ink">{artifact.title}</span>
        )}
        <Select className="hz-artifact-select" value={current ?? ""} onValueChange={setVersionId} aria-label={t.artifacts.version} options={[...artifact.versions].reverse().map(v => ({value: v.version_id, label: t.artifacts.versionLabel(v.ordinal, v.provenance, v.version_id === artifact.current_version_id)}))} />
        <span className="flex-1" />
        {(shown === "html" || shown === "svg") && (frameFit.wide || !fit) && tab === "preview" && !editing && (
          <button
            type="button"
            className="hz-artifact-edit"
            aria-pressed={fit}
            title={fit ? t.artifacts.actualHint : t.artifacts.fitHint}
            onClick={() => setFit((f) => !f)}
          >
            <Scaling size={13} aria-hidden />
            {fit ? t.artifacts.fitShown(Math.round(frameFit.scale * 100)) : t.artifacts.actual}
          </button>
        )}
        {textual(artifact) && text !== null && <CopyButton text={text} label={t.artifacts.copy} />}
        <a
          className="hz-icon-link"
          href={contentUrl(apiBase, artifact, current ?? "")}
          download={artifact.title}
          aria-label={t.artifacts.download(artifact.title)}
          title={t.artifacts.downloadShort}
        >
          <Download size={15} aria-hidden />
        </a>
        <button
          type="button"
          className="hz-icon-link"
          aria-label={t.artifacts.fullscreen}
          title={t.artifacts.fullscreen}
          onClick={() => void body.current?.requestFullscreen?.().catch(() => {})}
        >
          <Maximize2 size={15} aria-hidden />
        </button>
        <button type="button" className="hz-icon-link" aria-label={t.artifacts.close} title={t.artifacts.close} onClick={onClose}>
          <X size={16} aria-hidden />
        </button>
      </div>
      {textual(artifact) && (
        <div className="hz-artifact-tabs" role="tablist" aria-label={artifact.title}>
          <button role="tab" type="button" aria-selected={tab === "preview" && !editing} onClick={() => { setTab("preview"); setEditing(false); setEditError(null); }}>
            {t.artifacts.preview}
          </button>
          <button role="tab" type="button" aria-selected={tab === "source" || editing} onClick={() => setTab("source")}>
            {t.artifacts.source}
          </button>
          <span className="flex-1" />
          {canEdit && isLatest && text !== null && !editing && (
            <button type="button" className="hz-artifact-edit" onClick={() => {
              setDraft(text);
              setEditBase({ versionId: current!, revision: artifact.revision });
              setEditError(null);
              setEditing(true);
            }}>
              <Pencil size={13} aria-hidden /> {t.artifacts.edit}
            </button>
          )}
        </div>
      )}
      <div className="hz-artifact-body" ref={body}>
        {editing ? (
          <div className="flex h-full flex-col gap-2 p-3">
            <textarea
              className="hz-artifact-editor"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              aria-label={t.artifacts.editLabel}
              spellCheck={false}
            />
            {editError && <div className="text-[12px]" role="alert" style={{ color: "var(--hz-danger)" }}>{editError}</div>}
            <div className="flex justify-end gap-2">
              <Button size="sm" onClick={() => { setEditing(false); setEditBase(null); setEditError(null); }}>{t.cancel}</Button>
              <Button size="sm" variant="primary" loading={saving} disabled={draft === text} onClick={() => void save()}>
                {t.artifacts.saveVersion}
              </Button>
            </div>
          </div>
        ) : tab === "source" && textual(artifact) ? (
          <pre className="hz-artifact-source">{text ?? ""}</pre>
        ) : (
          preview
        )}
      </div>
      {version && (
        <div className="hz-artifact-foot">
          {t.artifacts.meta(version.ordinal, version.provenance, new Date(version.created_at * 1000))}
        </div>
      )}
    </aside>
  );
}
