// One chat on screen: the conversation it writes to, the agent it talks to, and
// the three assistant-ui adapters that connect it to Hubzoid:
//   chat model  POST ${api_base}/api/chat, streamed (contract 6.2, 6.3)
//   history     the stored tree, loaded before the runtime mounts
//   attachments uploaded at once to POST ${api_base}/api/chat/files (no conversation
//               needed); the message names the returned file_id and the server
//               attaches the file when it saves the message
import type {
  AttachmentAdapter,
  ChatModelAdapter,
  ChatModelRunOptions,
  ChatModelRunResult,
  ExportedMessageRepository,
  PendingAttachment,
  ThreadHistoryAdapter,
  ThreadMessage,
} from "@assistant-ui/react";
import { t } from "../i18n/en";
import { ApiError, errorFrom, get, hubUrl, enc, patch, post, isAbort, zoneHeader } from "../lib/api";
import { describeError } from "../lib/errors";
import { sendWithKey } from "./runtime-rules";
import { formatBytes } from "../lib/format";
import { hasAnswerText, markAnswered } from "../lib/star";
import { IdMap, newConversationId, randomId } from "../lib/ids";
import type { Agent, Conversation, FileRef, RunStatus } from "../lib/types";
import { attachmentFromFile, fileRefOf, toThreadMessage } from "./convert";
import { MessageAccumulator, readEventStream } from "./stream";

export const MAX_UPLOAD_BYTES = 25 * 1024 * 1024;
const RUN_IN_PROGRESS_RETRIES = 4;
const RUN_IN_PROGRESS_WAIT_MS = 900;
export const MAX_FILES_PER_MESSAGE = 10;
const POLL_MS = 1500;

export type SessionEvents = {
  /** A new conversation now exists on the server (first message or upload). */
  onConversationCreated: (conversation: Conversation) => void;
  /** The server named the conversation (data-title). */
  onTitle: (conversationId: string, title: string) => void;
  /** A run ended; lists should refresh their order. */
  onRunSettled: (conversationId: string) => void;
  /** 401 in the middle of a run. */
  onUnauthorized: () => void;
};

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
      },
      { once: true },
    );
  });

/** Poll GET /api/runs/{id} until the run leaves `running`. Yields each status. */
export async function* pollRun(apiBase: string, messageId: string, signal: AbortSignal): AsyncGenerator<RunStatus> {
  let failures = 0;
  while (!signal.aborted) {
    try {
      const status = await get<RunStatus>(hubUrl(apiBase, `/api/runs/${enc(messageId)}`), { signal });
      failures = 0;
      yield status;
      if (status && status.status && status.status !== "running") return;
    } catch (error) {
      if (isAbort(error) || signal.aborted) return;
      if (error instanceof ApiError && (error.status === 404 || error.status === 403 || error.status === 401)) {
        yield { status: "error" };
        return;
      }
      failures++;
      if (failures > 20) {
        yield { status: "error" };
        return;
      }
    }
    try {
      await sleep(POLL_MS, signal);
    } catch {
      return;
    }
  }
}

/** Ask the server to stop a run. A run that hasn't registered yet gets a retry. */
export async function cancelRun(apiBase: string, messageId: string) {
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      await post(hubUrl(apiBase, `/api/runs/${enc(messageId)}/cancel`), undefined, { quiet401: true });
      return;
    } catch (error) {
      if (!(error instanceof ApiError) || (error.status !== 404 && error.status !== 409)) return;
      await sleep(700);
    }
  }
}

const errorStatus = (message: string) =>
  ({ type: "incomplete", reason: "error", error: message }) as const satisfies ChatModelRunResult["status"];

