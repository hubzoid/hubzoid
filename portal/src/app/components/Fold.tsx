// A section that starts closed: a quiet heading row that opens it in place.
import { useId, useState, type ReactNode } from "react";
import { ChevronDown } from "lucide-react";
import { cx } from "./ui";

export function Fold({ title, children, defaultOpen = false, testid, meta }: { title: string; children: ReactNode; defaultOpen?: boolean; testid?: string; meta?: ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  const id = useId();
  return (
    <section className="hz-fold" data-testid={testid} data-open={open}>
      <button type="button" className="hz-fold-head" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)} data-testid={testid ? `${testid}-toggle` : undefined}>
        <span className="text-ink">{title}</span>
        {meta && <span className="text-mute">{meta}</span>}
        <ChevronDown size={14} aria-hidden className={cx("ml-auto text-mute transition-transform", open && "rotate-180")} />
      </button>
      <div id={id} hidden={!open} className="hz-fold-body">
        {open && children}
      </div>
    </section>
  );
}
