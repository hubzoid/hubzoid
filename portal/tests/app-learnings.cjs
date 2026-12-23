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
const row = (sign, text, line = 1) => ({ sign, line, text });
const changes = (rows, more = {}) => ({
  path: "knowledge/pricing.md", rows, fits: true, on_disk: true, file: "same",
  added: rows.filter((r) => r.sign === "+").length, removed: rows.filter((r) => r.sign === "-").length, ...more,
});
const topic = { topic: "pricing", seen: 2, people: 2, need_seen: 3, need_people: 2, ready: false, chat: "c1" };
const run = (id, more) => ({
  id, state: "done", kind: "weekly", dry_run: false, chats_read: 4, model_calls: 1, requested_by: "hubzoid-dreaming",
  started_at: now - 3600 * id, finished_at: now - 3600 * id + 60, created_at: now - 3600 * id, ...more,
});
const summary = (more) => ({ result: "not enough evidence", proposed: [], questions: [], progress: [], new: { signals: 2, chats: 4 }, ...more });

async function open(browser, hash, { runs = [], items, inbox = [], history = [], delay = 0 } = {}) {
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
    if (p === "/api/learnings/people") return json(r, { names: { "ana@example.org": "Ana Smith" } });
    const decided = p.match(/^\/api\/learnings\/(\d+)\/decision$/);
    if (decided) {
      const c = inbox.find((x) => x.id === Number(decided[1]));
      asked.push(JSON.stringify(r.request().postDataJSON()));
      inbox.splice(inbox.indexOf(c), 1);
      return json(r, { ...c, status: "rejected" });
    }
    if (p === "/api/learnings/history") return json(r, { items: history });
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

    // A run that weighed evidence shows its strength against the bar and what it rests on.
    {
      const scored = { ...topic, seen: 1, people: 1, need_seen: 1, need_people: 1, score: 0.62, need_score: 0.7,
        reasons: ["1 person", "a wrong fact or rule"] };
      const vague = { ...scored, topic: "unknown", reasons: ["1 person", "shown, not said"] };
      const { page } = await open(browser, "learnings?agent=alpha&tab=dreamingRuns", { runs: [run(1, { summary: summary({ topics: [scored, vague] }) })] });
      await page.getByTestId("dreaming-run-open").click();
      await page.getByTestId("dreaming-topic").first().waitFor();
      const row = (await page.getByTestId("dreaming-topic").first().innerText()).replace(/\s+/g, " ");
      const unclear = (await page.getByTestId("dreaming-topic").nth(1).innerText()).replace(/\s+/g, " ");
      assert.match(unclear, /^No clear subject/);      // no bar and no Suggest: it never becomes one by itself
      assert.ok(!/62|Suggest/.test(unclear), unclear);
      assert.match(row, /\b62\b/);
      assert.equal(await page.getByLabel("62. Needs strength 70").count(), 1);
      assert.match(row, /a wrong fact or rule/);
      assert.match(row, /Once · 1 person/);
      assert.match(await page.getByTestId("dreaming-topics").innerText(), /Strength[\s\S]*Needs strength 70|Needs strength 70[\s\S]*Strength/);
      await page.close();
    }

    // The card's numbers come from the last run over the team's chats, and never read "0" for one that didn't count.
    const old = run(1, { summary: summary({ progress: ["pricing: seen twice", "refunds: seen once"] }) });
    // A raw program error stays on the run's page; the row says what happened in words. The row opens the run.
    {
      const failed = run(1, { kind: "manual", state: "failed", problem: "RuntimeError: claude run ended with error_max_turns" });
      const { page } = await open(browser, "learnings?tab=dreamingRuns", { runs: [failed, run(2, { summary: summary({ topics: [topic] }) })] });
      const rows = page.getByTestId("dreaming-run-row");
      await rows.first().waitFor();
      assert(!/RuntimeError/.test(await rows.first().innerText()));
      assert.deepEqual(await page.getByTestId("dreaming-kind").allInnerTexts(), ["Manual run", "Weekly"]);
      await rows.first().getByText("Stopped", { exact: true }).click();
      await page.getByTestId("dreaming-run-summary").getByText("RuntimeError").waitFor();
      await page.close();
    }
    const oneChat = run(1, { kind: "chat", scope: "own_chat", summary: summary({ topics: [] }) });
    const focus = run(2, { kind: "manual", focus: "refunds", summary: summary({ topics: [] }) });
    const team = run(3, { summary: summary({ topics: [topic, { ...topic, topic: "refunds" }] }) });
    for (const [runs, watching, near] of [[[old], "2", "–"], [[oneChat, focus, team], "2", "2"], [[], "0", "0"]]) {
      const { page } = await open(browser, "learnings?tab=dreamingRuns", { runs });
      const stats = await text(page, "dreaming-stats");
      assert(stats.includes(`Topics being watched ${watching}`) && stats.includes(`Close to a suggestion ${near}`), stats);
      // The rule for a suggestion is a hover on its number, not a bar on the page.
      assert(!/different people/.test(await text(page, "dreaming")), "the rule is on the page");
      await page.getByTestId("dreaming-bar").hover();
      await page.getByRole("tooltip").getByText("once 2 different people correct the same thing 3 times").waitFor();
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
      // The list says what a change does in one line; its lines, Approve and Reject are in the details.
      assert.equal(await page.getByTestId("inbox-list").locator("li[data-sign]").count(), 0);
      assert.equal(await page.getByTestId("inbox-reject").count(), 0);
      assert.deepEqual(await page.getByTestId("inbox-review").allInnerTexts(), ["View details", "View details", "View details"]);
      await rows.nth(1).getByTestId("inbox-review").click();
      await page.getByTestId("learning-reject").click();
      await page.getByTestId("learning-note").fill("Not yet");
      await page.getByTestId("learning-reject-confirm").click();
      await page.waitForFunction(() => document.querySelector('[data-testid="learning-decide"]') === null);
      assert.deepEqual(JSON.parse(asked.find((a) => a.startsWith("{"))), { decision: "reject", revision: 1, digest: "d", note: "Not yet" });
      await page.getByTestId("learning-back").click();
      await rows.first().getByTestId("inbox-review").click();
      await page.getByTestId("learning-approve").waitFor();
      // The way back is one arrow on the title's row, named for where it goes; the tabs stay, and the open tab goes back too.
      assert.equal(await page.getByTestId("learning-back").getAttribute("aria-label"), "Back to To review");
      assert.equal(await page.getByTestId("learnings-tab-inbox").getAttribute("aria-selected"), "true");
      await page.getByTestId("learnings-tab-inbox").click();
      await page.getByTestId("learning-detail").waitFor({ state: "detached" });
      await rows.first().waitFor();
      await page.close();
    }
    // A change reads like a Git change: the file, then the lines that go (red minus) and come (green plus).
    // A stop only removes. Try it is in the bar with Approve and Reject, and opens above it.
    {
      const waits = { status: "pending", target_status: "approved", undoes: 6 };
      const items = [
        learning("alpha", 8, { ...waits, change: "edit", changes: changes([row(" ", "# Refunds", 6), row("-", "Refunds take 7 days.", 8), row("+", "Refunds take 5 days.", 8)]) }),
        learning("alpha", 7, { ...waits, change: "retire", path: "knowledge/_learned/car.md", new_text: "The car is red.",
          changes: changes([row("-", "The car is red.")], { path: "knowledge/_learned/car.md", on_disk: false, file: "removed" }) }),
        learning("alpha", 6, { changes: changes([row("-", "Old rule."), row("+", "Ask finance.")]) }),
      ];
      const { page } = await open(browser, "learnings?tab=inbox", { items, inbox: items.slice(0, 2).map((c) => ({ ...c, type: "learning" })) });
      const inbox = page.getByTestId("inbox-row");
      await inbox.first().waitFor();
      const signs = (at) => at.locator("li[data-sign]").evaluateAll((all) => all.map((x) => x.dataset.sign).join(""));
      assert.equal(await text(inbox.nth(0), "inbox-what"), "Changes line 8 in pricing.md");
      assert.equal(await text(inbox.nth(1), "inbox-what"), "Removes the note car.md");
      await inbox.nth(1).getByTestId("inbox-review").click();
      const change = page.getByTestId("learning-change");
      await change.waitFor();
      assert.equal(await signs(change), "-");
      assert.match(await text(page, "learning-change"), /^knowledge\/_learned\/car\.md Note removed −1/);
      assert.match(await text(page, "learning-summary"), /the red text is removed and nothing is added/);
      await page.getByTestId("learning-back").click();
      await inbox.nth(0).getByTestId("inbox-review").click();
      await change.waitFor();
      assert.equal(await signs(change), " -+");
      assert.deepEqual(await change.locator("mark").allInnerTexts(), ["7", "5"]);
      const colours = await change.locator("li").evaluateAll((all) => all.map((x) => getComputedStyle(x).backgroundColor));
      assert.equal(new Set(colours).size, 3);
      const top = async (id) => Math.round((await page.getByTestId(id).boundingBox()).y);
      assert.equal(new Set([await top("learning-try"), await top("learning-reject"), await top("learning-approve")]).size, 1);
      await page.getByTestId("learning-try").click();
      assert((await top("learning-try-panel")) < (await top("learning-approve")));
      await page.getByTestId("learning-try-close").click();
      // Stopping a learning in use shows its own change taken back.
      await page.getByTestId("learning-target").click();
      await page.getByTestId("learning-earlier").waitFor();
      await page.close();
      const only = await open(browser, "learnings?id=6", { items: [items[2]] });
      await only.page.getByTestId("learning-retire").click();
      const taken = only.page.getByTestId("learning-stop").getByTestId("learning-change");
      assert.deepEqual(await taken.locator("li").evaluateAll((all) => all.map((x) => x.dataset.sign + x.querySelector(".hz-cdiff-t").lastChild.textContent)), ["-", "+"].map((x, i) => x + ["Ask finance.", "Old rule."][i]));
      assert.equal(await only.page.getByTestId("learning-change").count(), 1);
      await only.page.close();
    }
    // Who it comes from stands out: a person, or Dreaming.
    {
      const items = [learning("alpha", 9, { status: "pending", source: "dreaming", proposed_by: "hubzoid-dreaming", why: "Seen 3 times." }), learning("alpha", 8, { status: "pending" })];
      const { page } = await open(browser, "learnings?tab=inbox", { items, inbox: items.map((c) => ({ ...c, type: "learning" })) });
      const rows = page.getByTestId("inbox-row");
      await rows.first().waitFor();
      const flat = async (at) => (await at.innerText()).replace(/\s+/g, " ");
      assert.match(await flat(rows.nth(0)), /Suggested by Dreaming .*Why: Seen 3 times\./);
      // A person by their full name, with initials from it, the same as on People.
      await page.waitForFunction(() => /Ana Smith/.test(document.querySelectorAll('[data-testid="inbox-row"]')[1]?.textContent ?? ""));
      assert.match(await flat(rows.nth(1)), /Suggested by AS Ana Smith /);
      assert.deepEqual(await page.getByTestId("learning-by").evaluateAll((all) => all.map((x) => x.dataset.by)), ["dreaming", "person"]);
      await rows.first().getByTestId("inbox-review").click();
      await page.getByTestId("learning-detail").getByTestId("learning-by").waitFor();
      assert.match(await flat(page.getByTestId("learning-detail")), /Suggested by Dreaming/);
      await page.close();
    }
    // The name is a link: Dreaming opens the run that suggested it, a person what they suggested (People, for a manager).
    {
      const waits = { status: "pending", source: "dreaming", proposed_by: "hubzoid-dreaming", dream_run: 3 };
      const items = [learning("alpha", 9, waits), learning("alpha", 8), learning("alpha", 7, { proposed_by: "ben@example.org" })];
      const { page } = await open(browser, "learnings?agent=alpha&tab=inbox", { items, inbox: [{ ...items[0], type: "learning" }], runs: [run(3, { summary: summary({ topics: [topic] }) })] });
      await page.getByTestId("inbox-row").getByTestId("learning-by").click();
      await page.getByTestId("dreaming-run-summary").waitFor();
      assert(/agent=alpha&tab=dreamingRuns&run=3/.test(page.url()), page.url());
      await page.getByTestId("dreaming-run-back").click();
      await page.getByTestId("dreaming-run-row").waitFor();
      await page.getByTestId("learnings-tab-all").click();
      await page.getByTestId("learning-row").getByTestId("learning-by").last().click();
      await page.waitForFunction(() => document.querySelectorAll('[data-testid="learning-row"]').length === 1);
      assert.match(await page.getByTestId("learning-row").innerText(), /Ben/);
      await page.close();
    }
    // A topic whose learning was approved is no longer watched, and its suggestion says Approved.
    {
      const done = { ...topic, topic: "pricing", seen: 3, ready: true, state: "approved", learning_id: 6, learning: "Rate is 8%" };
      const waiting = { ...topic, topic: "refunds", seen: 3, ready: true, state: "proposed", learning_id: 7, learning: "Refunds" };
      const proposed = [{ learning_id: 6, topic: "pricing", title: "Rate is 8%", status: "approved" }];
      const { page } = await open(browser, "learnings?tab=dreamingRuns", { runs: [run(1, { summary: summary({ result: "proposed", proposed, topics: [done, waiting] }) })] });
      await page.getByTestId("dreaming-stats").waitFor();
      assert.match(await text(page, "dreaming-stats"), /Topics being watched 1/);
      assert.match(await text(page, "dreaming-run-row"), /Suggestion approved/);
      await page.getByTestId("dreaming-run-open").click();
      assert.equal(await text(page, "dreaming-proposed-status"), "Approved");
      assert.match(await text(page, "dreaming-run-summary"), /It was approved/);
      assert.equal(await page.getByTestId("dreaming-topic").count(), 1);
      assert.match(await text(page, "dreaming-topic"), /Refunds.*Waiting for review/);
      assert.equal(await page.getByTestId("dreaming-topic-suggest").count(), 0);
      await page.close();
    }
    // History: who did what to which learning, by day, and View opens it.
    {
      const at = (id, actor, action, target, more = {}) => ({ id, at: now - id * 60, actor, via: "app", credential: null, action, kind: "learning", target, refused: false, detail: null, ...more });
      const items = [learning("alpha", 7, { change: "retire", undoes: 6 }), learning("alpha", 6)];
      const history = [at(1, "rev@example.org", "approved", "7", { title: "Gift cards", path: "knowledge/gifts.md", change: "retire", lines: [{ sign: "-", line: null, text: "No refunds on gift cards." }] }), at(2, "hubzoid-dreaming", "suggested", "6"), at(3, "rev@example.org", "dreaming_run", "1", { kind: "dreaming", detail: { proposed: 0 } }), at(4, "rev@example.org", "setting_changed", "dreaming", { kind: "setting", title: "Dreaming", detail: { before: false, after: true } })];
      const { page } = await open(browser, "learnings?tab=history", { items, history, runs: [run(1, { summary: summary({ topics: [topic] }) })] });
      const rows = page.getByTestId("history-row");
      await rows.first().waitFor();
      const flat = (await rows.allInnerTexts()).map((x) => x.replace(/\s+/g, " "));
      // The change in one plain line; its lines are on the learning.
      assert.match(flat[0], /Rev stop approved Gift cards Removes 1 line from gifts\.md View/i);
      assert.equal(await rows.first().locator("[data-sign]").count(), 0);
      assert.match(flat[2], /No suggestions View/i);
      assert.match(flat[3], /Dreaming turned on$/i);
      assert.match(flat[1], /Dreaming suggested alpha learning 6/i);
      assert(!/hubzoid-dreaming/.test(flat.join()));
      await rows.nth(2).getByTestId("history-view").click();
      await page.getByTestId("dreaming-run-summary").waitFor();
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
