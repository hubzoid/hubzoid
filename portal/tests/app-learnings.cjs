// Learnings, Dreaming and Conversations with two agents, over a mocked API.
// A learning's number and a chat's id mean something only on their own agent,
// so a link must open on the agent it names, however slowly the agents load.
// Also: the Dreaming card never shows "none" for a run that didn't count, and
// an old approved edit of a stopped learning doesn't read as in use.
//
//   npm run test:app:learnings
const { chromium } = require("playwright");
const assert = require("assert");
const path = require("path");
const { spawn } = require("child_process");

const PORT = process.env.HZ_FIXTURE_PORT || "3479";
const BASE = `http://localhost:${PORT}`;
const now = Date.now() / 1000;
const json = (r, body, status = 200) => r.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

const learning = (hub, id, more = {}) => ({
  id, path: "knowledge/pricing.md", kind: "add", title: `${hub} learning ${id}`, label: `${hub} learning ${id}`, new_text: "Ask finance.",
  level: "knowledge", status: "approved", revision: 1, digest: "d", proposed_by: "ana@example.org", proposed_via: "app", source: "person",
  created_at: now - 9 * 86400, flags: [], decision: "approved", files: null, can_review: true, ...more,
});
const topic = { topic: "pricing", seen: 2, people: 2, need_seen: 3, need_people: 2, ready: false, chat: "c1" };
const run = (id, more) => ({
  id, state: "done", kind: "weekly", dry_run: false, chats_read: 4, model_calls: 1, requested_by: "hubzoid-dreaming",
  started_at: now - 3600 * id, finished_at: now - 3600 * id + 60, created_at: now - 3600 * id, ...more,
});
const summary = (more) => ({ result: "not enough evidence", proposed: [], questions: [], progress: [], new: { signals: 2, chats: 4 }, ...more });

async function open(browser, hash, { runs = [], items, inbox = [], delay = 0 } = {}) {
  const page = await browser.newPage();
  const asked = [];
  await page.route("**/api/agents", async (r) => {
    if (delay) await new Promise((done) => setTimeout(done, delay));
    await json(r, { agents: ["alpha", "beta"].map((id) => ({ id, hub: id, name: id, api_base: `/a/${id}` })), default_agent: "alpha" });
  });
  await page.route("**/a/*/api/**", (r) => {
    const [, , hub, ...rest] = new URL(r.request().url()).pathname.split("/");
    const p = `/${rest.join("/")}`;
    asked.push(`${hub} ${p}`);
    const list = items ?? [learning(hub, 5)];
    const one = p.match(/^\/api\/learnings\/(\d+)$/);
    if (one) return json(r, list.find((c) => c.id === Number(one[1])) ?? {}, 200);
    if (p === "/api/learning/settings") return json(r, { switches: [], can_change: true, publish: { on: false, waiting: 0 }, database: "", dreaming_nudge: null });
    if (p === "/api/learnings") return json(r, { items: list, can_review: true, can_suggest: true, on: true });
    if (p === "/api/learnings/inbox") return json(r, { items: inbox });
    const decided = p.match(/^\/api\/learnings\/(\d+)\/decision$/);
    if (decided) {
      const c = inbox.find((x) => x.id === Number(decided[1]));
      asked.push(JSON.stringify(r.request().postDataJSON()));
      inbox.splice(inbox.indexOf(c), 1);
      return json(r, { ...c, status: "rejected" });
    }
    if (p === "/api/dreaming/runs") return json(r, { runs });
    if (p === "/api/dreaming")
      return json(r, { on: true, schedule: "weekly", last_run: null, next_due: null, paused_until: null, nudge: null, waiting_proposals: 0, questions: [], limits: { min_incidents: 3, min_people: 2 } });
    if (p === "/api/review/notice") return json(r, { active: true, text: null, can_review: true, owner: true });
    if (p === "/api/review/conversations") return json(r, { chats: [], next_before: null });
    if (p === "/api/review/conversations/c1" && hub === "beta") return json(r, { id: "c1", title: "Beta chat", owner: "ana", messages: [], note: "" });
    return json(r, { detail: { code: "not_found", message: "That chat was not found." } }, 404);
  });
  await page.goto(`${BASE}/settings#/me/${hash}`);
  return { page, asked };
}