/** Upload one file with progress (fetch has no upload progress). */
function upload(
  url: string,
  file: File,
  onProgress: (fraction: number) => void,
  signal?: AbortSignal,
): Promise<FileRef> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.withCredentials = true;
    xhr.setRequestHeader("accept", "application/json");
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) onProgress(event.loaded / event.total);
    };
    xhr.onload = () => {
      const response = new Response(xhr.responseText || null, {
        status: xhr.status,
        headers: { "content-type": xhr.getResponseHeader("content-type") || "application/json" },
      });
      if (xhr.status >= 200 && xhr.status < 300) {
        response
          .json()
          .then((data: FileRef) => resolve(data))
          .catch(() => reject(new ApiError(xhr.status, "bad_response", "")));
      } else errorFrom(response).then(reject, reject);
    };
    xhr.onerror = () => reject(new ApiError(0, "network", "network"));
    xhr.onabort = () => reject(new DOMException("Aborted", "AbortError"));
    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    const form = new FormData();
    form.append("file", file, file.name);
    xhr.send(form);
  });
}

export class ChatSession {
  conversationId: string | null;
  agent: Agent;
  readonly ids = new IdMap();
  events: SessionEvents;
  /** How many files the composer holds now (set by the thread view). */
  countAttachments: () => number = () => 0;
  /** The deployment's attachment limit (``/api/chat/capabilities``), 25 MiB until known. */
  maxUploadBytes = MAX_UPLOAD_BYTES;
  /** Files accepted by add() that the composer doesn't list yet. */
  private reservedAttachments = 0;
  private creating: Promise<string> | null = null;
  private proposedId: string | null = null;
  private preloaded: (ExportedMessageRepository & { runningIds?: string[] }) | null;

  constructor(options: {
    conversationId: string | null;
    agent: Agent;
    events: SessionEvents;
    repository?: (ExportedMessageRepository & { runningIds?: string[] }) | null;
  }) {
    this.conversationId = options.conversationId;
    this.agent = options.agent;
    this.events = options.events;
    this.preloaded = options.repository ?? null;
    for (const item of this.preloaded?.messages ?? []) this.ids.markPersisted(item.message.id);
  }

  get apiBase(): string {
    return this.agent.api_base || "";
  }

  get convertContext() {
    return { conversationId: this.conversationId ?? "", apiBase: this.apiBase };
  }

  /** A first message is creating the conversation (and may be sent again):
   *  its agent can't change now. */
  get creatingConversation(): boolean {
    return this.creating !== null && !this.conversationId;
  }

  /** The conversation to write to, created on first use. */
  ensureConversation(): Promise<string> {
    if (this.conversationId) return Promise.resolve(this.conversationId);
    if (!this.creating) {
      // The id is proposed here and kept until the conversation exists: the
      // server answers a second create with the same id with the first one,
      // so a try that got no answer (an edge restarting) is sent again, and a
      // later try never makes a second conversation.
      // The agent and address are read once, for every try: picking another
      // agent while a try waits to go again never moves this message there.
      const proposed = (this.proposedId ??= newConversationId());
      const agent = { ...this.agent };
      const url = hubUrl(this.apiBase, "/api/conversations");
      this.creating = sendWithKey((key) => post<{ conversation?: Conversation }>(
        url,
        { agent: agent.id, id: proposed },
        { headers: { "Idempotency-Key": key } },
      ), randomId("k_", 24))
        .then((data) => {
          const conversation: Conversation = {
            id: proposed,
            agent: agent.id,
            hub: agent.hub,
            api_base: agent.api_base,
            title: null,
            archived: false,
            created_at: Date.now() / 1000,
            updated_at: Date.now() / 1000,
            ...(data?.conversation ?? {}),
          };
          this.conversationId = conversation.id || proposed;
          this.proposedId = null;
          this.events.onConversationCreated({ ...conversation, id: this.conversationId });
          return this.conversationId;
        })
        .catch((error) => {
          this.creating = null;
          throw error;
        });
    }
    return this.creating;
  }

  /** PATCH head_id so a reload opens the branch the person is looking at. */
  saveHead(localId: string | undefined) {
    if (!localId || !this.conversationId) return;
    const head = this.ids.toServer(localId);
    if (!this.ids.isPersisted(head)) return;
    patch(`/api/conversations/${enc(this.conversationId)}`, { head_id: head }, { quiet401: true }).catch(() => {
      /* the branch still shows; only the remembered head is stale */
    });
  }

