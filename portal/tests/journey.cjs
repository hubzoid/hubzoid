// Browser regression checks for the agent-first portal. They run the built
// assets (hubzoid/portal_dist) against the synthetic fixture in fixture.cjs
// via request interception: no server, no customer data, no live mutations.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createFixture, perm } = require("./fixture.cjs");
const { settingsHost } = require("./settings-host.cjs");

const root = path.resolve(__dirname, "../../hubzoid/portal_dist");
const shots = process.env.PORTAL_SHOTS || path.join(require("node:os").tmpdir(), "hubzoid-console-tests");
fs.mkdirSync(shots, { recursive: true });
const ORIGIN = "http://hubzoid.test";
const PRIYA = "priya.natarajan@example.org";
const USE_HUB_PERM = "use_hub";
const EVERYONE_SUBJECT = "*";
// A made-up password, built at run time so no line reads as a stored secret.
const dummyPassword = (tag) => `${tag}-Password-42`;
const TYPED_PASSWORD = dummyPassword("Typed");

const steps = [];
function step(name) {
  steps.push(name);
  console.log(`· ${name}`);
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  // A team deployment: People and Sign-in are hidden on a laptop (sign-in off).
  const host = await settingsHost({ as: "ada@example.com" });
  const fixture = createFixture();
  const { state } = fixture;
  let diagnosticPage;
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 950 } });
    const page = await context.newPage();
    page.setDefaultTimeout(Number(process.env.JOURNEY_TIMEOUT || 30000));
    diagnosticPage = page;
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    page.on("console", (m) => {
      // The browser logs "Failed to load resource" for every non-2xx fetch. The
      // negative-path journeys intentionally provoke 4xx/5xx (blocked grant,
      // mid-save failure, hub-admin forbidden) and the app handles them in-UI.
      // Keep only genuine JS/console errors, not expected HTTP-status noise.
      if (m.type() === "error" && !/Failed to load resource/.test(m.text()))
        errors.push(m.text());
    });
    // The fixture-backed router, reusable so a second (clock-controlled) context can
    // serve the same synthetic API. `onApi(url, request)` observes each API call.
    const serve = (onApi) => async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.pathname.startsWith("/portal/api")) {
        const endpoint = url.pathname.slice("/portal/api".length);
        if (onApi) onApi(url, request);
        try {
          const data = await fixture.handle(
            request.method(),
            endpoint,
            Object.fromEntries(url.searchParams),
            ["POST", "PATCH", "DELETE"].includes(request.method()) ? request.postDataJSON() : undefined,
          );
          return route.fulfill({ json: data });
        } catch (e) {
          return route.fulfill({
            status: e.status || 500,
            json: { ...(e.extra || {}), detail: e.detail || String(e), ...(e.code ? { code: e.code } : {}) },
          });
        }
      }
      if (await host.forward(route, url)) return;
      const relative = url.pathname.replace(/^\/(portal\/?)?/, "") || "index.html";
      const file = path.join(root, relative);
      const exists = fs.existsSync(file) && fs.statSync(file).isFile();
      return route.fulfill({
        body: fs.readFileSync(exists ? file : path.join(root, "index.html")),
        contentType: file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html",
      });
    };
    await context.route(`${ORIGIN}/**`, serve());
    const go = (hash) => page.goto(`${ORIGIN}/settings${hash ? "#" + hash : ""}`);
    const hash = () => page.evaluate(() => location.hash);
    // A section under tabs doesn't repeat its name as a heading (HUB-140): the
    // agent's name heads the page and the open tab names the section.
    const agentTab = async (agent, tab) => {
      await page.getByRole("heading", { name: agent, level: 1 }).waitFor();
      await page.locator(".hz-agent-tabs a[aria-current=page], .hz-subtabs a[aria-current=page]")
        .filter({ hasText: new RegExp(`^${tab}$`) }).first().waitFor();
    };
    const settingsTab = (tab) => page.locator(".hz-preference-tabs a[aria-current=page]")
      .filter({ hasText: new RegExp(`^${tab}$`) }).waitFor();
    // Settings lists access and workflows as items, and people as table rows.
    const rows = () => page.locator("tr, .hz-access-list > li");
    const drawer = () => page.locator(".ant-drawer-section[role=dialog]");
    const modal = () => page.locator(".ant-modal-confirm").filter({ visible: true });
    const modalTitle = (text) => modal().locator(".ant-modal-confirm-title").getByText(text);
    // Click a confirm-dialog button and wait for the dialog to finish leaving,
    // so a follow-up dialog is never confused with the fading one.
    const answer = async (name) => {
      await modal().getByRole("button", { name }).click();
      await page.waitForFunction(() => document.querySelectorAll(".ant-modal-confirm").length === 0);
    };
    const lastMutation = () => state.mutations[state.mutations.length - 1];
    // Optional capability groups start collapsed; their header is a real button.
    const group = (name) => drawer().getByRole("button", { name: new RegExp(`^${name}`) });
    const expand = async (name) => {
      const toggle = group(name);
      if ((await toggle.getAttribute("aria-expanded")) !== "true") await toggle.click();
    };
    const headerText = async (name) => (await group(name).textContent()).replace(/\s+/g, " ").trim();
    // The element a disclosure button controls (aria-controls).
    const controlled = async (button) => page.locator(`[id="${await button.getAttribute("aria-controls")}"]`);
    // A successful save closes the drawer and shows one compact notice.
    const saved = async () => {
      await drawer().waitFor({ state: "hidden" });
      await page.getByText("Access updated", { exact: true }).waitFor();
      assert.equal(await page.getByText(/about 30 seconds/).count(), 0, "no implementation detail on success");
    };

    // ---- scrolling ---------------------------------------------------------
    step("A long agent list stays reachable in Settings without sideways scrolling");
    const manyHubs = Array.from({ length: 30 }, (_, i) => ({
      key: `agent-${i + 1}`, path: `/srv/hubs/agent-${i + 1}`, name: `Agent ${i + 1}`,
    }));
    const longList = (route) => route.fulfill({ json: { hubs: [...state.hubs, ...manyHubs] } });
    await page.route(`${ORIGIN}/portal/api/hubs`, longList);
    try {
      for (const view of [{ width: 1440, height: 950 }, { width: 390, height: 844 }]) {
        await page.setViewportSize(view);
        await go("/agents");
        // Ten agents a page: the last row is on the last page.
        await page.locator(".hz-agents-pager").waitFor();
        await page.locator(".hz-agents-pager .ant-pagination-item").last().click();
        await page.getByText("31 to 33 of 33").waitFor();
        const last = page.locator(".hz-agent-row:not(.is-head) .hz-agent-row-link").last();
        await last.waitFor();
        await last.scrollIntoViewIfNeeded();
        const box = await last.boundingBox();
        assert.ok(box.y >= 0 && box.y + box.height <= view.height, `${view.width}px: the last agent is reachable`);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
          "The long list does not cause sideways scrolling");
      }
    } finally {
      await page.unroute(`${ORIGIN}/portal/api/hubs`, longList);
      await page.setViewportSize({ width: 1440, height: 950 });
    }

    // ---- landing -----------------------------------------------------------
    step("Usage: six totals, and the period and agent filter drive every section");
    await go("/usage");
    await page.getByRole("heading", { name: "Usage" }).waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "1440px usage page has no clipped content");
    const totals = page.getByRole("list", { name: "Totals" });
    await totals.getByText("Across 252 conversations").waitFor();          // 7 days is the default
    assert.equal(await totals.getByRole("listitem").count(), 6);
    await totals.getByText("Workflow runs").waitFor();
    const usersCard = totals.getByRole("listitem").filter({ hasText: "People active" });
    await usersCard.getByText("Of 42 accounts", { exact: true }).waitFor();
    const boxes = await totals.getByRole("listitem").evaluateAll(nodes => nodes.map(n => n.getBoundingClientRect().top));
    assert.ok(boxes.every(y => y === boxes[0]), "Six totals fit on one desktop row");
    await page.getByRole("region", { name: "How it was used" }).getByText("Earlier, not tracked").waitFor();
    await page.getByRole("region", { name: "By agent, last 7 days" }).getByRole("row").filter({ hasText: "Finance Assistant" }).getByText("288").waitFor();
    await page.getByText("30 days", { exact: true }).click();
    await totals.getByText("Across 924 conversations").waitFor();
    await usersCard.getByText("Of 42 accounts", { exact: true }).waitFor();   // accounts do not depend on the period
    await page.getByRole("note").getByText(/^Recording started/).waitFor();   // no full earlier 30 days
    await page.getByRole("region", { name: "By agent, last 30 days" }).getByRole("row").filter({ hasText: "Finance Assistant" }).getByText("1,056").waitFor();
    assert.ok((await hash()).includes("period=30d"), await hash());
    await go("/usage?period=30d&agent=finance");
    await totals.getByText("Across 264 conversations").waitFor();          // Finance alone: 12 chats x 22
    await page.getByRole("region", { name: "Tokens over time" }).getByText("Table", { exact: true }).click();
    await page.getByRole("region", { name: "Tokens over time" }).getByRole("columnheader", { name: "From cache" }).waitFor();
    const people = page.getByRole("region", { name: "By person" });
    await people.getByRole("textbox", { name: "Find a person" }).fill("person04");
    await people.getByText("person04@example.com").waitFor();
    assert.equal(await people.getByText("person05@example.com").count(), 0);
    await people.getByRole("textbox", { name: "Find a person" }).fill("");
    await go("/usage");
    // People are paged on the server: page two shows the next people, not page one again.
    await people.getByText("person01@example.com").waitFor();
    await people.locator(".ant-pagination-item-2").click();
    await people.getByText("person08@example.com").waitFor();
    assert.equal(await people.getByText("person01@example.com").count(), 0);
    await people.locator(".ant-pagination-item-1").click();
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-overview.png"), fullPage: true });

    step("Agents lists every agent with what its folder holds and whether it needs attention");
    await go("/agents");
    await page.getByRole("heading", { name: "Agents", level: 1 }).waitFor();
    for (const name of ["Finance Assistant", "Support Assistant", "IT Ops Assistant"])
      await page.getByRole("link", { name: `Open ${name}`, exact: true }).waitFor();
    // A stopped scheduler shows on its row, and in the Needs attention filter.
    await page.getByText("Workflow failing").first().waitFor();
    await page.getByRole("button", { name: /^Needs attention/ }).click();
    assert.ok(await page.locator(".hz-agent-row:not(.is-head)").count() < 3, "the filter keeps only agents that need attention");
    await page.getByRole("button", { name: /^All/ }).click();
    await page.getByRole("textbox", { name: "Find an agent" }).fill("supp");
    assert.equal(await page.getByRole("link", { name: "Open Finance Assistant", exact: true }).count(), 0);
    await page.getByRole("link", { name: "Open Support Assistant", exact: true }).waitFor();
    await page.getByRole("textbox", { name: "Find an agent" }).fill("");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-agents.png"), fullPage: true });
    await page.getByRole("link", { name: "Open Support Assistant", exact: true }).click();
    assert.equal(await hash(), "#/agents/support/access");

    // ---- access: readable rows -----------------------------------------------
    step("Access tab shows readable capabilities, inherited rights and account states");
    await go("/agents/finance/access");
    await agentTab("Finance Assistant", "People");
    const priyaRow = rows().filter({ hasText: "Priya Natarajan" });
    await priyaRow.getByText("Read ledger", { exact: true }).waitFor();
    await priyaRow.getByText("Manage invoices", { exact: true }).waitFor();
    await priyaRow.getByText("Active", { exact: true }).waitFor();
    await rows().filter({ hasText: "Aisha Rahman" }).getByText("Administrator · inherited").waitFor();
    await rows().filter({ hasText: "daniel.okafor" }).getByText("Not signed up yet").waitFor();
    // Not signed up yet: access waits for an account, and People has no page for it.
    assert.equal(await rows().filter({ hasText: "daniel.okafor" }).getByRole("link").count(), 0, "no profile before sign-up");
    await page.getByRole("button", { name: "Edit access for daniel.okafor@example.org" }).click();
    await drawer().getByText("Not signed up yet", { exact: true }).waitFor();
    assert.equal(await drawer().getByRole("link", { name: "View profile" }).count(), 0, "no profile before sign-up");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    await rows().filter({ hasText: "monthly_close" }).getByText("Legacy service identity", { exact: true }).waitFor();
    assert.equal(await page.getByRole("switch").count(), 0, "no control creates access for everyone");
    assert.equal(await page.getByText("Everyone signed in").count(), 0);
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-access.png"), fullPage: true });

    step("Warning helper text is readable in both themes; agent rows open the agent");
    for (const mode of ["light", "dark"]) {
      await page.evaluate(mode => localStorage.setItem("hz-theme", mode), mode);
      await page.reload();
      await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
      await drawer().locator(".capability-state").first().waitFor();
      const ratios = await drawer().locator(".ant-typography-warning").evaluateAll(nodes => {
        const lum = color => {
          const rgb = color.match(/[\d.]+/g).slice(0, 3).map(Number).map(v => v / 255);
          const lin = rgb.map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4);
          return lin[0] * .2126 + lin[1] * .7152 + lin[2] * .0722;
        };
        return nodes.map(node => {
          let parent = node, bg = "rgb(255,255,255)";
          while (parent) {
            const c = getComputedStyle(parent).backgroundColor;
            if (c !== "transparent" && c !== "rgba(0, 0, 0, 0)") { bg = c; break; }
            parent = parent.parentElement;
          }
          const a = lum(getComputedStyle(node).color), b = lum(bg);
          return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
        });
      });
      assert.ok(ratios.every(r => r >= 4.5), `${mode} warning contrast: ${ratios}`);
      await drawer().getByRole("button", { name: "Cancel" }).click();
    }
    await page.setViewportSize({ width: 873, height: 750 });
    await go("/agents");
    await page.locator("a.hz-agent-row-link").first().waitFor();

    // The whole row opens the agent: one link stretched over it, with Chat
    // above it. The link carries the agent's key.
    const firstRow = page.locator(".hz-agent-row:not(.is-head)").first();
    const key = decodeURIComponent((await firstRow.locator(".hz-agent-row-link").getAttribute("href")).split("#/agents/")[1].split("/")[0]);
    await firstRow.locator(".hz-agent-row-link").click();
    await page.waitForURL(url => url.hash === `#/agents/${key}/access`);
    await go("/agents");
    await page.locator("a.hz-agent-row-link").first().focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab");
    assert.equal(await page.locator("a.hz-agent-row-link").first().evaluate(el => getComputedStyle(el).outlineStyle), "solid",
      "Keyboard focus rings the whole row");
    await page.getByLabel("Find an agent").fill("no agent has this name");
    await page.getByText("Try another name.").waitFor();
    await page.getByLabel("Find an agent").fill("");
    await page.locator("a.hz-agent-row-link").first().waitFor();

    const darkContrast = await page.locator(".ant-btn-primary, .hz-agent-row .hz-status").evaluateAll(nodes => {
      const lum = color => color.match(/[\d.]+/g).slice(0, 3).map(Number).map(v => v / 255)
        .map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
        .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
      const bg = lum(getComputedStyle(document.body).backgroundColor);
      return nodes.filter(n => n.getBoundingClientRect().width).map(n => {
        const s = getComputedStyle(n), a = lum(s.color);
        const b = s.backgroundColor === "rgba(0, 0, 0, 0)" ? bg : lum(s.backgroundColor);
        return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
      });
    });
    // Statuses carry the colour, against the page.
    assert.ok(darkContrast.length >= 1 && darkContrast.every(r => r >= 4.5), `Dark action/status contrast: ${darkContrast}`);
    await page.screenshot({ path: path.join(shots, "hubzoid-console-dark-logo.png"), fullPage: true });
    await page.evaluate(() => localStorage.setItem("hz-theme", "light"));
    await page.setViewportSize({ width: 1440, height: 950 });
    await page.reload();

    // ---- stale hub responses --------------------------------------------------
    step("Switching agents never shows the previous agent's people while the new list loads");
    state.delays["/access"] = 700;
    await page.evaluate(() => {
      location.hash = "/agents/support/access";
    });
    await agentTab("Support Assistant", "People");
    assert.equal(await page.getByText("Priya Natarajan").count(), 0, "finance rows must vanish immediately");
    await rows().filter({ hasText: "Mei Lin Chen" }).getByText("Work tickets").waitFor();
    await rows().filter({ hasText: "Everyone signed in" }).getByText("Public", { exact: true }).waitFor();
    await rows().filter({ hasText: "Mei Lin Chen" }).getByText("Awaiting approval").waitFor();
    await page.getByText("Everyone signed in can use this agent").waitFor();
    delete state.delays["/access"];

    // ---- staged edit: cancel writes nothing ------------------------------------
    step("Editing then cancelling writes nothing and asks before discarding");
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Run payroll/ }).check();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await modalTitle("Discard unsaved changes?").waitFor();
    await answer("Keep editing");
    assert.equal(await drawer().getByRole("checkbox", { name: /Run payroll/ }).isChecked(), true);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    assert.equal(state.mutations.length, 0, "cancelling must not write");

    // ---- staged edit: review then save -------------------------------------------
    step("Review shows who, where, and each added or removed capability once; Save sends one request");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    const entry = drawer().getByRole("checkbox", { name: /Use this agent/ });
    assert.equal(await entry.isDisabled(), true, "entry is locked while other capabilities are selected");
    await drawer().getByText("Required", { exact: true }).waitFor();
    const entryHelp = drawer().getByRole("button", { name: "About Use this agent", exact: true });
    assert.equal(await entryHelp.getAttribute("aria-expanded"), "false");
    await entryHelp.click(); // a tap or click, not hover
    assert.equal(await entryHelp.getAttribute("aria-expanded"), "true");
    await (await controlled(entryHelp)).getByText("Required by the other selected capabilities", { exact: false }).waitFor();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).uncheck();
    await drawer().getByRole("checkbox", { name: /Run payroll/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    await drawer().getByText("Review changes").first().waitFor();
    const review = drawer().locator(".access-review");
    await review.getByText("Priya Natarajan", { exact: true }).waitFor();
    await review.getByText(PRIYA, { exact: true }).waitFor();
    await review.getByText("Finance Assistant", { exact: true }).waitFor();
    await drawer().getByRole("list", { name: "Adding" }).getByText("Run payroll").waitFor();
    await drawer().getByRole("list", { name: "Removing" }).getByText("Manage invoices").waitFor();
    assert.equal(await review.getByRole("listitem").count(), 2, "each change is listed once");
    await drawer().getByText(/^Sensitive: check Priya Natarajan should have/).waitFor();
    assert.equal(await drawer().getByText(/Applied together|Allow Run payroll|Remove Manage invoices/).count(), 0, "no duplicate request list or implementation notes");
    for (const name of ["Cancel", "Back", "Save 2 changes"]) await drawer().getByRole("button", { name, exact: true }).waitFor();
    assert.equal(state.mutations.length, 0, "review must not write");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-review.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Save 2 changes" }).click();
    await saved();
    // One atomic request carrying the whole change set + the concurrency guard.
    assert.equal(state.mutations.length, 1);
    assert.equal(state.mutations[0].endpoint, "/access/apply");
    assert.equal(state.mutations[0].subject, PRIYA);
    assert.equal(state.mutations[0].hub, "finance");
    assert.equal(typeof state.mutations[0].expected_revision, "number");
    assert.deepEqual(state.mutations[0].operations, [
      { action: "revoke", permission: "invoices" },
      { action: "grant", permission: "payroll" },
    ]);
    await priyaRow.getByText("Run payroll", { exact: true }).waitFor();
    assert.equal(await priyaRow.getByText("Manage invoices", { exact: true }).count(), 0);
    state.mutations.length = 0;

    // ---- remove all access: single cascading request ---------------------------------
    step("Remove all access is confirmed as a consequential change and sends one cascading request");
    await page.getByRole("button", { name: "Edit access for daniel.okafor@example.org" }).click();
    await drawer().getByRole("button", { name: "Remove all access" }).click();
    await drawer().getByText("daniel.okafor@example.org will lose access to Finance Assistant").waitFor();
    assert.equal(await drawer().locator(".access-review li").count(), 1);
    await drawer().getByRole("button", { name: "Remove access", exact: true }).click();
    await saved();
    assert.equal(state.mutations.length, 1);
    assert.equal(state.mutations[0].endpoint, "/access/apply");
    assert.deepEqual(state.mutations[0].operations, [
      { action: "revoke", permission: "use_hub" },
    ]);
    await rows().filter({ hasText: "daniel.okafor" }).waitFor({ state: "detached" });
    state.mutations.length = 0;

    step("A legacy service identity keeps its label, grants and management controls");
    await page.getByRole("button", { name: "Edit access for workflow:monthly_close" }).click();
    await drawer().getByText("Legacy service identity", { exact: true }).waitFor();
    const legacyHelp = drawer().getByRole("button", { name: "About legacy service identities" });
    await legacyHelp.click();
    await (await controlled(legacyHelp)).getByText("Created before workflows ran as user accounts", { exact: false }).waitFor();
    assert.equal(await headerText("Restricted tools"), "Restricted tools · 1 selected", "its grants are kept and counted");
    await drawer().getByRole("button", { name: "Remove all access" }).click();
    await drawer().getByText("will lose access to Finance Assistant").waitFor();
    await drawer().locator(".access-review").getByText("Legacy service identity", { exact: true }).waitFor();
    const removing = drawer().getByRole("list", { name: "Removing" });
    await removing.getByText("Use this agent").waitFor();
    await removing.getByText("Read ledger").waitFor();
    assert.equal(await removing.getByRole("listitem").count(), 2, "each removed capability once");
    await drawer().getByRole("button", { name: "Back" }).click();
    await expand("Restricted tools");
    assert.equal(await drawer().getByRole("checkbox", { name: /Read ledger/ }).isChecked(), false);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    assert.equal(state.mutations.length, 0);

    // ---- Add user: pick someone with an account, or create one for a new email -------------
    const who = () => drawer().getByRole("textbox", { name: "Add someone" });
    /** Add user → a new email → Continue: the new-account form. */
    const addUser = async (email = "someone.new@addusers.local") => {
      await page.getByRole("button", { name: "Add user", exact: true }).click();
      await who().fill(email);
      await drawer().getByRole("button", { name: /^New person/ }).waitFor();
      await drawer().getByRole("button", { name: "Continue", exact: true }).click();
      await drawer().getByRole("textbox", { name: "Name", exact: true }).waitFor();
    };
    const newAccount = async ({ name, email, password }) => {
      await drawer().getByRole("textbox", { name: "Name", exact: true }).fill(name);
      await drawer().getByRole("textbox", { name: "Email address" }).fill(email);
      if (password === "generate") await drawer().getByRole("button", { name: "Generate" }).click();
      else if (password) await page.locator("#new-account-password").fill(password);
      return password ? page.locator("#new-account-password").inputValue() : "";
    };

    step("Add user finds people with an account and opens their access here; a new email creates one");
    await page.getByRole("button", { name: "Add user", exact: true }).click();
    await page.waitForFunction(() => document.activeElement?.id === "pick-person");
    // Never a workflow's service identity.
    await who().fill("monthly");
    await drawer().getByText("No one matches “monthly”.", { exact: false }).waitFor();
    // Someone who already has access here: their editor, as it is.
    await who().fill("priya");
    await drawer().getByRole("button", { name: /Priya Natarajan/ }).getByText("Has access").waitFor();
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-pick.png"), fullPage: true });
    await drawer().getByRole("button", { name: /Priya Natarajan/ }).click();
    await page.getByRole("dialog", { name: "Edit access" }).waitFor();
    await drawer().getByText("Priya Natarajan").first().waitFor();
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isChecked(), true);
    await drawer().getByRole("button", { name: "Back" }).click();
    assert.equal(await who().inputValue(), "priya", "Back keeps the search");
    // Someone with an account but no access here: nothing is ticked until chosen.
    await who().fill("mei lin");
    await drawer().getByRole("button", { name: /Mei Lin Chen/ }).click();
    await page.getByRole("dialog", { name: "Give access" }).waitFor();
    await drawer().getByText("Mei Lin Chen").first().waitFor();
    await drawer().getByText("No access to Finance Assistant yet.", { exact: false }).waitFor();
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isChecked(), false);
    assert.equal(await drawer().getByRole("button", { name: "Review changes" }).isDisabled(), true);
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    await drawer().getByRole("list", { name: "Adding" }).getByText("Use this agent").waitFor();
    assert.equal(state.mutations.length, 0, "review writes nothing");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    // A new email offers a new account, already filled in.
    await addUser("new.colleague@addusers.local");
    assert.equal(await drawer().getByRole("textbox", { name: "Email address" }).inputValue(), "new.colleague@addusers.local");
    assert.equal(
      await drawer().getByRole("checkbox", { name: "Google sign-in only" }).isDisabled(),
      true,
      "Google sign-in only is offered beside the password, disabled until it is set up",
    );
    // An email that already has an account says so in place and opens their access.
    await drawer().getByRole("textbox", { name: "Email address" }).fill("priya.natarajan@example.org");
    await drawer().getByText("priya.natarajan@example.org already has an account.").waitFor();
    assert.equal(await drawer().getByRole("button", { name: "Review" }).isDisabled(), true);
    await drawer().getByRole("button", { name: "Edit their access" }).click();
    await page.getByRole("dialog", { name: "Edit access" }).waitFor();
    await drawer().getByText("Priya Natarajan").first().waitFor();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    assert.equal(state.mutations.length, 0);

    step("A new account is created with its access in one step; the sign-in shows once, then is cleared");
    await addUser();
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText("Enter their name.").waitFor();
    assert.equal(state.mutations.length, 0);
    const niaPassword = await newAccount({ name: "Nia Patel", email: "Nia.Patel@addusers.local", password: "generate" });
    assert.ok(niaPassword.length >= 16, "a generated password is filled in");
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).check();
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-new.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText(/^New account: they sign in with the password you set/).waitFor();
    await drawer().getByRole("list", { name: "Adding" }).getByText("Read ledger").waitFor();
    assert.equal(state.mutations.length, 0, "review writes nothing");
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("Nia Patel · nia.patel@addusers.local").waitFor();
    assert.equal(await page.locator("#one-time-password").inputValue(), niaPassword);
    await drawer().getByRole("button", { name: "Copy sign-in details" }).waitFor();
    assert.deepEqual(state.mutations, [{
      endpoint: "/accounts", email: "nia.patel@addusers.local", name: "Nia Patel", sign_in: "password",
      password: niaPassword, grants: [{ hub: "finance", permission: "ledger" }],
    }]);
    const browserStorage = await page.evaluate(() => JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage }));
    assert.ok(!browserStorage.includes(niaPassword), "the password never reaches browser storage");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-created.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    await page.getByText("Nia Patel was added").waitFor();
    await rows().filter({ hasText: "Nia Patel" }).getByText("Read ledger").waitFor();
    // Done dropped the password: a new form starts empty.
    await addUser();
    assert.equal(await page.locator("#new-account-password").inputValue(), "");
    await drawer().getByRole("button", { name: "Cancel" }).click(); // nothing entered: closes without asking
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("A duplicate email gets the access just reviewed; if that is refused, nothing changed and their editor is the way on");
    state.chatOnly.set("sam.okoro@addusers.local", "Sam Okoro"); // in the chat app, not yet recorded here
    const addSam = async () => {
      await addUser();
      await newAccount({ name: "Someone Else", email: "sam.okoro@addusers.local", password: TYPED_PASSWORD });
      await expand("Restricted tools");
      await drawer().getByRole("checkbox", { name: /Read ledger/ }).check();
      await drawer().getByRole("button", { name: "Review" }).click();
      await drawer().getByRole("button", { name: "Create account" }).click();
    };
    state.grantFault = "refused";
    await addSam();
    await drawer().getByText("Nothing was changed", { exact: false }).waitFor();
    await drawer().getByText("Access wasn’t granted", { exact: true }).waitFor();
    assert.equal(await page.locator("#one-time-password").count(), 0, "no password is shown for an account made elsewhere");
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts/grant"]);
    await drawer().getByRole("button", { name: "Edit their access" }).click();
    await page.getByRole("dialog", { name: "Give access" }).waitFor();
    await drawer().getByText("sam.okoro@addusers.local").first().waitFor();
    assert.equal(await drawer().getByText("Not signed up yet").count(), 0, "no account state is guessed");
    assert.equal(await drawer().getByRole("checkbox", { name: /Read ledger/ }).isChecked(), true, "the choices made are kept");
    assert.equal(state.mutations.length, 2, "switching to their editor writes nothing");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    // A lost answer is never called "nothing changed".
    state.grantFault = "lost";
    await addSam();
    await drawer().getByText("Check their access before trying again", { exact: false }).waitFor();
    assert.equal(await drawer().getByText("Nothing was changed", { exact: false }).count(), 0);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    // The usual case: one Add gives the access and leaves the account alone.
    state.mutations.length = 0;
    await addSam();
    await drawer().getByText("Sam Okoro already had an account and now has access").waitFor();
    await drawer().getByText("How they sign in hasn’t changed.", { exact: false }).waitFor();
    assert.equal(await page.locator("#one-time-password").count(), 0, "the password typed was not used, so it isn't shown");
    assert.equal(await drawer().getByRole("button", { name: "Make a new sign-in link" }).count(), 0, "not an unused invitation");
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts/grant"]);
    assert.ok(!state.accountsCreated.includes("sam.okoro@addusers.local"), "no second account");
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    await rows().filter({ hasText: "Sam Okoro" }).getByText("Read ledger").waitFor();
    state.mutations.length = 0;

    step("Someone invited who never signed in can get a new link, only when asked for");
    state.identities["ines.costa@addusers.local"] = { display: "Ines Costa", owui_id: "u_ines", pending: 0 };
    state.invited.set("ines.costa@addusers.local", "fin.admin@example.org");
    await addUser();
    await newAccount({ name: "Ines", email: "ines.costa@addusers.local", password: TYPED_PASSWORD });
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("They haven’t signed in yet.", { exact: false }).waitFor();
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts/grant"], "the link they have still works");
    // An answer that is lost never leaves "the earlier link still works" on screen.
    state.linkFault = true;
    await drawer().getByRole("button", { name: "Make a new sign-in link" }).click();
    await drawer().getByText("Couldn’t confirm the new link").waitFor();
    await drawer().getByText("The earlier link may have stopped working.", { exact: false }).waitFor();
    assert.equal(await drawer().getByText("still works until it expires", { exact: false }).count(), 0);
    await drawer().getByRole("button", { name: "Make a new sign-in link" }).click();
    assert.match(await page.locator("#one-time-link").inputValue(), /\/auth\/set-password\?token=fixture-link$/);
    assert.equal(state.mutations.length, 4);
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-new-link.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("An account created without its access says so, and Try again grants to that account");
    state.accountFault = "partial";
    await addUser();
    const leoPassword = await newAccount({ name: "Leo Varga", email: "leo.varga@addusers.local", password: "generate" });
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).check();
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("The account was created, but access wasn’t granted").waitFor();
    assert.equal(await page.locator("#one-time-password").inputValue(), leoPassword, "the account exists, so its sign-in is shown");
    assert.equal(await drawer().getByText(/rolled back|was removed|nothing changed/i).count(), 0, "no rollback is claimed");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-partial.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Try again" }).click();
    await drawer().getByText("Leo Varga · leo.varga@addusers.local").waitFor();
    assert.equal(await page.locator("#one-time-password").inputValue(), leoPassword);
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts/grant"], "the retry grants, it doesn't create");
    assert.equal(state.accountsCreated.filter((e) => e === "leo.varga@addusers.local").length, 1);
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    await rows().filter({ hasText: "Leo Varga" }).getByText("Read ledger").waitFor();
    state.mutations.length = 0;

    step("An unconfirmed create is retried safely: the account is detected, never duplicated");
    state.accountFault = "lost";
    await addUser();
    await newAccount({ name: "Ada Chen", email: "ada.chen@addusers.local", password: TYPED_PASSWORD });
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("Couldn’t confirm whether the account was created").waitFor();
    await drawer().getByRole("button", { name: "Try again" }).click();
    await drawer().getByText("Ada Chen already had an account and now has access").waitFor();
    await drawer().getByText("It may be the account your earlier attempt created", { exact: false }).waitFor();
    assert.equal(await drawer().getByText("How they sign in hasn’t changed", { exact: false }).count(), 0, "it may be new");
    assert.equal(await page.locator("#one-time-password").inputValue(), TYPED_PASSWORD);
    assert.equal(state.accountsCreated.filter((e) => e === "ada.chen@addusers.local").length, 1, "created once");
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts", "/accounts/grant"]);
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    await rows().filter({ hasText: "Ada Chen" }).waitFor();
    state.mutations.length = 0;

    step("Google sign-in only appears when the chat app can attach it, and sets no password anyone knows");
    state.signIn = { password: true, google: true, google_domains: ["addusers.local"] };
    await page.reload();
    await addUser();
    await newAccount({ name: "Kai Moreno", email: "kai.moreno@example.org" });
    await drawer().getByRole("checkbox", { name: "Google sign-in only" }).check();
    assert.equal(await page.locator("#new-account-password").count(), 0, "no password to set");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-add-user-google.png"), fullPage: true });
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText("Google sign-in here accepts only addusers.local addresses.").waitFor();
    assert.equal(state.mutations.length, 0);
    await drawer().getByRole("textbox", { name: "Email address" }).fill("kai.moreno@addusers.local");
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText(/^New account: they sign in with Google/).waitFor();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("Kai Moreno · kai.moreno@addusers.local").waitFor();
    await drawer().getByText("There is no password to share", { exact: false }).waitFor();
    assert.equal(await page.locator("#one-time-password").count(), 0);
    assert.deepEqual(state.mutations, [{
      endpoint: "/accounts", email: "kai.moreno@addusers.local", name: "Kai Moreno", sign_in: "google",
      grants: [{ hub: "finance", permission: "use_hub" }],
    }], "no password is sent");
    // As in People, the result leads to the new person; following it closes this drawer.
    await drawer().getByRole("link", { name: "View user" }).click();
    assert.equal(await hash(), "#/people/kai.moreno%40addusers.local");
    await drawer().getByRole("heading", { name: "Access by agent" }).waitFor();
    assert.equal(await drawer().count(), 1, "only their details are open");
    await drawer().getByText("kai.moreno@addusers.local", { exact: true }).waitFor();
    step("When everyone signs in with Google, there is no sign-in to choose or reset");
    state.signIn = { password: false, google: true, method: "google" };
    state.mutations.length = 0;
    await go("/agents/finance/access");
    await page.reload();
    await addUser();
    await newAccount({ name: "Ira Bose", email: "ira.bose@addusers.local" });
    await drawer().getByText(/^They sign in with Google using this email/).waitFor();
    assert.equal(await drawer().getByRole("checkbox", { name: "Google sign-in only" }).count(), 0);
    assert.equal(await page.locator("#new-account-password").evaluateAll((els) => els.filter((e) => e.tagName === "INPUT").length), 0);
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText(/^New account: they sign in with Google/).waitFor();
    await drawer().getByRole("button", { name: "Back" }).click();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    await go("/people/priya.natarajan%40example.org");
    await page.reload();
    await drawer().getByText("People here sign in with Google, so there is no password to reset.").waitFor();
    assert.equal(await drawer().getByRole("button", { name: "Reset password" }).count(), 0);
    state.signIn = { password: true, google: false };
    state.mutations.length = 0;
    await go("/agents/finance/access");
    await page.reload();
    step("Optional groups start collapsed with counts; configuration reads apart from permission; toggles and help work by keyboard");
    // Temporary synthetic capabilities: one missing its setting, one included
    // with entry, and a grant whose capability no longer exists.
    const financeCatalog = state.catalogs.finance;
    state.catalogs.finance = [
      ...financeCatalog,
      perm("jev", "Ask Jev for decisions", "Use call_jev in chat for typed decisions from Jev.", false,
        { group: "tools", surfaces: ["chat"], status: "Jev key missing", available: false }),
      perm("email_me", "Email me", "Email a run's result to your own approved address.", false,
        { group: "tools", default: "included", status: "Email not configured", available: false }),
    ];
    const LENA = "lena.berg@example.org";
    state.identities[LENA] = { display: "Lena Berg", owui_id: "u_lena", pending: 0 };
    state.grants.push([LENA, "finance", USE_HUB_PERM], [LENA, "finance", "old_export"]);
    await page.reload();
    await rows().filter({ hasText: "Lena Berg" }).getByText("Old Export · no longer available").waitFor();
    await page.getByRole("button", { name: "Edit access for Lena Berg" }).click();
    assert.deepEqual(
      await drawer().locator(".capability-group-title").allTextContents(),
      ["Using this agent", "Restricted tools", "Administration", "Built-in tools", "No longer available"],
      "groups in order; the empty Workflows group is hidden",
    );
    // Use this agent and removable leftovers stay in view; optional groups are closed.
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).waitFor();
    const oldBox = drawer().getByRole("checkbox", { name: /Old Export/ });
    assert.equal(await oldBox.isChecked(), true);
    for (const name of ["Built-in tools", "Restricted tools", "Administration"]) {
      const toggle = group(name);
      assert.equal(await toggle.getAttribute("aria-expanded"), "false", `${name} starts collapsed`);
      const panel = await controlled(toggle);
      assert.equal(await panel.count(), 1, `${name} names the panel it controls`);
      assert.equal(await panel.isHidden(), true);
    }
    assert.equal(await group("Using this agent").count(), 0, "Use this agent has no toggle");
    // Configuration is separate from permission: the included Email me is held
    // (with entry) but can't run, and the header says so while collapsed.
    assert.equal(await headerText("Built-in tools"), "Built-in tools · 1 not configured");
    // Real buttons: Enter and Space toggle a group.
    const tools = group("Built-in tools");
    await tools.focus();
    await page.keyboard.press("Enter");
    assert.equal(await tools.getAttribute("aria-expanded"), "true");
    // Agent tools sit under sub-headings inside Built-in tools: unsectioned rows
    // first (whatever the catalogue order), then From chat, then Workflows.
    const toolsPanel = await controlled(tools);
    assert.deepEqual(
      await toolsPanel.getByRole("heading", { level: 4 }).allTextContents(),
      ["From chat", "Workflows"],
      "Built-in tools shows its two sub-sections in order",
    );
    // What isn't set up in this agent waits behind one line until asked for.
    assert.equal(await toolsPanel.locator('.capability[data-permission="jev"]').count(), 0, "unset and not held: hidden");
    await toolsPanel.getByRole("button", { name: /more not set up in this agent/ }).click();
    assert.deepEqual(
      await toolsPanel.locator(".capability").evaluateAll((nodes) => nodes.map((n) => n.dataset.permission)),
      ["jev", "email_me", "curator", "access_tools", "workflows_view", "workflows_manage"],
    );
    const workflowsSection = toolsPanel.getByRole("group", { name: "Workflows", exact: true });
    await workflowsSection.getByRole("checkbox", { name: /See workflows and runs/ }).waitFor();
    await workflowsSection.getByRole("checkbox", { name: /Run and control workflows/ }).waitFor();
    await toolsPanel.getByRole("group", { name: "From chat", exact: true })
      .getByRole("checkbox", { name: /Manage access from chat/ }).waitFor();
    await drawer().screenshot({ path: path.join(shots, "hubzoid-portal-capability-sections.png") });
    const jevBox = drawer().getByRole("checkbox", { name: /Ask Jev for decisions/ });
    assert.equal(await jevBox.isDisabled(), false, "an unconfigured capability can still be granted");
    await drawer().getByText("Jev key missing", { exact: true }).waitFor();
    const emailBox = drawer().getByRole("checkbox", { name: /Email me/ });
    assert.equal(await emailBox.isChecked(), true, "included follows Use this agent");
    assert.equal(await emailBox.isDisabled(), true, "included has nothing to grant");
    const jevHelp = drawer().getByRole("button", { name: "About Ask Jev for decisions" });
    await jevHelp.focus();
    await page.keyboard.press("Enter");
    assert.equal(await jevHelp.getAttribute("aria-expanded"), "true");
    await (await controlled(jevHelp)).getByText("can’t run until an operator adds its settings", { exact: false }).waitFor();
    await jevBox.check();
    await tools.focus();
    await page.keyboard.press("Space");
    assert.equal(await tools.getAttribute("aria-expanded"), "false");
    assert.equal(await headerText("Built-in tools"), "Built-in tools · 1 selected · 2 not configured", "granted but unconfigured is shown as such");
    await page.keyboard.press("Space");
    assert.equal(await jevBox.isChecked(), true, "selections are kept across collapse and expand");
    await oldBox.uncheck();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    await drawer().getByRole("list", { name: "Adding" }).getByText("Not set up yet").waitFor();
    await drawer().getByRole("button", { name: "Save 2 changes" }).click();
    await saved();
    assert.deepEqual(lastMutation().operations, [
      { action: "revoke", permission: "old_export" },
      { action: "grant", permission: "jev" },
    ]);
    // The fixture refuses what the server refuses: an included capability has no grant.
    await assert.rejects(fixture.handle("POST", "/access/apply", {}, {
      subject: LENA, hub: "finance", operations: [{ action: "grant", permission: "email_me" }],
    }), (e) => e.status === 422);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: "Edit access for Lena Berg" }).click();
    await drawer().getByText("Built-in tools", { exact: true }).waitFor();
    let overflow = await drawer().locator(".ant-drawer-body").evaluate((el) => el.scrollWidth - el.clientWidth);
    assert.ok(overflow <= 0, `narrow drawer has no horizontal scroll (${overflow}px)`);
    await drawer().screenshot({ path: path.join(shots, "hubzoid-portal-capabilities-narrow.png") });
    await group("Built-in tools").click();
    await group("Restricted tools").click();
    await drawer().getByRole("checkbox", { name: /Ask Jev for decisions/ }).waitFor();
    overflow = await drawer().locator(".ant-drawer-body").evaluate((el) => el.scrollWidth - el.clientWidth);
    assert.ok(overflow <= 0, `narrow expanded drawer has no horizontal scroll (${overflow}px)`);
    await drawer().screenshot({ path: path.join(shots, "hubzoid-portal-capabilities-narrow-open.png") });
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    await page.setViewportSize({ width: 1440, height: 950 });
    state.catalogs.finance = financeCatalog;
    state.grants = state.grants.filter(([subject]) => subject !== LENA);
    delete state.identities[LENA];
    state.mutations.length = 0;
    await page.reload();

    step("A group holding a problem found at review opens by itself");
    await addUser();
    await newAccount({ name: "Late Change", email: "late.change@example.org", password: "generate" });
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Run payroll/ }).check();
    await group("Restricted tools").click(); // close it again; the choice stays
    assert.equal(await headerText("Restricted tools"), "Restricted tools · 1 selected");
    // The agent drops the capability while the drawer is open.
    const catalogBefore = state.catalogs.finance;
    state.catalogs.finance = catalogBefore.filter((p) => p.permission !== "payroll");
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText("One selected capability can’t be granted", { exact: false }).waitFor();
    assert.equal(await group("Restricted tools").getAttribute("aria-expanded"), "true", "the group with the problem opened");
    assert.equal(await headerText("Restricted tools"), "Restricted tools · 1 selected · needs attention");
    const payrollBox = drawer().getByRole("checkbox", { name: /Run payroll/ });
    assert.equal(await payrollBox.getAttribute("aria-invalid"), "true");
    await drawer().getByText("No longer available in this agent", { exact: false }).waitFor();
    assert.equal(state.mutations.length, 0);
    await payrollBox.uncheck();
    assert.equal(await drawer().getByText("No longer available in this agent", { exact: false }).count(), 0);
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("list", { name: "Adding" }).getByText("Use this agent").waitFor();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await answer("Discard");
    await drawer().waitFor({ state: "hidden" });
    state.catalogs.finance = catalogBefore;
    assert.equal(state.mutations.length, 0);

    step("A blocked user can't be given access; the reason shows before saving");
    await go("/agents/finance/access?edit=tomas.herrera@example.org");
    await drawer().getByText("Blocked", { exact: true }).waitFor();
    await drawer().getByText("This person is blocked", { exact: true }).waitFor();
    // Nothing can be ticked, so there is nothing to review.
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isDisabled(), true);
    assert.equal(await drawer().getByRole("button", { name: "Review changes" }).isDisabled(), true);
    assert.equal(state.mutations.length, 0);
    // Their details are where an Administrator reactivates them.
    await drawer().getByRole("link", { name: "View user" }).click();
    assert.equal(await hash(), "#/people/tomas.herrera%40example.org");
    await drawer().getByText("Blocked. Reactivate to give access.").waitFor();
    // The server refuses it too, for any caller.
    await assert.rejects(fixture.handle("POST", "/accounts/grant", {}, {
      email: "tomas.herrera@example.org", grants: [{ hub: "finance", permission: "use_hub" }],
    }), (e) => e.status === 409);
    state.mutations.length = 0;
    await go("/agents/finance/access");

    // ---- uncertain save: server error can't be confirmed --------------------------
    step("An uncertain (5xx) save says so honestly and reloads the real state");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).check();
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).uncheck();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    state.failNext = {
      match: (endpoint) => endpoint === "/access/apply",
      status: 503,
      detail: "Access store temporarily unavailable",
    };
    await drawer().getByRole("button", { name: "Save 2 changes" }).click();
    // 5xx is not a confirmed no-op — the UI must not claim nothing was saved.
    await drawer().getByText("Couldn’t confirm whether the changes were saved").waitFor();
    await drawer().getByText("Access store temporarily unavailable").waitFor();
    await drawer().locator(".access-review li[data-status=unknown]").first().waitFor();
    assert.equal(await drawer().getByText("No changes were saved").count(), 0, "must not falsely claim nothing saved");
    assert.equal(state.mutations.length, 1, "one atomic request");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-uncertain-save.png"), fullPage: true });
    await drawer().getByRole("button", { name: /Done/ }).click();
    await drawer().waitFor({ state: "hidden" });
    // The fixture rolled back, so the reloaded state is unchanged.
    await priyaRow.getByText("Read ledger", { exact: true }).waitFor();
    assert.equal(await priyaRow.getByText("Manage invoices", { exact: true }).count(), 0, "the unconfirmed grant did not apply");
    state.mutations.length = 0;

    // ---- definite (4xx) save failure: nothing saved -------------------------------
    step("A definite (4xx) save failure states nothing was saved");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    state.failNext = {
      match: (endpoint) => endpoint === "/access/apply",
      status: 409,
      detail: "Access changed since you loaded it — reload and review.",
    };
    await drawer().getByRole("button", { name: "Save change" }).click();
    await drawer().getByText("No changes were saved").waitFor();
    await drawer().locator(".access-review li[data-status=failed]").first().waitFor();
    await drawer().getByRole("button", { name: /Done/ }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    // ---- failed recovery refresh keeps the editor locked (review #2) -----------------------
    step("A failed post-save refresh keeps the access editor locked until a successful retry");
    const priyaRow2 = rows().filter({ hasText: "Priya Natarajan" });
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).uncheck();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    // The save itself succeeds; the recovery refresh (GET /access) then fails once.
    state.failNextGet = { endpoint: "/access", status: 503, detail: "Access store temporarily unavailable" };
    await drawer().getByRole("button", { name: "Save change" }).click();
    await drawer().waitFor({ state: "hidden" });
    // Editor is LOCKED: the list is replaced by an error + retry, with no editable controls.
    await page.getByText("Couldn’t load this view").waitFor();
    await page.getByText("Access store temporarily unavailable").waitFor();
    assert.equal(await page.getByRole("button", { name: "Add user" }).count(), 0, "no Add while stale");
    assert.equal(await page.getByRole("button", { name: /^Edit access for/ }).count(), 0, "no rows editable while stale");
    // A successful retry unlocks the editor and reflects the applied change.
    await page.getByRole("button", { name: "Try again" }).click();
    await page.getByRole("button", { name: "Add user" }).waitFor();
    assert.equal(await priyaRow2.getByText("Read ledger", { exact: true }).count(), 0, "the revoke did apply");
    // Restore Priya's ledger grant for later steps.
    state.grants.push([PRIYA, "finance", "ledger"]);
    state.revision += 1;
    state.mutations.length = 0;

    // ---- concurrency: a change since load is refused --------------------------------------
    step("An edit built on stale access is refused when another admin changed it first");
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Kai Moreno" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    // Another administrator gave Kai Manage invoices after this drawer loaded.
    state.grants.push(["kai.moreno@addusers.local", "finance", "invoices"]);
    state.revision += 1;
    await drawer().getByRole("button", { name: "Save change" }).click();
    await drawer().getByText("Nothing was saved").waitFor();
    await drawer().getByText("Access changed since you loaded it", { exact: false }).waitFor();
    assert.equal(state.grants.some(([s, , p]) => s === "kai.moreno@addusers.local" && p === "ledger"), false, "nothing was written");
    // Reopen loads their current access in place, to try again.
    await drawer().getByRole("button", { name: "Done" }).waitFor();
    await drawer().getByRole("button", { name: "Reopen Kai Moreno" }).click();
    await page.getByRole("dialog", { name: "Edit access" }).waitFor();
    await drawer().getByText("Kai Moreno").first().waitFor();
    await expand("Restricted tools");
    assert.equal(await drawer().getByRole("checkbox", { name: /Read ledger/ }).isChecked(), false, "the refused change isn’t kept");
    assert.equal(await drawer().getByRole("checkbox", { name: /Manage invoices/ }).isChecked(), true, "Reopen shows their current access");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    await drawer().getByRole("button", { name: "Save change" }).click();
    await saved();
    assert.equal(await page.getByRole("link", { name: /^Back to / }).count(), 0, "not opened from a person, so no way back");
    assert.ok(state.grants.some(([s, , p]) => s === "kai.moreno@addusers.local" && p === "ledger"), "the retry saved");
    state.grants = state.grants.filter(([s, , p]) => !(s === "kai.moreno@addusers.local" && (p === "ledger" || p === "invoices")));
    state.revision += 1;
    state.mutations.length = 0;

    // ---- navigation guards --------------------------------------------------------------
    step("Leaving with a dirty draft (back button, typed URL) asks first; keeping editing restores the URL");
    await go("/people");
    await page.getByRole("heading", { name: "People", exact: true }).waitFor();
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).check();
    await page.goBack();
    await modalTitle("Leave without saving?").waitFor();
    await answer("Keep editing");
    assert.equal(await hash(), "#/agents/finance/access");
    assert.equal(await drawer().getByRole("checkbox", { name: /Manage invoices/ }).isChecked(), true);
    // The drawer mask covers the sidebar, so leaving means back/forward or a typed URL.
    await page.evaluate(() => {
      location.hash = "/people";
    });
    await answer("Discard and leave");
    await page.getByRole("heading", { name: "People", exact: true }).waitFor();
    assert.equal(await hash(), "#/people");
    assert.equal(state.mutations.length, 0);

    step("Access names open the person's access here, View profile opens the person; unsaved edits ask first");
    const priyaHref = `#/people/${encodeURIComponent(PRIYA)}`;
    await go("/agents/finance/access");
    assert.equal(await priyaRow.getByRole("link").count(), 0, "a name opens access to this agent, not People");
    assert.equal(await rows().filter({ hasText: "monthly_close" }).getByRole("link").count(), 0, "service identities stay plain text");
    await page.getByRole("button", { name: "Edit access for workflow:monthly_close" }).click();
    await drawer().getByText("Legacy service identity", { exact: true }).waitFor();
    assert.equal(await drawer().getByRole("link", { name: "View profile" }).count(), 0, "no profile for a service identity");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    const viewProfile = drawer().getByRole("link", { name: "View profile" });
    assert.equal(await viewProfile.getAttribute("href"), priyaHref);
    assert.equal(await drawer().getByRole("link", { name: "Priya Natarajan" }).getAttribute("href"), priyaHref, "the name opens the profile too");
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).check();
    await viewProfile.click();
    await modalTitle("Leave without saving?").waitFor();
    await answer("Keep editing");
    assert.equal(await hash(), "#/agents/finance/access");
    assert.equal(await drawer().getByRole("checkbox", { name: /Manage invoices/ }).isChecked(), true);
    await viewProfile.click();
    await answer("Discard and leave");
    await drawer().getByRole("combobox", { name: "Role" }).waitFor();
    assert.equal(await hash(), priyaHref);
    assert.equal(state.mutations.length, 0);
    await go("/agents/finance/access");
    // Anywhere on the row opens the same drawer as the name.
    await priyaRow.getByText(PRIYA, { exact: true }).click();
    await drawer().getByRole("link", { name: "View profile" }).waitFor();
    assert.equal(await hash(), "#/agents/finance/access");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    await go("/agents/support/access");
    await rows().filter({ hasText: "Everyone signed in" }).getByText("Public", { exact: true }).waitFor();
    assert.equal(await rows().filter({ hasText: "Everyone signed in" }).getByRole("link").count(), 0, "Everyone signed in stays plain text");
    assert.equal(await page.getByRole("button", { name: "Edit access for Everyone signed in" }).count(), 0, "Everyone signed in has no access editor");

    step("Navigation is refused while a save is in flight");
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Manage invoices/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    state.delays["/access/apply"] = 900;
    await drawer().getByRole("button", { name: "Save change" }).click();
    await drawer().getByRole("button", { name: /Saving…/ }).waitFor();
    await page.evaluate(() => {
      location.hash = "/people";
    });
    await page.getByText("Wait for the current save to finish").waitFor();
    assert.equal(await hash(), "#/agents/finance/access");
    await saved();
    delete state.delays["/access/apply"];
    state.mutations.length = 0;

    // ---- everyone signed in: shown, never created, removal confirmed ----------------------
    step("Everyone signed in is shown with a confirmed Remove, and can never be granted");
    await go("/agents/support/access");
    const everyoneRow = rows().filter({ hasText: "Everyone signed in" });
    await everyoneRow.getByText("Use this agent", { exact: true }).waitFor();
    assert.equal(await everyoneRow.getByRole("button", { name: /^Edit access/ }).count(), 0, "not editable");
    await everyoneRow.getByRole("button", { name: "Remove access for everyone signed in" }).click();
    await modalTitle("Remove access for everyone signed in to Support Assistant?").waitFor();
    await modal().getByText(/\d+ users? opens? Support Assistant only through this/).waitFor();
    await answer("Cancel");
    assert.equal(state.mutations.length, 0, "cancel writes nothing");
    await page.setViewportSize({ width: 390, height: 844 });
    await everyoneRow.getByRole("button", { name: "Remove access for everyone signed in" }).click();
    await modalTitle("Remove access for everyone signed in to Support Assistant?").waitFor();
    await page.waitForTimeout(300);
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-remove-everyone-narrow.png") });
    await answer("Remove access for everyone");
    await page.getByText("Support Assistant is no longer open to everyone signed in.").waitFor();
    assert.deepEqual(lastMutation(), { endpoint: "/access/revoke", subject: "*", hub: "support", permission: "use_hub" });
    assert.equal(await rows().filter({ hasText: "Everyone signed in" }).count(), 0);
    await page.setViewportSize({ width: 1440, height: 950 });
    // The server refuses to create it again, for an organization administrator too.
    await assert.rejects(fixture.handle("POST", "/access/grant", {}, { subject: "*", hub: "support", permission: "use_hub" }),
      (e) => e.status === 403);
    state.grants.push([EVERYONE_SUBJECT, "support", USE_HUB_PERM]); // restore the carried-over grant
    state.mutations.length = 0;
    await go("/agents/finance/access");

    // ---- runs & schedules ---------------------------------------------------------------
    step("Runs & schedules explains workflow state, opens runs and run details with steps");
    await go("/agents/finance/runs");
    await agentTab("Finance Assistant", "Workflows");
    const close = rows().filter({ hasText: "monthly_close" });
    // One plain status line per workflow (HUB-140 F31), with the schedule's zone.
    await close.getByText(/^On, .*\(Asia\/Kolkata\)\./).waitFor();
    await rows().filter({ hasText: "reissue_invoice" }).getByText("Runs when started.", { exact: true }).waitFor();
    await close.getByRole("link", { name: "View runs" }).click();
    await page.getByRole("heading", { name: /Runs of (Monthly close|monthly_close)/ }).waitFor();
    await rows().filter({ hasText: "mc-2026-08-01" }).getByText("Failed").waitFor();
    await page.getByRole("link", { name: "mc-2026-09-01" }).click();
    await page.getByText("Closed August 2026: 412 entries reconciled").waitFor();
    await page.getByText("Succeeded").first().waitFor();
    await page.getByText("Reconcile", { exact: true }).waitFor();
    assert.equal(await hash(), "#/agents/finance/runs/monthly_close/mc-2026-09-01");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-run.png"), fullPage: true });
    await go("/agents/finance/runs/monthly_close/mc-2026-08-01");
    await page.getByText("The run failed").waitFor();
    await page.getByText("LedgerLockedError: period 2026-07 is locked").first().waitFor();
    await go("/agents/finance/runs/monthly_close/does-not-exist");
    await page.getByText("Run not found").waitFor();
    await go("/agents/itops/runs");
    await page.getByText("The scheduler stopped", { exact: false }).first().waitFor();
    await page.getByText("2 scheduled runs were missed while the agent was stopped", { exact: false }).waitFor();
    await go("/agents/support/runs/ticket_digest");
    await page.getByText("No runs yet", { exact: true }).waitFor();

    // ---- cross-agent runs ----------------------------------------------------------------
    step("Runs across agents: cross-agent list, ordered, filtered before paging, URL-persisted");
    await go("/runs");
    await settingsTab("Runs");
    // Runs from more than one agent are shown together, each labelled by agent.
    await rows().filter({ hasText: "mc-2026-09-01" }).getByText("Finance Assistant").waitFor();
    await rows().filter({ hasText: "td-2026-09-15" }).getByText("Support Assistant").waitFor();
    await rows().filter({ hasText: "pa-2026-09-17" }).getByText("IT Ops Assistant").waitFor();
    // Status filter is applied server-side (before pagination): only failures remain.
    await page.getByRole("combobox", { name: "Status" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Failed" }).click();
    await page.waitForFunction(() =>
      ![...document.querySelectorAll("tbody tr")].some((tr) => (tr.textContent || "").includes("mc-2026-09-01")),
    );
    await rows().filter({ hasText: "pa-2026-09-17" }).waitFor(); // itops ERROR survives
    await rows().filter({ hasText: "mc-2026-08-01" }).waitFor(); // finance ERROR survives
    assert.ok((await hash()).includes("status=failed"), await hash());
    // Narrow to one agent as well; the URL carries both filters.
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Finance Assistant" }).click();
    await page.waitForFunction(() =>
      ![...document.querySelectorAll("tbody tr")].some((tr) => (tr.textContent || "").includes("pa-2026-09-17")),
    );
    await rows().filter({ hasText: "mc-2026-08-01" }).waitFor();
    assert.ok((await hash()).includes("agent=finance"), await hash());
    // Filters survive a full refresh.
    await page.reload();
    await rows().filter({ hasText: "mc-2026-08-01" }).waitFor();
    await page.waitForFunction(() =>
      ![...document.querySelectorAll("tbody tr")].some((tr) => (tr.textContent || "").includes("pa-2026-09-17")),
    );
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-runs.png"), fullPage: true });
    // Opening a run routes into its agent's run detail (with steps).
    await page.getByRole("link", { name: "mc-2026-08-01" }).click();
    assert.equal(await hash(), "#/agents/finance/runs/monthly_close/mc-2026-08-01");
    await page.getByText("The run failed").waitFor();
    // Back restores the filtered cross-agent view.
    await page.goBack();
    await rows().filter({ hasText: "mc-2026-08-01" }).waitFor();
    // Reset clears every filter.
    await page.getByRole("button", { name: "Reset filters" }).first().click();
    await rows().filter({ hasText: "pa-2026-09-17" }).waitFor();
    assert.ok(!(await hash()).includes("status="), await hash());

    step("Runs: a filter combination with no matches shows a distinct empty state + reset");
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Support Assistant" }).click();
    await page.getByRole("combobox", { name: "Status" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Running" }).click();
    await page.getByText("No runs match these filters.").waitFor(); // support has no running run
    await page.locator(".ant-table-placeholder").getByRole("button", { name: "Reset filters" }).click();
    await rows().filter({ hasText: "pa-2026-09-17" }).waitFor();

    // Auto-refresh is toggleable and URL-persisted; deep behaviour is exercised
    // deterministically on a controlled clock below.
    await page.locator(".ant-checkbox-wrapper").filter({ hasText: "Auto-refresh" }).click();
    assert.ok((await hash()).includes("auto=1"), await hash());
    await page.locator(".ant-checkbox-wrapper").filter({ hasText: "Auto-refresh" }).click();
    assert.ok(!(await hash()).includes("auto=1"), await hash());

    step("Runs auto-refresh (controlled clock): fires once per interval, slides a live window, recovers, stops on unmount");
    const clockCtx = await browser.newContext({ viewport: { width: 1440, height: 950 } });
    const cpage = await clockCtx.newPage();
    const cerrors = [];
    cpage.on("pageerror", (e) => cerrors.push(String(e)));
    cpage.on("console", (m) => {
      if (m.type() === "error" && !/Failed to load resource/.test(m.text())) cerrors.push(m.text());
    });
    let runsGets = 0;
    const sinces = [];
    const untils = [];
    await clockCtx.route(`${ORIGIN}/**`, serve((url) => {
      if (url.pathname === "/portal/api/runs") {
        runsGets++;
        sinces.push(url.searchParams.get("since"));
        untils.push(url.searchParams.get("until"));
      }
    }));
    // Anchor the fake clock to real "now" so the synthetic runs (timestamped relative
    // to the fixture's real Date.now()) fall inside the windows we build below.
    const base = Date.now();
    await cpage.clock.install({ time: new Date(base) });

    // (a) Fires exactly once per interval (the in-flight guard prevents overlap).
    await cpage.goto(`${ORIGIN}/settings#/runs?auto=1`);
    await cpage.locator(".hz-preference-tabs a[aria-current=page]").filter({ hasText: /^Runs$/ }).waitFor();
    await cpage.locator("tr, .hz-workflow-list > li").filter({ hasText: "ri-2026-09-18" }).waitFor();
    let n = runsGets;
    let resP = cpage.waitForResponse((x) => x.url().includes("/portal/api/runs"));
    await cpage.clock.runFor(11000);
    await resP;
    assert.equal(runsGets, n + 1, "exactly one background request per interval (no overlap)");

    // (b) A failed same-query refresh keeps the rows with a note (read-only recovery),
    //     rather than dropping to an error screen.
    state.failNextGet = { endpoint: "/runs", status: 503, detail: "Run history unavailable" };
    resP = cpage.waitForResponse((x) => x.url().includes("/portal/api/runs"));
    await cpage.clock.runFor(11000);
    await resP;
    await cpage.getByText("Couldn’t refresh just now", { exact: false }).waitFor();
    await cpage.locator("tr, .hz-workflow-list > li").filter({ hasText: "ri-2026-09-18" }).waitFor();

    // (c) A live relative window advances its cutoff on each refresh.
    await cpage.goto(`${ORIGIN}/settings#/runs?auto=1&range=1d`);
    await cpage.locator("tr, .hz-workflow-list > li").filter({ hasText: "ri-2026-09-18" }).waitFor();
    const since1 = sinces[sinces.length - 1];
    assert.ok(since1, "a relative window sends a since cutoff");
    await cpage.clock.setSystemTime(new Date(base + 90 * 60 * 1000));
    resP = cpage.waitForResponse((x) => x.url().includes("/portal/api/runs"));
    await cpage.clock.runFor(11000);
    await resP;
    const since2 = sinces[sinces.length - 1];
    assert.ok(since2 > since1, `live window cutoff must advance (${since1} -> ${since2})`);

    // (d) Leaving the screen clears the interval — no further /runs calls.
    await cpage.goto(`${ORIGIN}/settings#/agents`);
    await cpage.getByRole("heading", { name: "Agents", level: 1 }).waitFor();
    const afterLeave = runsGets;
    await cpage.clock.runFor(35000);
    assert.equal(runsGets, afterLeave, "auto-refresh interval must stop when the Runs screen unmounts");

    // (e) A FIXED window (auto off) freezes to absolute since/until and RETAINS them
    //     across a reload after the clock advances — reproducing a shared-link reopen.
    await cpage.clock.setSystemTime(new Date(base + 3 * 60 * 60 * 1000));
    await cpage.goto(`${ORIGIN}/settings#/runs?range=1d`); // fixed: frozen on open
    await cpage.locator("tr, .hz-workflow-list > li").filter({ hasText: "ri-2026-09-18" }).waitFor();
    await cpage.waitForFunction(
      () => location.hash.includes("since=") && location.hash.includes("until="),
    );
    const fixedSince = sinces[sinces.length - 1];
    const fixedUntil = untils[untils.length - 1];
    assert.ok(fixedSince && fixedUntil, "a fixed window sends absolute since & until");
    // Advance the clock two more hours and reload (reopening the same shared link).
    await cpage.clock.setSystemTime(new Date(base + 5 * 60 * 60 * 1000));
    resP = cpage.waitForResponse((x) => x.url().includes("/portal/api/runs"));
    await cpage.reload();
    await resP;
    await cpage.locator("tr, .hz-workflow-list > li").filter({ hasText: "ri-2026-09-18" }).waitFor();
    assert.equal(sinces[sinces.length - 1], fixedSince, "fixed since retained after clock+reload");
    assert.equal(untils[untils.length - 1], fixedUntil, "fixed until retained (upper bound stays put)");

    assert.deepEqual(cerrors, [], "no console/page errors on the clock page");
    await clockCtx.close();

    // ---- activity -----------------------------------------------------------------------
    step("Activity reads as sentences with names, capabilities and agents; filters work");
    // One person's changes: the unfiltered page holds only the newest 20.
    await go(`/activity?agent=finance&person=${encodeURIComponent(PRIYA)}`);
    await page.getByText("allowed").first().waitFor();
    const change = rows().filter({ hasText: "Aisha Rahman" }).filter({ hasText: "Read ledger" }).filter({ hasText: "Priya Natarajan" }).first();
    await change.getByText("Priya Natarajan").waitFor();
    // The agent's activity is the shared page filtered to it, so the agent shows in the sentence and its column.
    await change.getByText("Finance Assistant").first().waitFor();
    // Case-sensitive: the sentence verb is lowercase "allowed"; the status tag is "Allowed".
    await change.getByText("allowed", { exact: true }).waitFor();
    // The saves made earlier in this run are recorded with the viewer as actor.
    await rows().filter({ hasText: "Sam Whitfield" }).filter({ hasText: "Run payroll" }).first().waitFor();
    await go("/agents/finance/activity");
    await page.getByText("allowed").first().waitFor();
    await page.getByRole("combobox", { name: "Action" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Started a workflow" }).click();
    await page.waitForFunction(() => {
      const rows = [...document.querySelectorAll("tbody tr.ant-table-row")];
      return rows.length > 0 && rows.every((tr) => (tr.textContent || "").includes("started"));
    });
    // A run control from an agent tool says who, which workflow, where from, and
    // the run (filtered first: a page holds 20 rows).
    const started = rows().filter({ hasText: "started the Monthly close workflow" });
    await started.getByText("Aisha Rahman").waitFor();
    assert.match((await started.locator(".sentence").textContent()).replace(/\s+/g, " "),
      /Aisha Rahman started the Monthly close workflow in Finance Assistant over MCP\s*Run mc-2026-10-01/);
    assert.ok((await hash()).includes("action=run_start"), await hash());
    await go("/agents/finance/activity");
    await page.getByText("allowed").first().waitFor();
    // antd Segmented hides the radio input; click the visible label.
    await page.locator(".ant-segmented-item-label", { hasText: "Tool decisions" }).click();
    const denied = rows().filter({ hasText: "payroll_run" });
    await denied.getByText("Tomás Herrera").waitFor();
    await denied.getByText("was denied").waitFor();
    await denied.getByText("They do not have the permission this tool requires.").waitFor();
    await rows().filter({ hasText: "ledger_read" }).filter({ hasText: "Priya" }).getByText("used").waitFor();
    // Outcome filter (server-side, before pagination): only denials remain.
    await page.getByRole("combobox", { name: "Outcome" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Denied" }).click();
    await page.getByText("was denied").first().waitFor();
    // Wait for the filtered refetch to drop the allow-only rows (Priya's ledger_read).
    await page.waitForFunction(
      () =>
        ![...document.querySelectorAll("tbody tr")].some((tr) =>
          (tr.textContent || "").includes("Priya Natarajan"),
        ),
    );
    await page.getByText("Someone not signed in").waitFor();
    // The outcome filter is persisted in the URL.
    assert.ok((await hash()).includes("outcome=deny"), await hash());

    // Debounced text filters keep focus (keyed by a reset token, not their value) and
    // each has its OWN timer, so tool and channel don't cancel each other's commit.
    step("Activity text filters keep focus while typing and don't cancel each other");
    const toolBox = page.getByRole("textbox", { name: "Filter by tool" });
    await toolBox.click();
    await toolBox.pressSequentially("ledger_read");
    const chanBox = page.getByRole("textbox", { name: "Filter by channel" });
    await chanBox.click();
    await chanBox.pressSequentially("openwebui");
    // Both debounced commits land in the URL (independent timers).
    await page.waitForFunction(
      () => location.hash.includes("tool=ledger_read") && location.hash.includes("channel=openwebui"),
    );
    // Focus stayed in the channel input — the debounced commit did not remount it.
    assert.equal(
      await page.evaluate(() => document.activeElement && document.activeElement.getAttribute("aria-label")),
      "Filter by channel",
      "typing a filter must not steal focus",
    );
    await page.getByRole("button", { name: "Reset filters" }).first().click();
    await page.waitForFunction(
      () => !location.hash.includes("tool=") && !location.hash.includes("channel="),
    );

    // Event details: the whole row opens the full record, from the keyboard too.
    await rows().filter({ hasText: "payroll_run" }).first().focus();
    await page.keyboard.press("Enter");
    await drawer().getByText("Event details").waitFor();
    await drawer().getByText("payroll_run").first().waitFor();
    await drawer().getByText("They do not have the permission this tool requires.").waitFor();
    await page.keyboard.press("Escape");
    await go("/activity");
    await settingsTab("Audit log");
    // A page holds 20 rows: each check narrows to its person first.
    await go("/activity?person=admin%40example.org");
    await page.getByText("made").first().waitFor();
    await rows().filter({ hasText: "an organization administrator" }).getByText("Sam Whitfield").first().waitFor();
    await go("/activity?person=tomas.herrera%40example.org");
    await rows().filter({ hasText: "blocked" }).getByText("Tomás Herrera").first().waitFor();
    // Health checks read as sentences: no report id or JSON in the row.
    await go("/activity?action=diagnostic.requested");
    await rows().filter({ hasText: "ran health checks for Finance Assistant" }).first().waitFor();
    assert.equal(await rows().filter({ hasText: /d8846706|"checks"|diagnostic\./ }).count(), 0, "no ids or JSON in audit sentences");
    await go("/activity?action=diagnostic.completed");
    await rows().filter({ hasText: "Health checks for Finance Assistant finished" }).first().waitFor();
    assert.equal(await rows().filter({ hasText: /d8846706|"status"|diagnostic\./ }).count(), 0, "no ids or JSON in audit sentences");
    await go("/activity?actor=admin%40example.org&action=grant");
    await rows().filter({ hasText: "Everyone signed in" }).getByText("Support Assistant").first().waitFor();
    await go("/activity");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-activity.png"), fullPage: true });

    // ---- people -----------------------------------------------------------------------------
    step("People shows identity vs account state, details drawer and confirmed admin actions");
    await go("/people");
    for (const [who, status] of [
      ["Priya Natarajan", "Active"],
      ["daniel.okafor@example.org", "Not signed up yet"],
      ["Mei Lin Chen", "Awaiting approval"],
      ["Tomás Herrera", "Blocked"],
      ["workflow:monthly_close", "Legacy service identity"],
    ])
      await rows().filter({ hasText: who }).getByText(status, { exact: true }).waitFor();
    await rows().filter({ hasText: "Aisha Rahman" }).getByText("Administrator", { exact: true }).waitFor();
    // One account system: there is no chat-app sync to report or retry.
    assert.equal(await page.getByText(/reached the chat app|visibility/i).count(), 0);
    state.mutations.length = 0;
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-people.png"), fullPage: true });

    // The whole row opens the person; their name is the link.
    await rows().filter({ hasText: "Tomás Herrera" }).getByRole("link", { name: "Tomás Herrera", exact: true }).click();
    assert.equal(await hash(), "#/people/tomas.herrera%40example.org");
    await drawer().getByText("Blocked", { exact: true }).waitFor();
    for (const gone of ["Block access", "Deactivate", "Make organization administrator"])
      assert.equal(await drawer().getByRole("button", { name: gone }).count(), 0, `no ${gone} in the user details`);
    assert.equal(await drawer().getByText(/Chat account/).count(), 0, "no separate chat account section");
    assert.equal(await drawer().getByRole("combobox", { name: "Add an agent" }).count(), 0, "a blocked user isn't given access here");
    await page.goBack();
    await drawer().waitFor({ state: "hidden" });
    assert.equal(await hash(), "#/people");
    state.mutations.length = 0;

    step("An Administrator reactivates a blocked user after a confirmation, and can give them access again");
    // Blocked automatically, e.g. an Open WebUI account replaced (account_replaced).
    const TOMAS = "tomas.herrera@example.org";
    await go(`/people/${encodeURIComponent(TOMAS)}`);
    await drawer().getByText("Blocked. Reactivate to give access.").waitFor();
    await drawer().getByRole("button", { name: "More actions" }).click();
    await page.getByRole("menuitem", { name: "Reactivate" }).click();
    await modalTitle("Reactivate Tomás Herrera?").waitFor();
    await modal().getByText("Access removed by the block isn’t restored.", { exact: false }).waitFor();
    await answer("Reactivate");
    await page.getByText("Tomás Herrera is active again.").waitFor();
    assert.deepEqual(lastMutation(), { endpoint: "/people/block", subject: TOMAS, suspended: false });
    await drawer().getByText("Active", { exact: true }).waitFor();
    assert.equal(await drawer().getByText("Blocked. Reactivate to give access.").count(), 0);
    await drawer().getByRole("button", { name: "More actions" }).click();
    await page.getByRole("menuitem", { name: "Delete user" }).waitFor();
    assert.equal(await page.getByRole("menuitem", { name: "Reactivate" }).count(), 0, "offered only while blocked");
    await page.getByRole("menuitem", { name: /Block/ }).waitFor(); // an active person can be blocked again (B7)
    await drawer().getByRole("button", { name: "More actions" }).click();
    await drawer().getByRole("combobox", { name: "Add an agent" }).click();
    await page.locator(".ant-select-dropdown:visible .ant-select-item-option").filter({ hasText: "Finance Assistant" }).click();
    assert.ok((await hash()).startsWith("#/agents/finance/access"), await hash());
    await drawer().getByText("Tomás Herrera").first().waitFor();
    assert.equal(await drawer().getByText("This person is blocked", { exact: true }).count(), 0);
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isDisabled(), false);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.suspended.add(TOMAS);
    state.mutations.length = 0;

    step("User details: name, email, status, role, access by agent, reset password; Delete is in the … menu");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText(PRIYA, { exact: true }).waitFor();
    await drawer().getByText("Active", { exact: true }).waitFor();
    await drawer().getByRole("combobox", { name: "Role" }).waitFor();
    await drawer().getByRole("link", { name: "Edit access" }).first().waitFor();
    await drawer().getByRole("button", { name: "Reset password" }).click();
    await drawer().getByRole("button", { name: "Generate" }).click();
    await drawer().getByRole("button", { name: "Set password", exact: true }).click();
    await page.getByText("New password set for Priya Natarajan", { exact: false }).waitFor();
    assert.equal(lastMutation().endpoint, `/accounts/${encodeURIComponent(PRIYA)}/password`);
    assert.equal(await page.locator("#one-time-password").inputValue(), lastMutation().password, "the new password shows once");
    assert.equal(await drawer().getByRole("button", { name: "Delete user" }).count(), 0, "Delete is not a primary action");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-person.png"), fullPage: true });
    state.mutations.length = 0;
    // A Google-only user has no password to reset here.
    state.identities[PRIYA].sign_in = "google";
    await go("/people");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText("Signs in with Google, which manages their password.", { exact: false }).waitFor();
    assert.equal(await drawer().getByRole("button", { name: "Reset password" }).count(), 0);
    delete state.identities[PRIYA].sign_in;

    step("Delete asks for the email, explains what is kept, and removes the user");
    state.identities["gone.user@example.org"] = { display: "Gone User", owui_id: "u_gone", pending: 0 };
    state.grants.push(["gone.user@example.org", "finance", "use_hub"], ["gone.user@example.org", "finance", "ledger"]);
    await go("/people");
    await go("/people/gone.user%40example.org");
    await drawer().getByText("Gone User").first().waitFor();
    await drawer().getByRole("button", { name: "More actions" }).click();
    await page.getByRole("menuitem", { name: "Delete user" }).click();
    await drawer().getByText("Their chats, activity history, usage records and published artifacts are kept", { exact: false }).waitFor();
    const deleteButton = drawer().getByRole("button", { name: "Delete user" });
    assert.equal(await deleteButton.isDisabled(), true, "Delete waits for the typed email");
    await drawer().getByRole("textbox", { name: "Type gone.user@example.org to confirm" }).fill("gone.user@example.org");
    await deleteButton.click();
    await page.getByText("Gone User was deleted.").waitFor();
    await drawer().waitFor({ state: "hidden" });
    assert.deepEqual(lastMutation(), { endpoint: "/accounts/gone.user%40example.org", method: "DELETE", confirm_email: "gone.user@example.org" });
    assert.equal(state.grants.filter(([s]) => s === "gone.user@example.org").length, 0, "all their access is removed");
    assert.equal(await rows().filter({ hasText: "Gone User" }).count(), 0);
    state.mutations.length = 0;

    step("People filters narrow the list, persist in the URL, and reset");
    await go("/people");
    await page.getByRole("combobox", { name: "Role" }).click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Administrator" }).click();
    const noDaniel = () =>
      page.waitForFunction(
        () =>
          ![...document.querySelectorAll("tbody tr")].some((tr) =>
            (tr.textContent || "").includes("daniel.okafor"),
          ),
      );
    await noDaniel(); // filtered refetch removed the non-admin (beyond the first page too)
    await rows().filter({ hasText: "Aisha Rahman" }).waitFor();
    assert.ok((await hash()).includes("role=admin"), await hash());
    await page.reload(); // URL-persisted filter survives a refresh
    await noDaniel();
    await rows().filter({ hasText: "Aisha Rahman" }).waitFor();
    await page.getByRole("button", { name: "Reset filters" }).first().click();
    await rows().filter({ hasText: "daniel.okafor" }).waitFor();

    step("Person → Edit access opens that person's editor for the agent directly");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByRole("link", { name: "Edit access" }).first().click();
    assert.ok((await hash()).startsWith("#/agents/finance/access"), await hash());
    await drawer().getByRole("heading", { name: "Capabilities" }).waitFor(); // editor opened…
    await drawer().getByText("Priya Natarajan").first().waitFor(); // …for this person
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("Person → Add an agent opens the editor for an agent they can't use yet");
    const everyoneSupport = state.grants.filter(([s, h]) => s === EVERYONE_SUBJECT && h === "support");
    state.grants = state.grants.filter((g) => !everyoneSupport.includes(g)); // so Priya has no Support access
    await go("/people");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByRole("combobox", { name: "Add an agent" }).click();
    await page.locator(".ant-select-dropdown:visible .ant-select-item-option").filter({ hasText: "Support Assistant" }).click();
    assert.ok((await hash()).startsWith("#/agents/support/access"), await hash());
    await drawer().getByText("Priya Natarajan").first().waitFor();
    await drawer().getByText("No access to Support Assistant yet.", { exact: false }).waitFor();
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isChecked(), false);
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).check();
    await drawer().getByRole("button", { name: "Review changes" }).click();
    await drawer().getByRole("button", { name: "Save change" }).click();
    await saved();
    assert.deepEqual(lastMutation().operations, [{ action: "grant", permission: USE_HUB_PERM }]);
    assert.equal(lastMutation().subject, PRIYA);
    // Saved from their details: the notice leads back to them.
    await page.getByRole("link", { name: "Back to Priya Natarajan" }).click();
    assert.equal(await hash(), `#/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText(PRIYA, { exact: true }).waitFor();
    state.grants = state.grants.filter(([s, h]) => !(s === PRIYA && h === "support"));
    state.grants.push(...everyoneSupport);
    state.mutations.length = 0;
    await go("/people");

    step("One Administrator role: confirmed, both sides together, mismatches flagged, the last one protected");
    const pickRole = async (label) => {
      await drawer().getByRole("combobox", { name: "Role" }).click();
      await page.locator(".ant-select-dropdown:visible .ant-select-item-option").filter({ hasText: new RegExp(`^${label}$`) }).click();
    };
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText("Run payroll").waitFor();
    await pickRole("Administrator");
    await modalTitle("Make Priya Natarajan an Administrator?").waitFor();
    assert.equal(state.mutations.length, 0, "nothing changes before confirming");
    await answer("Make Administrator");
    await page.getByText("Priya Natarajan is an Administrator.").waitFor();
    assert.deepEqual(lastMutation(), { endpoint: `/accounts/${encodeURIComponent(PRIYA)}/role`, role: "admin" });
    assert.ok(state.grants.some(([s, h, p]) => s === PRIYA && h === "*" && p === "manage_access"));
    assert.equal(state.chatRoles[PRIYA], "admin");
    state.mutations.length = 0;
    // Administrator in the Console only: flagged, never fixed by reading it.
    state.chatRoles[PRIYA] = "user";
    await go("/people");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText("Needs attention", { exact: true }).waitFor();
    assert.equal(state.mutations.length, 0);
    assert.equal(state.chatRoles[PRIYA], "user");
    state.chatRoles[PRIYA] = "admin";
    // The server refuses to demote the last administrator (tests/test_admin_role.py); the refusal is shown.
    state.failNext = {
      match: (endpoint) => endpoint.endsWith("/role"),
      status: 409,
      detail: "This is the last administrator in the chat app. Make someone else an Administrator first.",
    };
    await go("/people");
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await pickRole("User");
    await answer("Make User");
    await drawer().getByText("This is the last administrator", { exact: false }).waitFor();
    assert.ok(state.grants.some(([s, h, p]) => s === PRIYA && h === "*" && p === "manage_access"), "still an administrator");
    await pickRole("User");
    await answer("Make User");
    await page.getByText("Priya Natarajan is a User.").waitFor();
    assert.equal(state.grants.some(([s, h, p]) => s === PRIYA && h === "*" && p === "manage_access"), false);
    assert.equal(state.chatRoles[PRIYA], "user");
    delete state.chatRoles[PRIYA];
    state.mutations.length = 0;

    // ---- deep links and recovery ------------------------------------------------------------
    step("Unknown routes and agents recover to a useful place");
    // An unknown Settings address opens the first section.
    await go("/nowhere/at/all");
    await settingsTab("Profile");
    assert.equal(await hash(), "#/me/profile");
    await go("/agents/payroll-bot/access");
    await page.getByText("Agent not found").waitFor();
    await go("/agents/finance/settings");
    await page.getByText("has Access, Connectors, Workflows, Evals, Feedback and Configuration").waitFor();
    await go("/agents/finance/runs");
    // The agent's activity is the shared Activity page, filtered to it.
    await page.getByRole("link", { name: "View activity", exact: true }).click();
    await page.waitForURL(/\/activity\?agent=finance/);
    await page.goBack();
    await agentTab("Finance Assistant", "Workflows");

    // ---- agent administrator (not org) ------------------------------------------------------
    step("An agent administrator sees only their agents and cannot touch admin or public access");
    // Restore Aisha's org-admin grant (an earlier step stripped all admins but
    // Priya) so this section can prove a hub admin cannot alter an org admin.
    if (!state.grants.some(([s, h, p]) => s === "aisha.rahman@example.org" && h === "*" && p === "manage_access"))
      state.grants.push(["aisha.rahman@example.org", "*", "manage_access"]);
    state.role = "hub";
    await page.reload(); // a role change is a fresh session; refetch /me and /hubs
    await go("/agents");
    await page.getByRole("link", { name: "Open Finance Assistant", exact: true }).waitFor();
    assert.equal(await page.getByRole("link", { name: "Open Support Assistant", exact: true }).count(), 0);
    await go("/agents/finance/access");
    await agentTab("Finance Assistant", "People");
    // An agent administrator sees an existing Everyone grant read-only.
    state.grants.push([EVERYONE_SUBJECT, "finance", USE_HUB_PERM]);
    await page.reload();
    const readOnly = rows().filter({ hasText: "Everyone signed in" }).getByText("Read-only");
    await readOnly.hover();
    await page.getByRole("tooltip").filter({ hasText: "Only organization administrators can remove this." }).waitFor();
    assert.equal(await page.getByRole("button", { name: "Remove access for everyone signed in" }).count(), 0);
    state.grants = state.grants.filter(([s, h]) => !(s === EVERYONE_SUBJECT && h === "finance"));
    await page.reload();
    await page.getByRole("button", { name: "Edit access for Aisha Rahman" }).click();
    assert.equal(await headerText("Administration"), "Administration · 1 selected", "inherited rights are counted");
    await expand("Administration");
    assert.equal(await drawer().getByRole("checkbox", { name: /Agent manager/ }).isDisabled(), true);
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isDisabled(), true);
    await drawer().getByText("Inherited", { exact: true }).first().waitFor();
    const inheritedHelp = drawer().getByRole("button", { name: "About Agent manager", exact: true });
    await inheritedHelp.click();
    await (await controlled(inheritedHelp)).getByText("Held through organization administrator rights", { exact: false }).waitFor();
    assert.equal(await drawer().getByRole("button", { name: "Remove all access" }).count(), 0);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await page.getByRole("button", { name: "Edit access for Finance Admin" }).click();
    await expand("Administration");
    const delegateHelp = drawer().getByRole("button", { name: "About Agent manager", exact: true });
    await delegateHelp.click();
    await (await controlled(delegateHelp)).getByText("Only organization administrators can change this.", { exact: false }).waitFor();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await go("/agents/support/access");
    await page.getByText("Agent not found").waitFor();
    await go(`/people/${encodeURIComponent(PRIYA)}`);
    await drawer().getByText("Access by agent").waitFor();
    assert.equal(await drawer().getByRole("button", { name: "Block access" }).count(), 0);
    assert.equal(await page.getByRole("button", { name: "Refresh accounts" }).count(), 0);
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-agent-admin.png"), fullPage: true });
    state.mutations.length = 0;

    step("An agent administrator sees why a blocked user can't be given access, and can't reactivate them");
    // A block carried over by migration keeps their access, so they are listed.
    state.grants.push([TOMAS, "finance", "ledger"]);
    await go(`/people/${encodeURIComponent(TOMAS)}`);
    await drawer().getByText("Blocked. An Administrator can reactivate them.").waitFor();
    assert.equal(await drawer().getByRole("button", { name: "More actions" }).count(), 0);
    await go(`/agents/finance/access?edit=${encodeURIComponent(TOMAS)}`);
    await drawer().getByText("This person is blocked", { exact: true }).waitFor();
    assert.equal(await drawer().getByRole("link", { name: "View user" }).count(), 0);
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.grants = state.grants.filter(([s]) => s !== TOMAS);
    assert.equal(state.mutations.length, 0);

    // ---- a delegate adds users, within their own access ------------------------------------
    step("A delegate's Add user on an agent locks capabilities they don't hold");
    await go("/agents/finance/access");
    await addUser();
    await expand("Restricted tools");
    assert.equal(await drawer().getByRole("checkbox", { name: /Run payroll/ }).isDisabled(), true);
    await drawer().locator('[data-permission="payroll"]').getByText("Outside your access").waitFor();
    // Manage access from chat is for organization administrators to give.
    await expand("Built-in tools");
    assert.equal(await drawer().getByRole("checkbox", { name: /Manage access from chat/ }).isDisabled(), true);
    await drawer().getByRole("group", { name: "From chat", exact: true })
      .locator('[data-permission="access_tools"]').getByText("Admins only", { exact: true }).waitFor();
    await drawer().locator('[data-permission="workflows_manage"]').getByText("Outside your access").waitFor();
    await group("Built-in tools").click(); // closed again, so "Agent manager" below is unambiguous
    await expand("Administration");
    assert.equal(await drawer().getByRole("checkbox", { name: /Agent manager/ }).isDisabled(), true, "never an administrator");
    // Refused by the server as well, whatever the page allows.
    await assert.rejects(fixture.handle("POST", "/accounts", {}, {
      email: "x@addusers.local", name: "X", password: TYPED_PASSWORD, grants: [{ hub: "finance", permission: "payroll" }],
    }), (e) => e.status === 403);
    await assert.rejects(fixture.handle("POST", "/accounts", {}, {
      email: "x@addusers.local", name: "X", password: TYPED_PASSWORD, grants: [{ hub: "support", permission: "use_hub" }],
    }), (e) => e.status === 403);
    await drawer().getByRole("button", { name: "Cancel" }).click(); // nothing entered
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("A delegate adds a user on People: only their own capabilities are selectable; the password shows once");
    await go("/people");
    await page.getByRole("button", { name: "Add user" }).click();
    await drawer().getByText("Initial access").waitFor();
    // Each agent is a collapsed section; optional groups inside start collapsed too.
    assert.equal(await group("Finance Assistant").getAttribute("aria-expanded"), "false");
    await expand("Finance Assistant");
    await expand("Restricted tools");
    // Capabilities the delegate does not hold are shown but not selectable.
    assert.equal(await drawer().getByRole("checkbox", { name: /Run payroll/ }).isDisabled(), true);
    await drawer().locator(".capability-row").filter({ hasText: "Run payroll" }).getByText("Outside your access").waitFor();
    // The same list as Edit access: catalog order, and help is a real button.
    assert.deepEqual(
      await controlled(group("Restricted tools")).then((g) => g.locator(".capability-label").allTextContents()),
      ["Read ledger", "Manage invoices", "Run payroll"], "catalog order, not alphabetical");
    const payrollHelp = drawer().getByRole("button", { name: "About Run payroll" });
    await payrollHelp.click();
    assert.equal(await payrollHelp.getAttribute("aria-expanded"), "true");
    await (await controlled(payrollHelp)).getByText("capabilities you hold in this agent", { exact: false }).waitFor();
    await payrollHelp.click();
    await group("Restricted tools").click();
    assert.equal(await headerText("Restricted tools"), "Restricted tools", "nothing selected yet");
    // The same sub-sections appear when creating an account.
    await expand("Built-in tools");
    const newTools = await controlled(group("Built-in tools"));
    assert.deepEqual(await newTools.getByRole("heading", { level: 4 }).allTextContents(), ["From chat", "Workflows"]);
    await newTools.getByRole("group", { name: "Workflows", exact: true }).getByRole("checkbox", { name: /See workflows and runs/ }).waitFor();
    await newTools.getByRole("group", { name: "From chat", exact: true })
      .locator(".capability-row").filter({ hasText: "Manage access from chat" }).getByText("Admins only").waitFor();
    await group("Built-in tools").click();
    assert.equal(await drawer().getByRole("checkbox", { name: /Use this agent/ }).isDisabled(), false);
    await drawer().getByRole("textbox", { name: "Email address" }).fill("new.person@addusers.local");
    await drawer().getByRole("textbox", { name: "Name" }).fill("New Person");
    await drawer().getByRole("button", { name: "Generate" }).click();
    const generated = await page.locator("#account-password").inputValue();
    assert.ok(generated.length >= 16, "a generated password is filled in");
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).check();
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByText("Finance Assistant: Use this agent").waitFor();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("New Person · new.person@addusers.local").waitFor();
    assert.equal(await page.locator("#one-time-password").inputValue(), generated);
    assert.deepEqual(state.mutations, [{
      endpoint: "/accounts", email: "new.person@addusers.local", name: "New Person", sign_in: "password",
      password: generated, grants: [{ hub: "finance", permission: USE_HUB_PERM }],
    }]);
    await drawer().getByRole("button", { name: "Done" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("On People, a duplicate gets the access chosen, and an agent administrator can open their profile");
    state.chatOnly.set("ravi.menon@example.org", "Ravi Menon"); // already in the chat app
    await page.getByRole("button", { name: "Add user" }).click();
    await drawer().getByRole("textbox", { name: "Email address" }).fill("ravi.menon@example.org");
    await drawer().getByRole("textbox", { name: "Name" }).fill("Ravi");
    await page.locator("#account-password").fill(TYPED_PASSWORD);
    await expand("Finance Assistant");
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).check();
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("Ravi Menon already had an account and now has access").waitFor();
    await drawer().getByText("Access: Finance Assistant.", { exact: false }).waitFor();
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts", "/accounts/grant"]);
    assert.deepEqual(state.mutations[1].grants, [{ hub: "finance", permission: USE_HUB_PERM }], "exactly the access reviewed");
    assert.ok(!state.accountsCreated.includes("ravi.menon@example.org"));
    // They now hold access in the manager's agent, so the profile opens.
    await drawer().getByRole("link", { name: "View profile" }).click();
    assert.equal(await hash(), "#/people/ravi.menon%40example.org");
    await drawer().getByText("Access by agent").waitFor();
    // And so does the profile link in the agent's own access list.
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Ravi Menon" }).click();
    assert.equal(await drawer().getByRole("link", { name: "View profile" }).getAttribute("href"), "#/people/ravi.menon%40example.org");
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("Access saved in one agent but not another says which, and offers only the rest");
    state.role = "org";
    await page.reload();
    await go("/people");
    state.chatOnly.set("ola.berg@example.org", "Ola Berg");
    state.grantFault = "partial";
    await page.getByRole("button", { name: "Add user" }).click();
    await drawer().getByRole("textbox", { name: "Email address" }).fill("ola.berg@example.org");
    await drawer().getByRole("textbox", { name: "Name" }).fill("Ola");
    await page.locator("#account-password").fill(TYPED_PASSWORD);
    for (const agent of ["Finance Assistant", "Support Assistant"]) {
      await expand(agent);
      await (await controlled(group(agent))).getByRole("checkbox", { name: /Use this agent/ }).check();
    }
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("Access wasn’t granted everywhere").waitFor();
    assert.equal(await drawer().getByText("Nothing was changed", { exact: false }).count(), 0);
    assert.equal(await drawer().getByRole("link", { name: "Give access in Finance Assistant" }).count(), 0, "already given");
    await drawer().getByRole("link", { name: "Give access in Support Assistant" }).waitFor();
    await drawer().getByRole("button", { name: "Cancel" }).click();
    await drawer().waitFor({ state: "hidden" });
    state.mutations.length = 0;

    step("As an administrator, a duplicate names the person, says why and opens their details");
    state.role = "org";
    await page.reload(); // a role change is a fresh session
    await go("/people");
    await page.getByRole("button", { name: "Add user" }).click();
    await drawer().getByRole("textbox", { name: "Email address" }).fill("meilin.chen@example.org");
    await drawer().getByRole("textbox", { name: "Name" }).fill("Mei Lin");
    await page.locator("#account-password").fill(TYPED_PASSWORD);
    await expand("Support Assistant");
    await drawer().getByRole("checkbox", { name: /Use this agent/ }).check();
    await drawer().getByRole("button", { name: "Review" }).click();
    await drawer().getByRole("button", { name: "Create account" }).click();
    await drawer().getByText("meilin.chen@example.org is awaiting approval").waitFor();
    // Awaiting approval (409 pending): the server's reason, not a fixed text.
    await drawer().getByText("This person already signed up and is awaiting approval. Approve the account (here, or under People), then give access.").waitFor();
    assert.equal(
      await drawer().getByRole("link", { name: "Give access in Support Assistant" }).getAttribute("href"),
      "#/agents/support/access?edit=meilin.chen%40example.org",
    );
    await drawer().getByRole("link", { name: "Edit this user" }).waitFor();
    await drawer().getByRole("link", { name: "View user" }).click();
    assert.equal(await hash(), "#/people/meilin.chen%40example.org");
    await drawer().getByText("Mei Lin Chen").first().waitFor();
    assert.deepEqual(state.mutations.map((m) => m.endpoint), ["/accounts"], "nothing but the refused create");
    state.role = "hub";
    await page.reload(); // back to the agent administrator
    state.mutations.length = 0;

    step("A change proposed from chat is confirmed on its own page, exactly as proposed");
    const now = Math.floor(Date.now() / 1000);
    const changeRequest = {
      id: "req_abcdefghijklmnopqrstu", status: "pending", kind: "access", hub: "finance",
      hub_name: "Finance Assistant", target: PRIYA, surface: "whatsapp", created: now - 60,
      expires: now + 840, decided: null, plan_hash: "plan-hash-1", result: null, problem: null,
      plan: { kind: "access", hub: "finance", subject: PRIYA, grant: ["invoices"], revoke: [] },
      summary: "For priya in finance: allow Manage invoices.",
      labels: Object.fromEntries(state.catalogs.finance.map((p) => [p.permission, p])),
      current: [USE_HUB_PERM, "ledger"],
    };
    const confirmCalls = [];
    let confirmAnswer = null; // set: what the server answers instead
    const changeRoute = async (route) => {
      const u = new URL(route.request().url());
      if (route.request().method() === "GET") return route.fulfill({ json: changeRequest });
      confirmCalls.push({ path: u.pathname, body: route.request().postDataJSON() });
      if (confirmAnswer?.status) return route.fulfill(confirmAnswer);
      changeRequest.status = u.pathname.endsWith("/confirm") ? "confirmed" : "rejected";
      return route.fulfill(confirmAnswer ?? { json: { id: changeRequest.id, status: changeRequest.status, result: {} } });
    };
    await context.route(`${ORIGIN}/portal/api/change-requests/**`, changeRoute);
    await go(`/confirm/${changeRequest.id}`);
    await page.getByRole("heading", { name: "Change access", level: 1 }).waitFor();
    await page.getByText("Proposed from WhatsApp", { exact: false }).waitFor();
    await page.getByText("Manage invoices", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Apply change" }).click();
    await page.getByText("Access updated").waitFor();
    assert.deepEqual(confirmCalls[0], {
      path: `/portal/api/change-requests/${changeRequest.id}/confirm`,
      body: { plan_hash: "plan-hash-1" },
    });
    assert.equal(await page.getByRole("button", { name: "Apply change" }).count(), 0);

    step("A new user proposed from chat needs no password where everyone signs in with Google");
    Object.assign(changeRequest, {
      id: "req_bcdefghijklmnopqrstuv", status: "pending", kind: "account", target: "kai@example.org",
      plan_hash: "plan-hash-2", current: [], summary: "Create kai@example.org.",
      plan: { kind: "account", hub: "finance", email: "kai@example.org", name: "Kai Moreno", grant: ["invoices"] },
    });
    state.signIn = { password: false, google: true, method: "google" };
    await go(`/confirm/${changeRequest.id}`);
    await page.reload();
    await page.getByText("There is no password to set or share", { exact: false }).waitFor();
    assert.equal(await page.locator("#confirm-password").count(), 0);
    await page.getByRole("button", { name: "Create account" }).click();
    await page.getByText("Kai Moreno can now sign in with Google as kai@example.org.", { exact: false }).waitFor();
    assert.deepEqual(confirmCalls[1].body, { plan_hash: "plan-hash-2" });

    step("The confirm page follows the sign-in setting when it changes while the page is open");
    // Turned off after the page was opened: the account came with a link to share.
    changeRequest.status = "pending";
    confirmAnswer = { json: { status: "confirmed", result: {}, link: "/auth/link/late-token", expires_at: now + 3600 } };
    await page.reload();
    await page.getByRole("button", { name: "Create account" }).click();
    await page.getByText("Kai Moreno needs the link below to sign in.", { exact: false }).waitFor();
    assert.match(await page.locator("#one-time-link").inputValue(), /late-token$/);
    assert.equal(await page.getByText("can now sign in with Google", { exact: false }).count(), 0);
    // Turned on after the page was opened: refused, and the page moves to Google.
    changeRequest.status = "pending";
    state.signIn = { password: true, google: true };
    confirmAnswer = { status: 409, json: { code: "google_sign_in", detail: "People here sign in with Google." } };
    await page.reload();
    await page.locator("#confirm-password").fill("a long enough password");
    await page.getByRole("button", { name: "Create account" }).click();
    await page.getByText("so this account needs no password", { exact: false }).waitFor();
    assert.equal(await page.locator("#confirm-password").count(), 0);
    confirmAnswer = null;
    await page.getByRole("button", { name: "Create account" }).click();
    await page.getByText("Kai Moreno can now sign in with Google as kai@example.org.", { exact: false }).waitFor();
    assert.deepEqual(confirmCalls.at(-1).body, { plan_hash: "plan-hash-2" });
    state.signIn = { password: true, google: false };
    await context.unroute(`${ORIGIN}/portal/api/change-requests/**`, changeRoute);
    state.mutations.length = 0;

    // ---- mobile -------------------------------------------------------------------------------
    step("On a phone the agents list fits and the access editor is usable");
    state.role = "org";
    await page.reload(); // back to a full org-admin session
    await page.setViewportSize({ width: 390, height: 844 });
    await go("/usage");
    await page.getByRole("list", { name: "Totals" }).getByText("Messages", { exact: true }).waitFor();
    assert.equal(await page.getByRole("list", { name: "Totals" }).getByRole("listitem").count(), 6);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "Mobile dashboard has no horizontal overflow");
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-overview-mobile.png"), fullPage: true });
    await go("/agents/finance/access");
    await page.getByRole("button", { name: "Edit access for Priya Natarajan" }).click();
    await expand("Restricted tools");
    await drawer().getByRole("checkbox", { name: /Read ledger/ }).waitFor();
    await page.screenshot({ path: path.join(shots, "hubzoid-portal-mobile-editor.png") });
    await drawer().getByRole("button", { name: "Cancel" }).click();

    step("On a touch screen, groups and help open by tapping");
    const touchCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const tpage = await touchCtx.newPage();
    await touchCtx.route(`${ORIGIN}/**`, serve());
    await tpage.goto(`${ORIGIN}/settings#/agents/finance/access`);
    await tpage.getByRole("button", { name: "Edit access for Priya Natarajan" }).tap();
    const tdrawer = tpage.locator(".ant-drawer-section[role=dialog]");
    const ttoggle = tdrawer.getByRole("button", { name: /^Restricted tools/ });
    await ttoggle.tap();
    assert.equal(await ttoggle.getAttribute("aria-expanded"), "true");
    const thelp = tdrawer.getByRole("button", { name: "About Read ledger" });
    await thelp.tap();
    assert.equal(await thelp.getAttribute("aria-expanded"), "true");
    await tpage.locator(`[id="${await thelp.getAttribute("aria-controls")}"]`).getByText("View accounting entries and balances.").waitFor();
    await touchCtx.close();
    await page.setViewportSize({ width: 1440, height: 950 });

    // ---- signed out or expired ----------------------------------------------------------------
    step("An expired session offers Sign in that returns to the same Console page");
    await go("/agents/finance/activity");
    await page.getByText("allowed").first().waitFor();
    state.role = "none"; // the session expires while the Console is open
    await go("/activity");
    await page.getByText("Couldn’t load this view").waitFor();
    await page.getByText("Sign in to continue.").waitFor();
    assert.equal(await page.getByRole("button", { name: "Try again" }).count(), 0, "signed out: Sign in is the one way on");
    assert.equal(await page.getByRole("link", { name: "Sign in", exact: true }).getAttribute("href"),
      `/auth?redirect=${encodeURIComponent("/settings#/activity")}`);
    // Signed out of the chat app itself, the app's own sign-in takes over (app tests).
    state.role = "org";

    assert.deepEqual(errors, [], "no console or page errors");
    console.log(`\nPASS: ${steps.length} journeys`);
  } catch (error) {
    if (diagnosticPage) {
      fs.writeFileSync(path.join(shots, "hubzoid-journey-failure.html"), await diagnosticPage.content());
      await diagnosticPage.screenshot({ path: path.join(shots, "hubzoid-journey-failure.png") });
    }
    throw error;
  } finally {
    await browser.close();
    await host.close();
  }
})().catch((error) => {
  console.error(`\nFAIL at: ${steps[steps.length - 1]}\n`, error);
  process.exit(1);
});
