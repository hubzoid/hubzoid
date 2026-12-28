// Chat sends that wait (an edge restarting, a slow answer):
// - Stop after a slow send stops the reply that send started, on its own
//   branch, never the reply of another branch the person switched to meanwhile;
// - a new chat's first message that is sent again still goes to the agent it
//   was sent to, and the agent can't be changed while it waits.
//   node tests/app-chat-sends.mjs
import assert from "node:assert/strict";
import { createServer } from "vite";

const vite = await createServer({ configFile: false, root: new URL("..", import.meta.url).pathname,
  server: { middlewareMode: true, hmr: false }, appType: "custom", logLevel: "silent" });
try {
  const { ConversationFeed } = await vite.ssrLoadModule("/src/app/chat/runtime.ts");
  const RUN = (id, branch, message) => ({ id, branch_id: branch, message_id: message, actor_id: "u1", status: "streaming" });
  const branches = [
    { id: "b_a", writer_actor_id: "u1", base_message_id: null, head_id: "m_a", revision: 1, queue_paused: false, queue_revision: 1 },
    { id: "b_b", writer_actor_id: "u1", base_message_id: null, head_id: "m_b", revision: 1, queue_paused: false, queue_revision: 1 },
  ];
  // b_b already has a reply running; the person sends on b_a.
  let runs = [RUN("r_b", "b_b", "m_b")];
  let view = { branch_id: "b_a", view_head_id: "m_a", revision: 1 };
  const snap = () => ({ conversation: { id: "c1", graph_revision: 1 }, branches, runs: [...runs], queue: [],
                        messages: [], view: { ...view }, cursor: 0 });
  const cancelled = [];
  let acceptQueue;
  let sameBranchNext = false;
  globalThis.window = { location: { origin: "http://x" }, addEventListener() {}, removeEventListener() {} };
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {}, key: () => null, length: 0 };
  globalThis.EventSource = class { constructor() {} close() {} addEventListener() {} };
  globalThis.fetch = async (url, init = {}) => {
    const path = new URL(url, "http://x").pathname;
    const ok = (body) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    if (path.endsWith("/queue") && init.method === "POST") {
      await new Promise((r) => (acceptQueue = r));            // a slow send
      runs = [...runs, RUN("r_a", "b_a", "m_a2")];              // accepted: it starts a reply on b_a
      if (sameBranchNext) runs = [...runs.filter((r) => r.id !== "r_a"), RUN("r_next", "b_a", "m_a3")];
      return ok({ dispatched: true, run_id: "r_a" });
    }
    if (path.match(/\/api\/runs\/([^/]+)\/cancel$/)) {
      cancelled.push(path.match(/\/api\/runs\/([^/]+)\/cancel$/)[1]);
      return ok({ ok: true });
    }
    if (path.endsWith("/view")) return ok({});
    if (path.endsWith("/api/conversations/c1")) return ok(snap());
    return ok(snap());
  };
  const feed = new ConversationFeed("c1", "/b/sales", "u1", snap());
  feed.load = async function () { this.snapshot = { ...snap(), view: this.snapshot.view }; };
  const sending = feed.submit([{ type: "text", text: "hi" }], "hi");
  await new Promise((r) => setTimeout(r, 20));
  const stopping = feed.cancel();                              // Stop right after Send, send still on its way
  await new Promise((r) => setTimeout(r, 20));
  await feed.setView("m_b");                                   // switch to the branch that is replying
  view = { branch_id: "b_b", view_head_id: "m_b", revision: 2 };
  acceptQueue();
  await sending.catch(() => {});
  await stopping;
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(cancelled, ["r_a"], `Stop cancelled ${JSON.stringify(cancelled)}; only the sent message's reply (r_a) should stop`);
  console.log("ok: Stop after a slow send stops only that send's reply");

  // Same branch: the sent message's reply ended and the next queued message
  // started replying before the late answer came. Stop leaves that one alone.
  runs = []; view = { branch_id: "b_a", view_head_id: "m_a", revision: 3 }; cancelled.length = 0; sameBranchNext = true;
  const feed2 = new ConversationFeed("c1", "/b/sales", "u1", snap());
  feed2.load = async function () { this.snapshot = { ...snap(), view: this.snapshot.view }; };
  const sending2 = feed2.submit([{ type: "text", text: "hi" }], "hi");
  await new Promise((r) => setTimeout(r, 20));
  const stopping2 = feed2.cancel();
  await new Promise((r) => setTimeout(r, 20));
  acceptQueue();
  await sending2.catch(() => {});
  await stopping2;
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(cancelled, [], `Stop cancelled ${JSON.stringify(cancelled)}; the next message's reply must keep running`);
  console.log("ok: a reply that started after the stopped send keeps running");

  // -- the first message's agent ------------------------------------------------
  const { ChatSession } = await vite.ssrLoadModule("/src/app/chat/session.ts");
  const sales = { id: "sales", name: "Sales", hub: "sales", api_base: "/b/sales" };
  const finance = { id: "finance", name: "Finance", hub: "finance", api_base: "/b/finance" };
  const creates = [];
  let first = true;
  globalThis.fetch = async (url, init = {}) => {
    if (String(url).endsWith("/api/conversations") && init.method === "POST") {
      creates.push({ url: String(url), agent: JSON.parse(init.body).agent });
      if (first) { first = false; throw new TypeError("network"); }   // no answer: sent again in 1 s
      return new Response(JSON.stringify({ conversation: { id: JSON.parse(init.body).id } }), { status: 200 });
    }
    return new Response("{}", { status: 200 });
  };
  const session = new ChatSession({ conversationId: null, agent: sales, events: { onConversationCreated() {}, onUnauthorized() {} } });
  const creating = session.ensureConversation();
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(session.creatingConversation, true, "the agent can't be changed while the first message waits");
  session.agent = finance;                                     // what a picker change would do, were it allowed
  await creating;
  assert.equal(creates.length, 2);
  assert.deepEqual(creates.map((c) => [c.url.includes("/b/sales/"), c.agent]), [[true, "sales"], [true, "sales"]],
                   `the retry went to ${JSON.stringify(creates)}`);
  assert.equal(session.creatingConversation, false, "created");
  console.log("ok: a first message sent again goes to the agent it was sent to");
} finally {
  await vite.close();
}