  historyAdapter(): ThreadHistoryAdapter {
    return {
      load: async () => {
        const repo = this.preloaded ?? { messages: [] };
        return { headId: repo.headId ?? null, messages: repo.messages };
      },
      // The server stores every message itself as part of POST /api/chat.
      append: async () => {},
    };
  }

  chatModelAdapter(): ChatModelAdapter {
    return { run: (options: ChatModelRunOptions) => this.run(options) };
  }

  private userContent(message: ThreadMessage) {
    const content: Record<string, unknown>[] = [];
    const text = message.content
      .filter((p) => p.type === "text")
      .map((p) => (p as { text: string }).text)
      .join("\n\n");
    if (text) content.push({ type: "text", text });
    const attachments = message.role === "user" ? message.attachments : [];
    for (const attachment of attachments ?? []) {
      const ref = fileRefOf(attachment);
      if (ref)
        content.push({ type: "file", file_id: ref.file_id, name: ref.name, mime: ref.mime, size: ref.size });
    }
    return content;
  }

  /**
   * The parent for a new message: the newest reply before it that the server
   * stored. The server only accepts a new message after an assistant message
   * (or none, for the first); a reply that failed before the server saw it
   * exists only on this page and is skipped.
   */
  private parentFor(messages: readonly ThreadMessage[]): string | null {
    for (let i = messages.length - 2; i >= 0; i--) {
      const message = messages[i];
      if (message.role !== "assistant") continue;
      const id = this.ids.toServer(message.id);
      if (this.ids.isPersisted(id)) return id;
    }
    return null;
  }

