// "Based on" under an answer: the notes and skills the run read, whether each
// changed since, and how many learnings applied. "Report as wrong" on one file
// records a correction tied to that passage.
import { useState } from "react";
import { useAuiState } from "@assistant-ui/react";
import { BookOpenCheck } from "lucide-react";
import { ApiError, enc, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { fileName } from "./LearningChange";
import { IconButton, Modal } from "../components/ui";
import { toast } from "../components/toast";
import { useFeed } from "./feed-context";

const G = t.signals;
type Item = { path: string; learnings: number[]; changed_since: boolean | null };

export function BasedOnAction() {
  const id = useAuiState((s) => s.message.id);
  const apiBase = useFeed()?.apiBase ?? "";
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Item[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState<Set<string>>(new Set());
  const show = () => {
    setOpen(true);
    setItems(null);
    setError(null);
    get<{ based_on: Item[] }>(hubUrl(apiBase, `/api/messages/${enc(id)}/based-on`), { quiet401: true })
      .then((r) => setItems(r.based_on))
      .catch((e) => setError(e instanceof ApiError && e.hasServerMessage ? e.message : t.learning.loadFailed));
  };
  const wrong = async (path: string) => {
    try {
      const out = await post<{ recorded: boolean; message?: string }>(hubUrl(apiBase, `/api/messages/${enc(id)}/wrong`), { path });
      toast(out.recorded ? G.wrongSent : out.message ?? G.wrongSent);
      setSent((s) => new Set(s).add(path));
    } catch (e) {
      toast(e instanceof ApiError && e.hasServerMessage ? e.message : t.learning.unknownOutcome);
    }
  };
  return (
    <>
      <IconButton label={G.basedOn} onClick={show} data-testid="based-on">
        <BookOpenCheck size={15} aria-hidden />
      </IconButton>
      <Modal open={open} onOpenChange={setOpen} title={G.basedOn} description={G.basedOnNote}>
        <div data-testid="based-on-list">
          {error && <p className="m-0 text-[13px] text-danger">{error}</p>}
          {!items && !error && <p className="m-0 text-mute">{t.loading}</p>}
          {items && items.length === 0 && <p className="m-0 text-[13px] text-mute">{G.basedOnEmpty}</p>}
          {items && items.length > 0 && (
            <ul className="m-0 flex list-none flex-col divide-y divide-line-soft p-0">
              {items.map((it) => (
                <li key={it.path} className="flex items-start justify-between gap-3 py-2" data-testid="based-on-item">
                  <div className="min-w-0">
                    <div className="truncate text-[13px] text-ink">{fileName(it.path)}</div>
                    <div className="truncate font-mono text-[11.5px] text-mute">{it.path}</div>
                    {(it.changed_since || it.learnings.length > 0) && (
                      <div className="text-[12px] text-mute">
                        {it.changed_since ? G.changedSince : null}
                        {it.changed_since && it.learnings.length > 0 ? " · " : null}
                        {it.learnings.length > 0 ? G.learningsApplied(it.learnings.length) : null}
                      </div>
                    )}
                  </div>
                  {sent.has(it.path) ? (
                    <span className="flex-none px-2 text-[0.8571rem] text-secondary" role="status" data-testid="based-on-wrong">
                      {G.reported}
                    </span>
                  ) : (
                    <button type="button" className="hz-correction-remove flex-none" onClick={() => wrong(it.path)} data-testid="based-on-wrong">
                      {G.wrong}
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      </Modal>
    </>
  );
}
