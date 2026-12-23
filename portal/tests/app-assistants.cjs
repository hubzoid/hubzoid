// Settings > Assistants (pages/AssistantsPage.tsx): where it sits in the
// Personal list, the agent's real MCP address from its own server, the copy
// buttons, the steps for Claude Code, Codex and Claude (with keyboard tabs),
// what an address on this computer says, MCP off for someone who uses the
// agent and for someone who manages it, nothing shown on 404, a phone width,
// and no axe violations in light and dark. The endpoint is mocked with the
// contract's JSON (hubzoid.mcp_connect_routes); the rest is the in-memory
// fixture. Screenshots go to $APP_SHOTS when it is set.
//   node tests/app-assistants.cjs
const { chromium } = require("playwright");
const { AxeBuilder } = require("@axe-core/playwright");
const assert = require("node:assert/strict");
const { mkdirSync } = require("node:fs");
const { createApp, PASSWORD } = require("./app-fixture-server.cjs");

const ON = {
  enabled: true, name: "demo-hub", manage: false, remote: true,
  url: "https://hub.example.com/b/demo-hub/mcp",
  connections: "https://hub.example.com/b/demo-hub/mcp/oauth/connections",
};
const LOCAL = {
  enabled: true, name: "demo-hub", manage: true, remote: false,
  url: "http://127.0.0.1:3080/mcp", connections: "http://127.0.0.1:3080/mcp/oauth/connections",
};
const OFF = { enabled: false, name: "finance", manage: false };
const OFF_MANAGER = { enabled: false, name: "finance", manage: true };