  private async *run(options: ChatModelRunOptions): AsyncGenerator<ChatModelRunResult, void> {
    const { messages, abortSignal } = options;
    const user = messages.at(-1);
    if (!user || user.role !== "user") {
      yield { status: errorStatus(t.chat.runError) };
      return;
    }
    let conversationId: string;
    try {
      conversationId = await this.ensureConversation();
    } catch (error) {
      if (abortSignal.aborted) return;
      yield { status: errorStatus(describeError(error, t.chat.runError)) };
      return;
    }

    const localReplyId = options.unstable_assistantMessageId ?? randomId("local_", 8);
    const userId = this.ids.toServer(user.id);
    const replyId = this.ids.toServer(localReplyId);
    // A stored user message is a regeneration: the reply goes under it.
    const regenerate = this.ids.isPersisted(userId);
    const body = {
      conversation_id: conversationId,
      agent: this.agent.id,
      parent_id: regenerate ? userId : this.parentFor(messages),
      ...(regenerate ? {} : { message: { id: userId, content: this.userContent(user) } }),
      assistant_message_id: replyId,
    };

    // Stop (not a page change) also stops the run on the server: closing the
    // stream alone never does, by design.
    const onAbort = () => {
      const reason = abortSignal.reason as { detach?: boolean } | undefined;
      if (reason && reason.detach === true) return;
      void cancelRun(this.apiBase, this.ids.toServer(localReplyId));
    };
    abortSignal.addEventListener("abort", onAbort, { once: true });

    const acc = new MessageAccumulator();
    let announcedTitle: string | null = null;
    let settled = false; // the server confirmed the run started
    try {
      let response: Response | null = null;
      let failure: ApiError | null = null;
      for (let attempt = 0; attempt <= RUN_IN_PROGRESS_RETRIES; attempt++) {
        try {
          response = await fetch(hubUrl(this.apiBase, "/api/chat"), {
            method: "POST",
            credentials: "same-origin",
            headers: { "content-type": "application/json", accept: "text/event-stream", ...zoneHeader },
            body: JSON.stringify(body),
            signal: abortSignal,
          });
        } catch (error) {
          if (abortSignal.aborted || isAbort(error)) return;
          yield { status: errorStatus(t.errors.network) };
          return;
        }
        if (response.ok && response.body) break;
        failure = await errorFrom(response);
        response = null;
        // One reply per conversation at a time: a reply that was just stopped
        // (or is running in another tab) may still be finishing. Wait briefly.
        if (failure.code !== "run_in_progress" || attempt === RUN_IN_PROGRESS_RETRIES) break;
        try {
          await sleep(RUN_IN_PROGRESS_WAIT_MS, abortSignal);
        } catch {
          return;
        }
      }
      if (!response || !response.body) {
        if (failure?.status === 401) this.events.onUnauthorized();
        yield {
          status: errorStatus(
            failure?.code === "run_in_progress" ? t.chat.runInProgress : describeError(failure, t.chat.runError),
          ),
        };
        return;
      }

      let streamBroke = false;
      try {
        for await (const batch of readEventStream(response.body)) {
          let changed = false;
          for (const chunk of batch) changed = acc.apply(chunk) || changed;
          if (acc.started && !settled) {
            settled = true;
            this.ids.markPersisted(userId);
            if (acc.messageId && acc.messageId !== replyId) this.ids.bind(localReplyId, acc.messageId);
            this.ids.markPersisted(acc.messageId || replyId);
          }
          if (acc.title && acc.title !== announcedTitle) {
            announcedTitle = acc.title;
            this.events.onTitle(conversationId, acc.title);
          }
          if (changed) yield { content: acc.snapshot() };
        }
      } catch (error) {
        if (abortSignal.aborted || isAbort(error)) return;
        streamBroke = true;
      }

      if (!acc.finish && !acc.error) {
        // The connection closed before the end. The run keeps going on the
        // server, so follow it there instead of reporting a failure.
        if (streamBroke || acc.started) {
          yield* this.follow(this.ids.toServer(localReplyId), userId, abortSignal, acc);
          return;
        }
        yield { status: errorStatus(t.chat.runError) };
        return;
      }
      if (acc.error || acc.finish === "error") {
        yield {
          content: acc.snapshot(),
          status: errorStatus(acc.error && acc.error !== "error" ? acc.error : t.chat.runError),
        };
      } else if (acc.finish === "cancelled") {
        yield { content: acc.snapshot(), status: { type: "incomplete", reason: "cancelled" } };
      } else {
        const content = acc.snapshot();
        if (hasAnswerText(content)) markAnswered();
        yield { content, status: { type: "complete", reason: "stop" } };
      }
    } finally {
      // The thread view saves the branch on screen when the run ends (the
      // person may have switched branches meanwhile); a page that is going
      // away (a detach) leaves the server's own head alone.
      abortSignal.removeEventListener("abort", onAbort);
      if (this.conversationId) this.events.onRunSettled(this.conversationId);
    }
  }

  /** Follow a run on the server after the stream dropped. */
  private async *follow(
    replyId: string,
    userId: string,
    signal: AbortSignal,
    acc: MessageAccumulator,
  ): AsyncGenerator<ChatModelRunResult, void> {
    for await (const status of pollRun(this.apiBase, replyId, signal)) {
      if (status.message) {
        // The server has the exchange even if the stream broke before "start".
        this.ids.markPersisted(userId);
        this.ids.markPersisted(replyId);
      }
      const message = status.message ? toThreadMessage(status.message, this.convertContext) : null;
      const content = message && message.role === "assistant" ? message.content : acc.snapshot();
      if (status.status === "running") {
        yield { content };
        continue;
      }
      if (status.status === "cancelled") yield { content, status: { type: "incomplete", reason: "cancelled" } };
      else if (status.status === "error")
        yield {
          content,
          status: errorStatus(
            (message?.role === "assistant" && message.status.type === "incomplete" && typeof message.status.error === "string" && message.status.error) ||
              t.chat.runError,
          ),
        };
      else {
        if (hasAnswerText(content)) markAnswered();
        yield { content, status: { type: "complete", reason: "stop" } };
      }
      return;
    }
  }

