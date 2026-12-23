// Real Claude Code and Codex against a running Hubzoid, driven only by what
// Settings > Assistants shows: each command is read off the page and run as
// printed (in a throwaway HOME / CODEX_HOME), and the sign-in link the client
// prints is opened and allowed in the browser, as a person would. Opt-in: it
// needs the real CLIs and a hub run with sign-in off on this computer, and
// skips a client that is not installed.
//
//   hubzoid run ./my-hub --no-open --port 3080           (in another terminal)
//   ASSISTANTS_BASE=http://127.0.0.1:3080 node tests/app-assistants-clients.cjs
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const BASE = (process.env.ASSISTANTS_BASE || "http://127.0.0.1:3080").replace(/\/$/, "");
const WORK = fs.mkdtempSync(path.join(os.homedir(), ".hz-assistants-clients-"));
const plain = (s) => s.replace(/\x1b\]8;;[^\x07]*\x07/g, "").replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, "");
const has = (bin) => spawnSync(bin, ["--version"], { encoding: "utf8" }).status === 0;

/** Runs one command under a pseudo-terminal; allows the sign-in it starts. */
function run(command, env, page, log) {
  return new Promise((resolve) => {
    fs.writeFileSync(log, "");
    const proc = spawn("script", ["-qfc", command, log], { env: { ...process.env, ...env }, stdio: "ignore" });
    let code = null;
    proc.on("exit", (c) => (code = c));
    (async () => {
      let allowed = false;
      for (let i = 0; i < 360 && code === null; i++) {
        await new Promise((r) => setTimeout(r, 250));
        const link = !allowed && plain(fs.readFileSync(log, "utf8")).match(/https?:\/\/\S+\/oauth\/authorize\?[^\s"'<>\x07\x1b]+/);
        if (link) {
          allowed = true;
          await page.goto(link[0]);
          await page.getByRole("button", { name: "Allow connection" }).click();
        }
      }
      if (code === null) proc.kill();
      resolve({ code, allowed, out: plain(fs.readFileSync(log, "utf8")) });
    })();
  });
}

(async () => {
  const browser = await chromium.launch();
  try {
    const page = await (await browser.newContext()).newPage();
    const commands = async (tab) => {
      await page.goto(`${BASE}/settings#/me/assistants`);
      await page.getByLabel("MCP address").waitFor();
      await page.getByRole("tab", { name: tab, exact: true }).click();
      return page.getByTestId("assistant-command").locator("code").allInnerTexts();
    };
    const clients = [
      { tab: "Claude Code", bin: "claude", env: { HOME: path.join(WORK, "claude") } },
      // Codex's add command starts the sign-in; its login command is the fallback.
      { tab: "Codex", bin: "codex", env: { CODEX_HOME: path.join(WORK, "codex") }, only: 1 },
    ];
    let ran = 0;
    for (const c of clients) {
      if (!has(c.bin)) {
        console.log(`${c.tab}: not installed, skipped`);
        continue;
      }
      for (const dir of Object.values(c.env)) fs.mkdirSync(dir, { recursive: true });
      const env = { ...c.env, BROWSER: "/bin/false" };
      const version = spawnSync(c.bin, ["--version"], { encoding: "utf8" }).stdout.trim();
      const shown = await commands(c.tab);
      let allowed = false;
      for (const [i, command] of shown.slice(0, c.only ?? shown.length).entries()) {
        const login = c.bin === "claude" && / mcp login /.test(command) ? `${command} --no-browser` : command;
        const r = await run(login, env, page, path.join(WORK, `${c.bin}-${i}.log`));
        assert.equal(r.code, 0, `${c.tab}: ${command}\n${r.out}`);
        allowed ||= r.allowed;
      }
      assert.ok(allowed, `${c.tab}: a sign-in was allowed`);
      const list = spawnSync(c.bin, ["mcp", "list"], { encoding: "utf8", env: { ...process.env, ...env } }).stdout;
      assert.match(list, c.bin === "claude" ? /Connected/ : /OAuth/, `${c.tab} lists the agent as signed in:\n${list}`);
      console.log(`${c.tab} (${version}): signed in from the page's commands`);
      ran++;
    }
    assert.ok(ran > 0, "neither Claude Code nor Codex is installed");
  } finally {
    await browser.close();
    fs.rmSync(WORK, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