async function pick(page, name) {
  await page.getByRole("combobox").first().click();
  await page.getByRole("option", { name }).click();
}

const heading = (page) => page.getByTestId("learning-detail").locator("h3");
const text = async (page, id) => (await page.getByTestId(id).innerText()).replace(/\s+/g, " ").trim();

(async () => {
  const server = spawn("node", [path.join(__dirname, "app-fixture-server.cjs"), PORT], { env: { ...process.env, HZ_FIXTURE_MODE: "local" }, stdio: "ignore" });
  const browser = await chromium.launch();
  try {
    for (let i = 0; i < 50; i++) {
      if (await fetch(BASE).then(() => true, () => false)) break;
      await new Promise((done) => setTimeout(done, 100));
    }

    // A link opens on the agent it names (its API address from a chat), also when the agents load slowly.
    for (const delay of [0, 1200]) {
      const { page, asked } = await open(browser, "learnings?agent=%2Fa%2Fbeta&id=5", { delay });
      await heading(page).getByText("beta learning 5").waitFor();
      assert(asked.every((x) => x.startsWith("beta ")), `asked the wrong agent: ${asked}`);
      await page.close();
    }

    // Opening a learning keeps the agent in the address, and picking another agent closes it.
    {
      const { page, asked } = await open(browser, "learnings?agent=beta");
      await page.getByRole("button", { name: "beta learning 5" }).click();
      await heading(page).getByText("beta learning 5").waitFor();
      assert(/agent=beta&id=5/.test(page.url()), page.url());
      await page.reload();
      await heading(page).getByText("beta learning 5").waitFor();
      asked.length = 0;
      await pick(page, "alpha");
      await page.getByRole("button", { name: "alpha learning 5" }).waitFor();
      assert.equal(await page.getByTestId("learning-detail").count(), 0);
      assert(/agent=alpha/.test(page.url()) && !/id=/.test(page.url()), page.url());
      assert(!asked.includes("alpha /api/learnings/5"), "opened the other agent's learning with the same number");
      await page.close();
    }

    // An agent this person doesn't have: its learning isn't opened on another one.
    {
      const { page, asked } = await open(browser, "learnings?agent=gamma&id=5");
      await page.getByTestId("learning-list").waitFor();
      assert(!asked.some((x) => x.endsWith("/api/learnings/5")));
      await page.close();
    }

    // "Open the chat" on a topic reads the chat on the same agent. Picking another agent closes it.
    {
      const { page } = await open(browser, "learnings?agent=beta&tab=dreamingRuns", { runs: [run(1, { summary: summary({ topics: [topic] }) })] });
      await page.getByTestId("dreaming-run-open").click();
      await page.getByText("Open the chat").click();
      await page.getByTestId("review-chat").getByText("Beta chat").waitFor();
      await pick(page, "alpha");
      await page.getByText("No chats found.").waitFor();
      assert(!/id=/.test(page.url()), page.url());
      await page.close();
    }

    // The card's numbers come from the last run over the team's chats, and never read "0" for one that didn't count.
    const old = run(1, { summary: summary({ progress: ["pricing: seen twice", "refunds: seen once"] }) });
    const oneChat = run(1, { kind: "chat", scope: "own_chat", summary: summary({ topics: [] }) });
    const focus = run(2, { kind: "manual", focus: "refunds", summary: summary({ topics: [] }) });
    const team = run(3, { summary: summary({ topics: [topic, { ...topic, topic: "refunds" }] }) });
    for (const [runs, watching, near] of [[[old], "2", "–"], [[oneChat, focus, team], "2", "2"], [[], "0", "0"]]) {
      const { page } = await open(browser, "learnings?tab=dreamingRuns", { runs });
      const stats = await text(page, "dreaming-stats");
      assert(stats.includes(`${watching} Topics being watched`) && stats.includes(`${near} Close to a suggestion`), stats);
      assert.equal((await text(page, "dreaming-bar")).includes("Right now no topic"), false);
      await page.close();
    }

    // An approved edit of a learning that has stopped reads Stopped, not In use. A row shows its latest change.
    {
      const edit = learning("alpha", 7, { change: "edit", undoes: 6, target_status: "retired", mine: true });
      const edited = learning("alpha", 8, { decided_at: now - 8 * 86400, decided_by: "rev@example.org", updated_at: now, new_text: "**Ask** for `__AC__` and *0.8 * 5*\n- in *.csv files" });
      const { page } = await open(browser, "learnings?filter=all", { items: [edited, edit] });
      const rows = page.getByTestId("learning-row");
      await rows.first().waitFor();
      assert.deepEqual(await rows.evaluateAll((all) => all.map((x) => x.dataset.status)), ["approved", "retired"]);
      const row = await rows.first().innerText();
      assert(/today/i.test(row) && row.includes("Ask for __AC__ and 0.8 * 5 in *.csv files"), row);
      await page.close();
    }
    // What waits is in To review and nowhere else, marked by kind, with Review and Reject on each.
    {
      const waits = { status: "pending", decided_by: null, target_status: "approved" };
      const items = [
        learning("alpha", 9, { ...waits, target_status: null }), learning("alpha", 8, { ...waits, change: "edit", undoes: 6, why: "New rule" }),
        learning("alpha", 7, { ...waits, change: "retire", undoes: 6 }), learning("alpha", 6),
      ];
      const { page, asked } = await open(browser, "learnings?filter=all", { items, inbox: items.slice(0, 3).map((c) => ({ ...c, type: "learning" })) });
      await page.getByTestId("learning-row").first().waitFor();
      assert.equal(await page.getByTestId("learning-row").count(), 1);
      assert.equal(await page.getByTestId("learnings-filter-pending").count(), 0);
      assert(!/waiting/i.test(await page.getByTestId("learning-list").innerText()));
      await page.getByTestId("learnings-tab-inbox").click();
      const rows = page.getByTestId("inbox-row");
      await rows.first().waitFor();
      const badges = page.getByTestId("inbox-list").getByTestId("learning-change-tag");
      assert.deepEqual(await badges.allInnerTexts(), ["New learning", "Edit", "Stop using"]);
      assert.equal(new Set(await badges.evaluateAll((all) => all.map((x) => getComputedStyle(x).color))).size, 3);
      await rows.nth(1).getByTestId("inbox-reject").click();
      await page.getByTestId("learning-note").fill("Not yet");
      await page.getByTestId("learning-reject-confirm").click();
      await page.waitForFunction(() => document.querySelectorAll('[data-testid="inbox-row"]').length === 2);
      assert.deepEqual(JSON.parse(asked.find((a) => a.startsWith("{"))), { decision: "reject", revision: 1, digest: "d", note: "Not yet" });
      await rows.first().getByTestId("inbox-review").click();
      await page.getByTestId("learning-approve").waitFor();
      assert.match(await page.getByTestId("learning-back").innerText(), /To review/);
      await page.close();
    }
    // Someone who can't review finds what they asked for under Waiting.
    {
      const mine = learning("alpha", 8, { status: "pending", change: "edit", undoes: 6, mine: true, can_review: false });
      const { page } = await open(browser, "learnings?filter=pending", { items: [mine, learning("alpha", 6)] });
      await page.getByTestId("learning-row").first().waitFor();
      assert.deepEqual(await page.getByTestId("learning-row").evaluateAll((all) => all.map((x) => x.dataset.status)), ["pending"]);
      await page.close();
    }
    console.log("app-learnings: ok");
  } finally {
    await browser.close();
    server.kill();
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