  attachmentAdapter(): AttachmentAdapter {
    const uploads = new Map<string, FileRef & { previewUrl?: string }>();
    return {
      accept: "*",
      add: (state: { file: File }) => this.addAttachment(state.file, uploads),
      send: async (attachment: PendingAttachment) => {
        const ref = uploads.get(attachment.id) ?? fileRefOf(attachment);
        if (!ref) throw new Error(t.chat.uploadFailed(attachment.name));
        return { ...attachmentFromFile(ref, ref.previewUrl), id: attachment.id };
      },
      remove: async (attachment) => {
        const ref = uploads.get(attachment.id);
        if (ref?.previewUrl) URL.revokeObjectURL(ref.previewUrl);
        uploads.delete(attachment.id);
      },
    };
  }

  private async *addAttachment(
    file: File,
    uploads: Map<string, FileRef & { previewUrl?: string }>,
  ): AsyncGenerator<PendingAttachment, void> {
    if (file.size > this.maxUploadBytes) throw new Error(t.chat.tooLarge(file.name, formatBytes(this.maxUploadBytes)));
    // Files picked together arrive here before any of them reaches the
    // composer, so count the ones already accepted but not yet listed too.
    if (this.countAttachments() + this.reservedAttachments >= MAX_FILES_PER_MESSAGE)
      throw new Error(t.chat.tooMany(MAX_FILES_PER_MESSAGE));
    this.reservedAttachments++;
    let reserved = true;
    const release = () => {
      if (reserved) {
        reserved = false;
        this.reservedAttachments--;
      }
    };
    try {
      yield* this.uploadAttachment(file, uploads, release);
    } finally {
      release();
    }
  }

  private async *uploadAttachment(
    file: File,
    uploads: Map<string, FileRef & { previewUrl?: string }>,
    release: () => void,
  ): AsyncGenerator<PendingAttachment, void> {
    const isImage = file.type.startsWith("image/");
    const base = {
      id: randomId("a_", 12),
      type: isImage ? "image" : "file",
      name: file.name,
      contentType: file.type || "application/octet-stream",
      file,
    } as const;
    yield { ...base, status: { type: "running", reason: "uploading", progress: 0 } };
    // The composer lists it now; it counts there from here on.
    release();

    // Progress callbacks arrive outside the generator; queue them.
    let progress = 0;
    let wake: (() => void) | null = null;
    let result: FileRef | null = null;
    let failure: unknown = null;
    const done = upload(
      hubUrl(this.apiBase, "/api/chat/files"),
      file,
      (fraction) => {
        progress = fraction;
        wake?.();
      },
    ).then(
      (ref) => {
        result = ref;
        wake?.();
      },
      (error) => {
        failure = error;
        wake?.();
      },
    );
    let shown = -1;
    while (!result && !failure) {
      await new Promise<void>((resolve) => {
        wake = resolve;
      });
      wake = null;
      const pct = Math.min(99, Math.round(progress * 100));
      if (!result && !failure && pct !== shown) {
        shown = pct;
        yield { ...base, status: { type: "running", reason: "uploading", progress: pct / 100 } };
      }
    }
    await done;
    if (failure || !result) {
      if (failure instanceof ApiError && failure.status === 401) this.events.onUnauthorized();
      throw new Error(
        failure instanceof ApiError && failure.status === 413
          ? t.chat.tooLarge(file.name, formatBytes(this.maxUploadBytes))
          : describeError(failure, t.chat.uploadFailed(file.name)),
      );
    }
    const uploaded = result as FileRef;
    const ref: FileRef & { previewUrl?: string } = {
      file_id: uploaded.file_id,
      name: uploaded.name || file.name,
      mime: uploaded.mime || file.type,
      size: typeof uploaded.size === "number" ? uploaded.size : file.size,
      kind: uploaded.kind || (isImage ? "image" : "file"),
      previewUrl: isImage ? URL.createObjectURL(file) : undefined,
    };
    uploads.set(base.id, ref);
    yield { ...base, status: { type: "requires-action", reason: "composer-send" } };
  }
}
