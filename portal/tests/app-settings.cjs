// Focus/navigation regressions after lazy-loading the embedded Console CSS.
// Uses synthetic accounts and the existing local OAuth fixture, never Google.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { createApp, PASSWORD } = require("./app-fixture-server.cjs");

(async () => {
  const fixture = createApp({ mode: "accounts" });
  const dev = process.env.APP_DEV ? await require("./app-dev-server.cjs").attachDev(fixture) : null;
  const base = `http://127.0.0.1:${await fixture.listen(0)}`;
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({ viewport: { width: 1470, height: 860 }, serviceWorkers: "block" });
    const page = await context.newPage();
    await page.goto(`${base}/auth`);
    await page.getByLabel("Email", { exact: true }).fill("ada@example.com");
    await page.getByLabel("Password", { exact: true }).fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await page.waitForURL(`${base}/`);
    // A work item link from chat or a card (/settings#/me/work/<agent>/<item>)
    // opens the item in Inbox › My work, on a first load and from an open
    // Settings page, never Account › Profile.
    const myWork = async (item) => {
      await page.waitForURL(`${base}/inbox?tab=work&hub=finance&item=${item}#/me/work/finance/${item}`);
      const tab = page.getByRole("navigation", { name: "Inbox" }).getByRole("button", { name: "My work", exact: true });
      assert.equal(await tab.getAttribute("aria-current"), "page");
      assert.equal(await page.getByTestId("settings").count(), 0);
    };
    await page.goto(`${base}/settings#/me/work/finance/wi_1`);
    await myWork("wi_1");
    await page.goto(`${base}/settings#/me/profile`);
    await page.getByLabel("Display name").waitFor();
    await page.evaluate(() => { location.hash = "#/me/work/finance/wi_2"; });
    await myWork("wi_2");
    await page.goto(`${base}/settings#/me/profile`);
    await page.getByLabel("Display name").waitFor();
    const sections = page.locator(".hz-set-nav");
    assert.equal(await sections.getByRole("link", { name: "Account", exact: true }).count(), 1);
    assert.equal(await sections.getByRole("link", { name: "Appearance", exact: true }).count(), 0);
    await page.getByRole("navigation", { name: "Account" }).getByRole("link", { name: "Appearance", exact: true }).click();
    await page.getByRole("radio", { name: "Dark", exact: true }).click();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    // A group is found by its own name; a page in a group says which.
    await page.getByLabel("Search settings").fill("account");
    await sections.getByRole("link", { name: "Account", exact: true }).waitFor();
    await page.getByLabel("Search settings").fill("name");
    await sections.getByRole("link", { name: "Account › Profile", exact: true }).click();
    await page.getByLabel("Display name").fill("Ada Review");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await page.getByText("Name saved.").waitFor();
    assert.equal(fixture.state.users.find((u) => u.email === "ada@example.com").name, "Ada Review");
    await page.getByLabel("Search settings").fill("no-such-preference");
    await page.getByText(/No settings match/).waitFor();
    await page.getByLabel("Search settings").fill("");
    // Manage (HUB-140 settings plan): a few destinations; a group of pages shows them as tabs.
    for (const name of ["Agents", "Activity", "Team schedules", "People", "Usage", "Organization"])
      assert.equal(await sections.getByRole("link", { name, exact: true }).count(), 1, `${name} is in the Settings nav`);
    await sections.getByRole("link", { name: "Organization", exact: true }).click();
    await page.locator(".console-embed").waitFor({timeout: 60000});
    const org = page.getByRole("navigation", { name: "Organization", exact: true });
    await org.getByRole("link", { name: "Brand", exact: true }).click();
    await page.waitForURL(/#\/settings\/appearance$/);
    await org.getByRole("link", { name: "Health", exact: true }).waitFor();
    assert.equal(await sections.getByRole("link", { name: "Health", exact: true }).count(), 0);
    await sections.getByRole("link", { name: "Agents", exact: true }).click();
    await page.getByRole("table", { name: "Agents", exact: true }).waitFor();
    assert.equal(await page.getByRole("list", { name: "Totals", exact: true }).count(), 0);
    await sections.getByRole("link", { name: "Usage", exact: true }).click();
    await page.getByRole("list", { name: "Totals", exact: true }).waitFor();
    // Every section follows the period: the agent rows like the totals (the
    // fixture scales finance's 48 messages by 6 for 7 days, 1 for 24 hours, 22 for 30 days).
    const agentsUse = (label) => page.getByRole("region", { name: `By agent, last ${label}` }).getByRole("row").filter({ hasText: "Finance" });
    await agentsUse("7 days").getByText("288", { exact: true }).waitFor();
    for (const [label, messages, chats] of [["24 hours", "48", "42"], ["30 days", "1,056", "924"], ["7 days", "288", "252"]]) {
      await page.locator(".hz-usage-head .ant-segmented-item").filter({ hasText: label }).click();
      await agentsUse(label).getByText(messages, { exact: true }).waitFor();
      await page.getByRole("list", { name: "Totals" }).getByText(`Across ${chats} conversations`).waitFor();
    }
    // A row opens the agent's monthly limits as fields.
    await agentsUse("7 days").click();
    await page.getByRole("button", { name: "Save limits" }).waitFor();
    // Settings' Agents list has no period control and says "30 days", so a
    // period in the address must not change its numbers (finance: 12 chats x 22).
    await page.goto(`${base}/settings#/agents?period=24h`);
    const financeRow = page.getByRole("table", { name: "Agents", exact: true }).getByRole("row").filter({ hasText: "Finance" });
    await financeRow.getByRole("cell", { name: "264", exact: true }).waitFor();
    await page.getByRole("table", { name: "Agents", exact: true }).getByRole("columnheader", { name: "Errors, 30 days" }).waitFor();
    await financeRow.getByRole("cell", { name: "44", exact: true }).waitFor();          // 2 errors x 22
    await page.goto(`${base}/settings#/usage`);
    await page.getByRole("list", { name: "Totals", exact: true }).waitFor();
    await page.setViewportSize({ width: 1172, height: 740 });
    await sections.getByRole("link", { name: "People", exact: true }).click();
    await page.locator(".person-cell").first().waitFor();
    const identities = await page.locator(".person-cell").evaluateAll((cells) => cells.map((cell) => ({
      width: cell.getBoundingClientRect().width,
      left: cell.getBoundingClientRect().left,
      avatarRight: cell.parentElement.previousElementSibling.getBoundingClientRect().right,
    })));
    assert.ok(identities.every((cell) => cell.width >= 170 && cell.left >= cell.avatarRight + 5), "person names and avatars do not overlap in embedded Settings");
    await page.goto(`${base}/settings#/agents/finance/access`);
    await page.getByRole("list", { name: "Access to Finance Assistant", exact: true }).waitFor();
    const agentNav = page.getByRole("navigation", { name: "Agent sections" });
    const runsLink = agentNav.getByRole("link", { name: "Workflows", exact: true });
    await runsLink.focus();
    await page.keyboard.press("Enter");
    await page.locator(".hz-workflow-table").waitFor();
    assert.equal(await runsLink.getAttribute("aria-current"), "page");
    await page.setViewportSize({ width: 390, height: 844 });
    const workflowRows = page.locator(".hz-workflow-table tbody tr:not(.ant-table-measure-row)");
    const actionBounds = await workflowRows.first().getByRole("button", { name: "Run now", exact: true }).boundingBox();
    assert.ok(actionBounds && actionBounds.x >= 0 && actionBounds.x + actionBounds.width <= 390, "workflow actions fit without horizontal scrolling");
    await agentNav.getByRole("link", { name: "Access", exact: true }).click();
    // A person's whole row opens their access to this agent.
    const editAccess = page.locator(".hz-access-list li.hz-row-link").filter({ has: page.getByRole("button", { name: /^Edit access for/ }) }).first();
    await editAccess.waitFor();
    const editBounds = await editAccess.boundingBox();
    assert.ok(editBounds && editBounds.x + editBounds.width <= 390 && editBounds.height >= 44, "access actions are reachable on phones");
    await page.setViewportSize({ width: 1172, height: 740 });
    // Navigate within the app: the lazy Console stylesheet must remain loaded.
    await page.locator(".hz-set-backlink").click();
    const input = page.getByRole("textbox", { name: /^Message / });
    await input.waitFor();
    await input.focus();
    assert.equal(await input.evaluate((el) => getComputedStyle(el).outlineStyle), "none");
    assert.equal(await page.locator(".hz-composer").evaluate((el) => getComputedStyle(el).outlineStyle), "solid");
    await page.keyboard.press("Control+k");
    const search = page.locator(".hz-search-input input");
    await search.waitFor();
    await search.focus();
    assert.equal(await search.evaluate((el) => getComputedStyle(el).outlineStyle), "none");
    assert.equal(await page.locator(".hz-search-input").evaluate((el) => getComputedStyle(el).outlineStyle), "solid");
    await page.keyboard.press("Escape");
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${base}/settings#/me/profile`);
    await page.getByLabel("Display name").waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.ok((await page.getByLabel("Display name").boundingBox()).height >= 44);
    await page.locator(".hz-set-back").click();
    await sections.getByRole("link", { name: "Account", exact: true }).waitFor();

    const guest = await browser.newContext({ serviceWorkers: "block" });
    const oauth = await guest.newPage();
    await oauth.goto(`${base}/auth?redirect=%2Faccount`);
    await oauth.getByRole("link", { name: "Continue with Google" }).click();
    await oauth.getByRole("link", { name: "Cancel", exact: true }).click();
    await oauth.getByText("Sign-in was cancelled. Try again when you're ready.").waitFor();
    await oauth.goto(`${base}/auth?redirect=%2Faccount`);
    await oauth.getByRole("link", { name: "Continue with Google" }).click();
    await oauth.getByRole("link", { name: "sam@example.com", exact: true }).click();
    await oauth.getByLabel("Display name").waitFor();
    await oauth.getByText("sam@example.com", { exact: true }).waitFor();

    // How people sign in: off by default, and turned on only by an
    // administrator who is signed in with Google.
    fixture.state.signInMethod.google = false;
    await page.goto(`${base}/settings#/settings/sign-in`);
    await page.reload();
    const method = page.getByTestId("sign-in-method");
    const everyone = method.getByRole("radio", { name: /^Everyone with Google/ });
    await method.getByText("Google sign-in isn't set up on this server.").waitFor();
    assert.equal(await everyone.isDisabled(), true);
    fixture.state.signInMethod.google = true;
    await page.reload();
    assert.equal(await method.getByRole("radio", { name: /^Each person their own way/ }).isChecked(), true);
    await everyone.check();
    await method.getByRole("button", { name: "Link Google", exact: true }).waitFor();
    fixture.state.signInMethod.linked = true;
    await page.reload();
    await everyone.check();
    await method.getByRole("link", { name: "Sign in with Google", exact: true }).waitFor();
    assert.equal(await method.getByRole("button", { name: "Move everyone to Google" }).count(), 0);
    fixture.state.signInMethod.signed_in_with_google = true;
    await page.reload();
    await everyone.check();
    await method.getByText(/^12 people can use a password today/).waitFor();
    await method.getByText(/^1 person's email is outside/).waitFor();
    if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/method.png` });
    assert.equal(fixture.state.signInMethod.method, "any", "nothing changes before the confirmation");
    await method.getByRole("button", { name: "Move everyone to Google" }).click();
    await page.getByText("Saved.", { exact: true }).waitFor();
    assert.equal(fixture.state.signInMethod.method, "google");
    const newcomer = await (await browser.newContext({ serviceWorkers: "block" })).newPage();
    await newcomer.goto(`${base}/auth`);
    await newcomer.getByRole("link", { name: "Continue with Google" }).waitFor();
    assert.equal(await newcomer.getByLabel("Password", { exact: true }).count(), 0, "no password form");
    if (process.env.SHOTS) await newcomer.screenshot({ path: `${process.env.SHOTS}/signin.png` });
    await newcomer.goto(`${base}/auth/set-password?token=old-link`);
    await newcomer.getByText(/^People here sign in with Google now/).waitFor();
    if (process.env.SHOTS) await newcomer.screenshot({ path: `${process.env.SHOTS}/link.png` });
    // Going back asks first too, and says who keeps Google.
    fixture.state.signInMethod.google_only = 3;
    await page.reload();
    const own = method.getByRole("radio", { name: /^Each person their own way/ });
    await own.check();
    await method.getByText("Let each person sign in their own way?", { exact: true }).waitFor();
    await method.getByText(/^3 people have no password now and keep signing in with Google/).waitFor();
    if (process.env.SHOTS) await page.screenshot({ path: `${process.env.SHOTS}/back.png` });
    assert.equal(fixture.state.signInMethod.method, "google", "nothing changes before the confirmation");
    await method.getByRole("button", { name: "Cancel", exact: true }).click();
    await everyone.isChecked().then((on) => assert.equal(on, true, "Cancel keeps Google"));
    await own.check();
    await method.getByRole("button", { name: "Let each person choose", exact: true }).click();
    await page.getByText("Saved.", { exact: true }).waitFor();
    await own.isChecked().then((on) => assert.equal(on, true));
    assert.equal(fixture.state.signInMethod.method, "any");
    await newcomer.goto(`${base}/auth`);
    await newcomer.getByLabel("Password", { exact: true }).waitFor();
    console.log("Settings destinations and tabs, profile save, focus after Console, phone layout and fixture OAuth and the sign-in setting passed.");
  } finally {
    await browser.close();
    await dev?.close();
    await fixture.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
