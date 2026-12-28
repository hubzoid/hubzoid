// Pure rules of the chat runtime (runtime.ts), kept free of imports so the
// portal contract test can load them directly.

/** The ExternalStoreAdapter fields Hubzoid binds (checked against the pin). */
export const ADAPTER_FIELDS = [
  "messageRepository",
  "isRunning",
  "isLoading",
  "isDisabled",
  "isSendDisabled",
  "onNew",
  "queue",
  "onEdit",
  "onReload",
  "onResume",
  "onCancel",
  "onDelete",
  "unstable_onBranchChange",
  "setMessages",
  "onRefetchThread",
  "adapters",
] as const;

/** Fields deliberately left out: tools run and settle on the server, and
 *  import/export use the server graph codec. */
export const UNBOUND_FIELDS = ["onAddToolResult", "onResumeToolCall", "onImport", "onExportExternalState", "onLoadExternalState"] as const;

/** The queue lane comes from the message's explicit flag, never from which
 *  runtime method was called: typing during a run queues in order. */
export function laneFor(message: { steer?: boolean | undefined }): "queue" | "steer" {
  return message.steer === true ? "steer" : "queue";
}

/** A delete goes ahead only with the preview the person confirmed. */
export function deleteGate<T>(confirmed: Map<string, T>, messageId: string): T {
  const preview = confirmed.get(messageId);
  if (!preview) throw new Error("Confirm the deletion preview first.");
  confirmed.delete(messageId);
  return preview;
}

/** The composer keeps unsent text per page in this tab (Thread.tsx), keyed
 *  `hz.draft:<person>:<path>`. A conversation started on a new-chat page
 *  records that page's draft key (`hz.draft-origin:<id>`, ChatPage.tsx). Once
 *  the server accepts a message there, that draft and the conversation's own
 *  draft (same person) are forgotten when they hold the sent text, and the
 *  record is consumed. Every other draft stays (other pages, other people in
 *  this tab), and a refused send keeps its draft. A conversation without a
 *  record is left to the composer's own clean-up. */
export function forgetSentDrafts(
  storage: Pick<Storage, "getItem" | "removeItem"> & { [key: string]: unknown },
  text: string,
  conversationId: string,
): void {
  const originKey = `hz.draft-origin:${conversationId}`;
  const origin = storage.getItem(originKey);
  if (origin === null || !origin.startsWith("hz.draft:")) return;
  storage.removeItem(originKey);
  const sent = text.trim();
  if (!sent) return;
  const person = origin.slice(0, origin.indexOf(":", "hz.draft:".length) + 1); // "hz.draft:<person>:"
  const own = `${person}/c/${encodeURIComponent(conversationId)}`;
  for (const key of Object.keys(storage)) {
    const mine = key === origin || key === own || key.startsWith(own + "?");
    if (mine && storage.getItem(key)?.trim() === sent) storage.removeItem(key);
  }
}

/** Runs sends one at a time, in the order they were made. A refused send
 *  doesn't hold up the next, and its caller still sees the error. */
export function sendQueue(): <T>(task: () => Promise<T>) => Promise<T> {
  let chain: Promise<unknown> = Promise.resolve();
  return <T>(task: () => Promise<T>) => {
    const run = chain.then(task);
    chain = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  };
}

/** Waits for a send still on its way (Stop pressed right after Send), but no
 *  longer than `ms`: a request that never answers can't hold Stop forever. */
export function settleWithin(
  pending: Promise<unknown>,
  ms: number,
  sleep: (ms: number) => Promise<unknown> = (n) => new Promise((r) => setTimeout(r, n)),
): Promise<void> {
  return Promise.race([pending.then(() => undefined, () => undefined), sleep(ms).then(() => undefined)]);
}

/** How long to wait before each new try of a send that got no answer. */
export const RESEND_WAITS_MS: readonly number[] = [1_000, 3_000, 6_000];

/** No answer from the agent yet: the connection broke (status 0), the front
 *  door had nobody to hand the request to (a 502, 503 or 504 that is not the
 *  agent's own error, which always carries a code of its own), or the first
 *  try with this key is still being handled. */
export function noAnswer(error: unknown): boolean {
  const e = error as { status?: unknown; code?: unknown } | null;
  if (!e || typeof e.status !== "number") return false;
  if (e.status === 0) return true;
  if (e.status === 409 && e.code === "request_in_progress") return true;
  return (e.status === 502 || e.status === 503 || e.status === 504) && e.code === "server_error";
}

/** Sends with one Idempotency-Key, and sends again with the same key while
 *  there is no answer (an edge restarting, a dropped connection), about 10 s
 *  in all. The server keeps one copy whichever try arrived, so a message is
 *  never posted twice. Any answer, or an abort, ends it, and so does
 *  `stopped()` turning true (Stop pressed): no new try starts after that. */
export async function sendWithKey<T>(
  send: (key: string) => Promise<T>,
  key: string,
  waits: readonly number[] = RESEND_WAITS_MS,
  sleep: (ms: number) => Promise<unknown> = (n) => new Promise((r) => setTimeout(r, n)),
  stopped: () => boolean = () => false,
): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await send(key);
    } catch (error) {
      if (attempt >= waits.length || !noAnswer(error) || stopped()) throw error;
      await sleep(waits[attempt]);
      if (stopped()) throw error;
    }
  }
}

/** The reply running on one branch. A Stop pressed for a send stops the reply
 *  that send started on its own branch, even when another branch, with a
 *  reply of its own, is on screen by the time the send is accepted. */
export function runningOn<R extends { branch_id: string; status: string }>(
  runs: readonly R[],
  branchId: string,
  running: ReadonlySet<string>,
): R | null {
  return runs.find((r) => running.has(r.status) && r.branch_id === branchId) ?? null;
}

/** The run a queue request started, from its answer (`run_id` when it was
 *  sent at once), while it still runs. A message that was queued instead
 *  started nothing, and a run that has ended is not replaced by the next. */
export function startedRun<R extends { id: string; status: string }>(
  runs: readonly R[],
  answer: unknown,
  running: ReadonlySet<string>,
): R | null {
  const id = (answer as { run_id?: unknown } | null)?.run_id;
  if (typeof id !== "string") return null;
  return runs.find((r) => r.id === id && running.has(r.status)) ?? null;
}
