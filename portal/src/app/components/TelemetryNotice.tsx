// Hubzoid's own anonymous usage counts (docs/telemetry.md): a one-time
// notice for the people who run this deployment, while the counts are on.
// The server decides who sees it; teammates who only chat never do.
import { useEffect, useState } from "react";
import { BarChart3, X } from "lucide-react";
import { get, post } from "../lib/api";

type Notice = { show: boolean; text?: string; turn_off?: string; docs?: string };

export function TelemetryNotice() {
  const [notice, setNotice] = useState<Notice | null>(null);
  useEffect(() => {
    let live = true;
    get<Notice>("/api/telemetry/notice")
      .then((n) => live && setNotice(n))
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);
  if (!notice?.show) return null;
  const dismiss = () => {
    setNotice(null);
    void post("/api/telemetry/notice/dismiss", {}).catch(() => undefined);
  };
  return (
    <div role="status" data-testid="telemetry-notice" className="flex items-start gap-2 border-b border-line bg-info-soft px-4 py-2 text-[13px] text-body">
      <BarChart3 size={15} aria-hidden className="mt-0.5 flex-none text-info" />
      <p className="m-0 flex-1">
        {notice.text} {notice.turn_off}{" "}
        {notice.docs && (
          <a href={notice.docs} target="_blank" rel="noreferrer" className="underline">
            See exactly what is sent
          </a>
        )}
      </p>
      <button type="button" onClick={dismiss} aria-label="Dismiss" className="hz-icon-btn !h-7 !w-7 flex-none">
        <X size={14} aria-hidden />
      </button>
    </div>
  );
}
