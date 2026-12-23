/** Presentation of workflow values. Only published artifacts become actions. */
export type ResultArtifact = { url: string; title: string };
/** A run id people can scan: long generated ids keep their last 8 characters;
 *  short, readable ids (such as "mc-2026-09-01") stay whole. */
export const shortRunId = (id: string) => {
  const local = id.split("@")[0]!;
  return local.length > 20 ? local.slice(-8) : local;
};
export function resultValue(raw: string): unknown {
  try { return JSON.parse(raw); } catch { return raw; }
}
export function resultSummary(raw: string): string {
  const value = resultValue(raw);
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const row = value as Record<string, unknown>;
    for (const key of ["summary", "answer", "title", "message", "result", "status"])
      if (typeof row[key] === "string") return row[key] as string;
    // A few plain values read as labelled pairs ("checked: 12 · low: 3"), not bare numbers (F21).
    const pairs = Object.entries(row).filter(([, v]) => ["number", "boolean", "string"].includes(typeof v));
    if (pairs.length && pairs.length <= 3 && pairs.length === Object.keys(row).length)
      return pairs.map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`).join(" · ");
    // More than that: the first plain values, then how many more; the run page has them all.
    const shown = pairs.slice(0, 2).map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`);
    const more = Object.keys(row).length - shown.length;
    if (shown.length) return `${shown.join(" · ")}${more ? ` · ${more} more` : ""}`;
    return "Open the run for the result";
  }
  if (Array.isArray(value)) return `${value.length} ${value.length === 1 ? "item" : "items"}`;
  if (typeof value === "number" || typeof value === "boolean") return `Returned ${value}`;
  return typeof value === "string" ? value : JSON.stringify(value);
}
export function resultArtifacts(raw: string): ResultArtifact[] {
  const found = new Map<string, ResultArtifact>();
  function visit(value: unknown, depth: number) {
    if (!value || typeof value !== "object" || depth > 8) return;
    if (!Array.isArray(value)) {
      const row = value as Record<string, unknown>;
      if (typeof row.id === "string" && /^a[A-Za-z0-9_-]{16,40}$/.test(row.id) && typeof row.url === "string") {
        try {
          const url = new URL(row.url, "https://hubzoid.invalid");
          // Rebuild the canonical local viewer path. A returned URL never sends
          // the user to an external site or changes artifact access.
          if (["https:", "http:"].includes(url.protocol) && url.pathname === `/portal/artifacts/${row.id}`) {
            const path = url.pathname;
            found.set(path, { url: path, title: String(row.title || row.filename || "Report") });
          }
        } catch { /* Not an artifact address. */ }
      }
    }
    for (const child of Object.values(value)) visit(child, depth + 1);
  }
  visit(resultValue(raw), 0);
  return [...found.values()];
}
const quote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;
export function workflowCommand(action: "run" | "cancel", target: string, hubPath: string): string {
  return `hubzoid schedule ${action} ${quote(hubPath)} ${quote(target)}`;
}
export function createWorkflowCommand(hubPath: string): string {
  return `hubzoid new workflow my-workflow ${quote(hubPath)}`;
}