(async () => {
  const fixture = createApp({ mode: "accounts" });
  const base = `http://127.0.0.1:${await fixture.listen(0)}`;
  const shots = process.env.APP_SHOTS;
  if (shots) mkdirSync(shots, { recursive: true });
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, serviceWorkers: "block" });
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: base });
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));
    const answers = { "demo-hub": { status: 200, body: ON }, finance: { status: 200, body: OFF } };
    const asked = [];
    const held = {}; // hub -> a promise the next answer for it waits on
    await page.route("**/api/hubs/*/mcp", async (route) => {
      const hub = decodeURIComponent(new URL(route.request().url()).pathname.split("/")[3]);
      asked.push(hub);
      if (held[hub]) await held[hub];
      const a = answers[hub] ?? { status: 404, body: { detail: { code: "not_found", message: "Not found." } } };
      await route.fulfill({ status: a.status, contentType: "application/json", body: JSON.stringify(a.body) });
    });
    const shot = async (name) => shots && page.screenshot({ path: `${shots}/${name}.png`, fullPage: true });
    const axe = async (what) => {
      const result = await new AxeBuilder({ page }).include('[data-testid="assistants-page"]').analyze();
      assert.deepEqual(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(" ")}`), [], `axe, ${what}`);
    };

    // Someone who only uses agents: Assistants is in Personal, after Connected accounts.
    await page.goto(`${base}/auth`);
    await page.getByLabel("Email", { exact: true }).fill("sam@example.com");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await page.waitForURL(`${base}/`);
    await page.goto(`${base}/settings#/me/profile`);
    const nav = page.locator(".hz-set-nav");
    await nav.getByRole("link", { name: "Assistants", exact: true }).waitFor();
    const order = await nav.getByRole("link").allInnerTexts();
    const at = order.findIndex((n) => n.trim() === "Assistants");
    assert.equal(order[at - 1].trim(), "Connected accounts", "Assistants follows Connected accounts");
    await page.getByLabel("Search settings").fill("codex");
    await nav.getByRole("link", { name: "Assistants", exact: true }).click();
    await page.getByLabel("Search settings").fill("");
    await page.waitForURL(`${base}/settings#/me/assistants`);

    // The address the agent's own server gave, ready to copy.
    const panel = page.getByTestId("assistants-page");
    await page.getByRole("heading", { name: "Assistants", exact: true }).waitFor();
    await panel.getByTestId("mcp-status").getByText("Ready to connect").waitFor();
    assert.equal(await page.getByLabel("MCP address").inputValue(), ON.url);
    assert.ok(asked.includes("demo-hub"), "asked the agent's own server, by its hub");
    await page.getByRole("button", { name: "Copy address" }).click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), ON.url);
    await page.getByText("The same address for everyone").waitFor();
    assert.equal(await page.getByTestId("mcp-connections").getAttribute("href"), ON.connections);

    // Claude Code first: the command to add it, then sign-in, then Allow connection.
    const tabs = page.getByRole("tablist", { name: "How to connect" });
    assert.deepEqual((await tabs.getByRole("tab").allInnerTexts()).map((s) => s.trim()), ["Claude Code", "Codex", "Claude", "Other"]);
    const steps = page.getByTestId("assistant-panel");
    const commands = () => steps.getByTestId("assistant-command").locator("code").allInnerTexts();
    assert.deepEqual(await commands(), [`claude mcp add --transport http --scope user demo-hub ${ON.url}`, "claude mcp login demo-hub"]);
    await steps.getByText("Allow connection").waitFor();
    await steps.getByRole("button", { name: "Copy the command that adds the agent" }).click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), `claude mcp add --transport http --scope user demo-hub ${ON.url}`);
    await shot("light-claude-code");
    await axe("light");

    // Arrow keys move between assistants and keep focus on the tab.
    await tabs.getByRole("tab", { name: "Claude Code" }).focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await tabs.getByRole("tab", { name: "Codex" }).getAttribute("aria-selected"), "true");
    assert.ok(await tabs.getByRole("tab", { name: "Codex" }).evaluate((el) => el === document.activeElement));
    assert.deepEqual(await commands(), [`codex mcp add demo-hub --url ${ON.url}`, "codex mcp login demo-hub"]);
    await steps.getByText("Codex then opens your browser to sign in").waitFor();
    await page.keyboard.press("ArrowRight");
    assert.equal(await steps.getByTestId("assistant-command").count(), 0, "Claude needs no terminal");
    await steps.getByText("automatic registration").waitFor();
    assert.equal(await steps.getByRole("link", { name: /Open Connectors/ }).getAttribute("href"), "https://claude.ai/customize/connectors");
    await page.keyboard.press("ArrowRight");
    await steps.getByText("Other assistants can use the address above").waitFor();
    await page.keyboard.press("ArrowRight");
    assert.equal(await tabs.getByRole("tab", { name: "Claude Code" }).getAttribute("aria-selected"), "true", "wraps around");

    // MCP off for someone who uses the agent: no address, who can turn it on.
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    await panel.getByTestId("mcp-off").getByText("Finance Assistant can't be used from an assistant yet").waitFor();
    await panel.getByTestId("mcp-status").getByText("Not turned on").waitFor();
    assert.equal(await page.getByLabel("MCP address").count(), 0, "no address when MCP is off");
    assert.equal(await panel.getByText("MCP_SERVER").count(), 0, "no settings for someone who can't change them");
    await shot("light-off");

    // Someone who manages the agent learns how to turn it on.
    answers.finance = { status: 200, body: OFF_MANAGER };
    await page.reload();
    await page.getByLabel("MCP address").waitFor(); // the first agent again
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    await panel.getByTestId("mcp-off-manage").getByText("MCP is off for Finance Assistant").waitFor();
    await panel.getByTestId("mcp-off-manage").getByText(/MCP_SERVER=true\s+MCP_PUBLIC_URL=https:/).waitFor();
    await panel.getByText("A plain-HTTP network address doesn't work").waitFor();
    await panel.getByRole("link", { name: /How to set up MCP/ }).waitFor();
    await shot("light-off-manager");

    // An agent this person may not connect to (404): nothing to copy.
    delete answers.finance;
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await page.getByLabel("MCP address").waitFor();
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    await panel.getByText("This agent isn't available to connect.").waitFor();
    assert.equal(await panel.getByText("can't be used from an assistant yet").count(), 0, "a 404 is not MCP being off");
    assert.equal(await page.getByLabel("MCP address").count(), 0);

    // Switching agents never shows an older answer, even one for the same agent:
    // back to Hubzoid Guide while Finance and the new Guide answer are still coming.
    answers.finance = { status: 200, body: OFF };
    let releaseFinance, releaseGuide;
    held.finance = new Promise((r) => (releaseFinance = r));
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await page.getByLabel("MCP address").waitFor();
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    held["demo-hub"] = new Promise((r) => (releaseGuide = r));
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await page.waitForTimeout(400);
    assert.equal(await page.getByLabel("MCP address").count(), 0, "no address while the agent's own answer is coming");
    assert.equal(await panel.getByTestId("mcp-status").count(), 0);
    delete held.finance;
    delete held["demo-hub"];
    releaseFinance();
    releaseGuide();
    await page.getByLabel("MCP address").waitFor();
    assert.equal(await panel.getByTestId("mcp-off").count(), 0, "Finance's late answer is not shown for the Guide");

    // Sign-in off with an address that isn't this computer's: no address, and why.
    answers["demo-hub"] = { status: 200, body: { enabled: false, name: "demo-hub", manage: true, reason: "sign_in_off" } };
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    await panel.getByTestId("mcp-off").waitFor();
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await panel.getByTestId("mcp-sign-in-off").getByText("HUBZOID_AUTH=true", { exact: false }).waitFor();
    assert.equal(await page.getByLabel("MCP address").count(), 0);

    // An address in brackets (IPv6) is quoted, so the shell passes it as it is.
    answers["demo-hub"] = { status: 200, body: { ...LOCAL, url: "http://[::1]:3080/mcp" } };
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Finance Assistant" }).click();
    await panel.getByTestId("mcp-off").waitFor();
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await page.getByLabel("MCP address").waitFor();
    await steps.getByRole("button", { name: "Copy the command that adds the agent" }).click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()),
      "claude mcp add --transport http --scope user demo-hub 'http://[::1]:3080/mcp'");

    // An address on this computer: says so, and Claude on the web can't reach it.
    answers["demo-hub"] = { status: 200, body: LOCAL };
    await page.getByRole("combobox", { name: "Agent" }).click();
    await page.getByRole("option", { name: "Hubzoid Guide" }).click();
    await page.getByText("This agent runs on this computer").waitFor();
    // The panel takes focus when it has nothing else to (the local Claude tab is only text).
    assert.equal(await steps.getAttribute("tabindex"), "0");
    await tabs.getByRole("tab", { name: "Claude", exact: true }).click();
    await steps.getByText("can't reach an address on this computer").waitFor();
    await tabs.getByRole("tab", { name: "Claude Code" }).click();
    await steps.getByText("Your browser opens Hubzoid. Sign in if asked").waitFor(); // sign-in is on here

    // Dark.
    answers["demo-hub"] = { status: 200, body: ON };
    await page.emulateMedia({ colorScheme: "dark" });
    await page.evaluate(() => localStorage.setItem("hz-theme", "dark"));
    await page.reload();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await page.getByLabel("MCP address").waitFor();
    await tabs.getByRole("tab", { name: "Codex" }).click();
    await shot("dark-codex");
    await axe("dark");

    // A phone: the address and every command fit the screen.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.reload();
    await page.getByLabel("MCP address").waitFor();
    const width = await page.evaluate(() => document.documentElement.scrollWidth);
    assert.ok(width <= 390, `no sideways scrolling on a phone (${width}px)`);
    for (const box of await page.getByTestId("assistant-command").all()) {
      const b = await box.boundingBox();
      assert.ok(b.x >= 0 && b.x + b.width <= 390, "a command stays on screen");
    }
    await shot("dark-phone");

    assert.deepEqual(errors, []);
    console.log("app-assistants: ok");
  } finally {
    await browser.close();
    await fixture.close?.();
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
