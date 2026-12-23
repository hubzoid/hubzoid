// A synthetic deployment behind the portal API. Everything here is invented:
// no customer service is contacted and no real access is changed. The
// handlers mirror hubzoid/portal.py + hubzoid/access/store.py semantics that
// the UI depends on (cascade on use_hub revoke, auto-grant of use_hub, org
// domain '*', last-admin protection, blocked subjects, role scoping), and the
// account service (hubzoid/access/service.py): a duplicate is refused, an
// account created without its access is reported as such, and granting to an
// existing account never creates one.

const ORG = "*";
const EVERYONE = "*";
const USE_HUB = "use_hub";
const MANAGE_ACCESS = "manage_access";

const HOUR = 3600;
const NOW = Math.floor(Date.now() / 1000);
const iso = (secondsAgo) => new Date((NOW - secondsAgo) * 1000).toISOString();

// Mirrors hubzoid/workflows/observe.STATUS_BUCKETS: a UI status filter maps to the
// concrete DBOS states it covers, applied server-side before pagination.
const STATUS_BUCKETS = {
  succeeded: ["SUCCESS"],
  failed: ["ERROR", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"],
  running: ["PENDING", "ENQUEUED", "DELAYED"],
  cancelled: ["CANCELLED"],
};
const KNOWN_STATUSES = new Set([
  "PENDING", "SUCCESS", "ERROR", "MAX_RECOVERY_ATTEMPTS_EXCEEDED", "CANCELLED", "ENQUEUED", "DELAYED",
]);
// Mirrors observe.resolve_statuses: absent → no filter; a supplied but unrecognized
// value is a 422, never silently dropped (which would widen the query).
function resolveStatuses(value) {
  if (!value) return null;
  const tokens = String(value).split(",").map((t) => t.trim()).filter(Boolean);
  if (!tokens.length) return null;
  const out = [];
  for (const t of tokens) {
    if (STATUS_BUCKETS[t]) out.push(...STATUS_BUCKETS[t]);
    else if (KNOWN_STATUSES.has(t.toUpperCase())) out.push(t.toUpperCase());
    else throw error(422, "Unknown run status filter. Use succeeded, failed, running or cancelled.");
  }
  return [...new Set(out)];
}

function createFixture() {
  const state = {
    role: "org", // 'org' | 'hub' | 'user' | 'none' (signed out)
    viewer: "admin@example.org",
    mutations: [], // every POST body, in order
    delays: {}, // endpoint -> ms (e.g. { "/access": 700 })
    failNext: null, // { match: (endpoint, body) => boolean, status, detail }
    failNextGet: null, // { endpoint, status, detail } — fail the next matching GET once
    schedulerHeartbeat: iso(30),
    hubs: [
      { key: "finance", path: "/srv/hubs/finance", name: "Finance Assistant" },
      { key: "support", path: "/srv/hubs/support", name: "Support Assistant" },
      { key: "itops", path: "/srv/hubs/itops", name: "IT Ops Assistant" },
    ],
    catalogs: {
      finance: [
        perm("curator", "Edit this agent from chat",
          "Propose and apply direct changes to this agent's instructions and knowledge from chat or an assistant. A manager approves each change.",
          false, { section: "from_chat" }),
        ...agentTools(),
        perm(USE_HUB, "Use this agent", "Open the agent in the chat app and use its unrestricted tools."),
        perm(MANAGE_ACCESS, "Agent manager", "Runs this agent: its settings, people, runs and schedules."),
        perm("ledger", "Read ledger", "View accounting entries and balances."),
        perm("invoices", "Manage invoices", "Create, send and void customer invoices."),
        perm("payroll", "Run payroll", "Process employee payroll and view salaries.", true),
      ],
      support: [
        perm(USE_HUB, "Use this agent", "Open the agent in the chat app and use its unrestricted tools."),
        perm(MANAGE_ACCESS, "Agent manager", "Runs this agent: its settings, people, runs and schedules."),
        // Workflow tools switched off for this agent (HUBZOID_WORKFLOW_TOOLS=false).
        ...agentTools({ status: "Turned off for this agent", available: false }),
        perm("tickets", "Work tickets", "Read and update helpdesk tickets."),
        perm("refunds", "Issue refunds", "Refund customer payments.", true),
      ],
      itops: [
        perm(USE_HUB, "Use this agent", "Open the agent in the chat app and use its unrestricted tools."),
        perm(MANAGE_ACCESS, "Agent manager", "Runs this agent: its settings, people, runs and schedules."),
        perm("servers", "Restart servers", "Restart production servers.", true),
      ],
    },
    identities: {
      "admin@example.org": { display: "Sam Whitfield", owui_id: "u_admin", pending: 0 },
      "aisha.rahman@example.org": { display: "Aisha Rahman", owui_id: "u_aisha", pending: 0 },
      "priya.natarajan@example.org": { display: "Priya Natarajan", owui_id: "u_priya", pending: 0 },
      "daniel.okafor@example.org": { display: null, owui_id: null, pending: 0 },
      "meilin.chen@example.org": { display: "Mei Lin Chen", owui_id: "u_meilin", pending: 1 },
      "tomas.herrera@example.org": { display: "Tomás Herrera", owui_id: "u_tomas", pending: 0 },
      "fin.admin@example.org": { display: "Finance Admin", owui_id: "u_finadmin", pending: 0 },
      "workflow:monthly_close": { display: null, owui_id: null, pending: 0 },
    },
    suspended: new Set(["tomas.herrera@example.org"]),
    // Accounts that vanished from the chat-app directory (deleted/renamed).
    // Blocked in effect, but NOT an admin suspension — reactivate can't fix it.
    unavailable: new Set(),
    // How new accounts can sign in (GET /me sign_in).
    signIn: { password: true, google: false },
    // /me web_app: true in the Hubzoid web app, false in Open WebUI mode; unset
    // (as before 1.1) by default.
    webApp: undefined,
    // Chat-app roles set through the Console (GET/POST /accounts/<email>).
    chatRoles: {},
    // Accounts that exist in the chat app but are not recorded here yet
    // (email -> name), e.g. created by an answer that was lost.
    chatOnly: new Map(),
    // Every account the chat app was asked to create, in order.
    accountsCreated: [],
    // One-shot faults for POST /accounts: "partial" (created, access not
    // saved) or "lost" (created, but the answer never arrived).
    accountFault: null,
    // One-shot faults for POST /accounts/grant: "refused", "lost" (saved, but
    // the answer never arrived) or "partial" (the first agent only).
    grantFault: null,
    // One-shot: a new sign-in link is made, but the answer is lost.
    linkFault: false,
    // Invitations nobody has used yet: email -> who made the latest link.
    invited: new Map(),
    revision: 0, // policy revision; every grant/revoke/block bumps it
    grants: [
      ["admin@example.org", ORG, MANAGE_ACCESS],
      ["aisha.rahman@example.org", ORG, MANAGE_ACCESS],
      ["aisha.rahman@example.org", "finance", USE_HUB],
      ["priya.natarajan@example.org", "finance", USE_HUB],
      ["priya.natarajan@example.org", "finance", "ledger"],
      ["priya.natarajan@example.org", "finance", "invoices"],
      ["daniel.okafor@example.org", "finance", USE_HUB],
      ["workflow:monthly_close", "finance", USE_HUB],
      ["workflow:monthly_close", "finance", "ledger"],
      ["fin.admin@example.org", "finance", USE_HUB],
      ["fin.admin@example.org", "finance", MANAGE_ACCESS],
      ["meilin.chen@example.org", "support", USE_HUB],
      ["meilin.chen@example.org", "support", "tickets"],
      [EVERYONE, "support", USE_HUB],
    ],
    audit: [
      row(NOW - 2 * HOUR, "aisha.rahman@example.org", "grant", "priya.natarajan@example.org", "finance", "ledger"),
      row(NOW - 2 * HOUR + 1, "aisha.rahman@example.org", "grant", "priya.natarajan@example.org", "finance", USE_HUB),
      // A run started with an agent tool: the workflow in permission, the run id as subject.
      row(NOW - 3 * HOUR, "aisha.rahman@example.org", "run_start", "mc-2026-10-01", "finance", "monthly_close", "mcp"),
      row(NOW - 5 * HOUR, "admin@example.org", "suspend", "tomas.herrera@example.org", ORG, null),
      // Health checks: a report id as subject and a JSON summary in permission.
      row(NOW - 6 * HOUR, "admin@example.org", "diagnostic.requested", "d8846706-b3cf-418c-88a5-0c3e3eae4cd2", "finance", '{"profile":"passive","checks":16}', "admin"),
      row(NOW - 6 * HOUR + 5, "admin@example.org", "diagnostic.completed", "d8846706-b3cf-418c-88a5-0c3e3eae4cd2", "finance", '{"status":"completed"}', "admin"),
      row(NOW - 26 * HOUR, "admin@example.org", "grant", EVERYONE, "support", USE_HUB),
      row(NOW - 3 * 24 * HOUR, "bootstrap", "grant", "admin@example.org", ORG, MANAGE_ACCESS),
      row(NOW - 3 * 24 * HOUR, "bootstrap", "activate", null, "finance", null),
    ],
    decisions: {
      finance: [
        { ts: iso(20 * 60), user: "priya.natarajan@example.org", surface: "openwebui", tool: "ledger_read", decision: "allow", reason: "grant" },
        { ts: iso(45 * 60), user: "tomas.herrera@example.org", surface: "openwebui", tool: "payroll_run", decision: "deny", reason: "no-grant" },
        { ts: iso(3 * HOUR), user: "anonymous", surface: "system", tool: "ledger_read", decision: "deny", reason: "anonymous" },
      ],
      support: [
        { ts: iso(90 * 60), user: "meilin.chen@example.org", surface: "slack-dm", tool: "refund_issue", decision: "deny", reason: "surface:slack-dm" },
      ],
      itops: [],
    },
    workflows: {
      finance: [
        wf("finance", "monthly_close", "0 6 1 * *", "Asia/Kolkata"),
        wf("finance", "daily_ledger_check", "0 6 * * *", "UTC"),
        wf("finance", "reissue_invoice", null, "UTC"),
      ],
      support: [wf("support", "ticket_digest", "weekly monday 08:00", "Europe/Berlin")],
      itops: [wf("itops", "patch_audit", "0 2 * * *", "UTC")],
    },
    runs: {
      "finance:monthly_close": [
        run("finance", "monthly_close", "mc-2026-09-01", "SUCCESS", NOW - 17 * 24 * HOUR, 84_000, "Closed August 2026: 412 entries reconciled, 0 exceptions.", null, [
          step("fetch_entries", 0, 12_000, "412 entries"),
          step("reconcile", 12_000, 80_000, "0 exceptions"),
          step("post_summary", 80_000, 84_000, "Posted to #finance"),
        ]),
        run("finance", "monthly_close", "mc-2026-08-01", "ERROR", NOW - 48 * 24 * HOUR, 9_000, null, "LedgerLockedError: period 2026-07 is locked by another close", [
          step("fetch_entries", 0, 8_000, "398 entries"),
          step("reconcile", 8_000, 9_000, null, "LedgerLockedError: period 2026-07 is locked by another close"),
        ]),
      ],
      "finance:daily_ledger_check": [
        run("finance", "daily_ledger_check", "dlc-2026-09-18", "SUCCESS", NOW - 6 * HOUR, 3_200, "No exceptions.", null, [
          step("scan", 0, 3_200, "ok"),
        ]),
      ],
      "finance:reissue_invoice": [
        // A currently-running (PENDING) workflow: completed/duration are null, so
        // auto-refresh and the "running" status filter have something to catch.
        running("finance", "reissue_invoice", "ri-2026-09-18", NOW - 2 * 60),
      ],
      "support:ticket_digest": [],
      // A second support workflow with history, so the cross-agent Runs view spans
      // more than one agent and more than one workflow name.
      "support:sla_report": [
        run("support", "sla_report", "td-2026-09-15", "SUCCESS", NOW - 3 * 24 * HOUR, 5_000, "Digest sent: 37 open tickets.", null, [
          step("collect", 0, 4_000, "37 tickets"),
          step("send", 4_000, 5_000, "Posted to #support"),
        ]),
        run("support", "sla_report", "td-2026-09-08", "CANCELLED", NOW - 10 * 24 * HOUR, 1_000, null, null, []),
      ],
      // Only visible to org admins; a hub admin scoped to finance must never see it.
      "itops:patch_audit": [
        run("itops", "patch_audit", "pa-2026-09-17", "ERROR", NOW - 30 * HOUR, 2_000, null, "PatchFailed: node web-3 unreachable", [
          step("enumerate", 0, 1_000, "12 nodes"),
          step("apply", 1_000, 2_000, null, "PatchFailed: node web-3 unreachable"),
        ]),
      ],
    },
  };

  const gs = {
    can(subject, hub, action) {
      if (!subject || state.suspended.has(subject) || state.unavailable.has(subject)) return false;
      return state.grants.some(
        ([s, h, p]) => (s === subject || s === EVERYONE) && (h === hub || h === ORG) && (p === action || p === "*"),
      );
    },
    permissionsFor(subject, hub) {
      if (state.suspended.has(subject) || state.unavailable.has(subject)) return [];
      return [...new Set(state.grants.filter(([s, h]) =>
        (s === subject || s === EVERYONE) && (h === hub || h === ORG)).map(([, , p]) => p))].sort();
    },
    orgAdmins() {
      return state.grants.filter(([, h, p]) => h === ORG && p === MANAGE_ACCESS).map(([s]) => s);
    },
    audit(actor, action, subject, hub, permission) {
      state.audit.unshift(row(NOW, actor, action, subject, hub, permission));
    },
    grant(subject, hub, permission, actor) {
      const rows = [[subject, hub, permission]];
      if (hub !== ORG && permission !== USE_HUB) rows.push([subject, hub, USE_HUB]);
      for (const r of rows) {
        if (!state.grants.some(([s, h, p]) => s === r[0] && h === r[1] && p === r[2])) state.grants.push(r);
        gs.audit(actor, "grant", r[0], r[1], r[2]);
      }
      if (!state.identities[subject] && subject !== EVERYONE)
        state.identities[subject] = { display: null, owui_id: null, pending: 0 };
      state.revision += 1;
    },
    revoke(subject, hub, permission, actor) {
      const removesAdmin = hub === ORG && permission === MANAGE_ACCESS;
      if (removesAdmin) {
        const admins = gs.orgAdmins();
        if (admins.includes(subject) && admins.length <= 1) throw conflict("cannot remove the last org admin; grant another first");
      }
      if (hub !== ORG && permission === USE_HUB) {
        for (const [s, h, p] of state.grants) if (s === subject && h === hub && p !== USE_HUB) gs.audit(actor, "revoke", s, h, p);
        state.grants = state.grants.filter(([s, h]) => !(s === subject && h === hub));
      } else {
        state.grants = state.grants.filter(([s, h, p]) => !(s === subject && h === hub && p === permission));
      }
      gs.audit(actor, "revoke", subject, hub, permission);
      state.revision += 1;
    },
  };

  function admin() {
    if (state.role === "user") return null;
    if (state.role === "hub") return { subject: "fin.admin@example.org", org: false, manageable: ["finance"] };
    return { subject: state.viewer, org: true, manageable: state.hubs.map((h) => h.key) };
  }
  const allowedHubs = (a) => state.hubs.filter((h) => a.org || a.manageable.includes(h.key));
  const requireHub = (a, hub) => {
    if (!a.org && !a.manageable.includes(hub)) throw error(403, `Cannot manage ${hub}`);
    if (!state.hubs.some((h) => h.key === hub)) throw error(404, "Hub is not registered in this deployment");
  };
  const identityStatus = (subject) => {
    const id = state.identities[subject] || {};
    if (state.suspended.has(subject)) return "blocked";
    if (subject === EVERYONE) return "everyone";
    if (subject.startsWith("workflow:")) return "service";
    if (!id.owui_id) return "awaiting-signup";
    if (id.pending) return "pending-approval";
    if (state.unavailable.has(subject)) return "blocked";
    return "active";
  };
  const accountFlags = (subject) => ({
    suspended: state.suspended.has(subject),
    account_unavailable: state.unavailable.has(subject),
    blocked: state.suspended.has(subject) || state.unavailable.has(subject),
  });

  // What an administrator may grant in a hub (service.ceiling): an org admin
  // every grantable capability; an agent manager what they hold there,
  // minus Manage access and admin-only capabilities.
  function ceiling(a, hub) {
    const entries = state.catalogs[hub].filter(grantable);
    if (a.org) return entries.map((p) => p.permission).sort();
    const held = gs.permissionsFor(a.subject, hub);
    return entries
      .filter((p) => p.delegate_grantable !== false && p.permission !== MANAGE_ACCESS && held.includes(p.permission))
      .map((p) => p.permission)
      .sort();
  }
  function checkGrants(a, subject, grants) {
    for (const g of grants) {
      const hub = String(g.hub || "").trim().toLowerCase();
      const perm = String(g.permission || "").trim().toLowerCase();
      if (hub === ORG) throw error(422, "Initial access is given per agent.", "invalid_grant");
      requireHub(a, hub);
      if (!grantable(state.catalogs[hub].find((p) => p.permission === perm))) throw error(422, "Unknown permission for this hub", "unknown_permission");
      if (!a.org) {
        if (perm === MANAGE_ACCESS) throw error(403, "Only organization admins may change administrator access", "forbidden");
        if (subject === a.subject) throw error(403, "You can't change your own access. Ask an organization administrator.", "self_change");
        if (gs.can(subject, ORG, MANAGE_ACCESS)) throw error(403, "Only organization admins may change an organization administrator's access", "forbidden");
        if (!ceiling(a, hub).includes(perm)) throw error(403, `Outside your access: you can only grant or remove capabilities you hold in ${hub}.`, "outside_ceiling");
      }
    }
  }

  function catalogFor(hub) {
    const known = new Set(state.catalogs[hub].map((p) => p.permission));
    const stale = [...new Set(state.grants.filter(([, h, p]) => h === hub && !known.has(p)).map(([, , p]) => p))].sort();
    return [...state.catalogs[hub], ...stale.map(obsoletePerm)];
  }

  // The Usage page (GET /usage, /usage/people): synthetic numbers that scale
  // with the period like /summary, so switching the period changes them.
  const USAGE = {
    finance: { messages: 48, chats: 12, people: 5, input: 182000, output: 24100, cost: 1.84, unpriced: 0, errors: 2, p50: 9400, p95: 38000 },
    support: { messages: 95, chats: 30, people: 11, input: 410000, output: 61000, cost: 3.9, unpriced: 3, errors: 1, p50: 6800, p95: 21000 },
  };
  const PERIOD_SECONDS = { "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
  const SCALE = { "24h": 1, "7d": 6, "30d": 22 };
  function usageScope(a, params) {
    let hubs = allowedHubs(a);
    if (params.hub) {
      hubs = hubs.filter((h) => h.key === params.hub);
      if (!hubs.length) throw error(404, "no such agent");
    }
    return hubs;
  }
  function usageTotals(rows, k = 1) {
    const sum = (f) => rows.reduce((n, r) => n + f(r), 0);
    const input = Math.round(sum((r) => r.input) * k), output = Math.round(sum((r) => r.output) * k);
    const messages = Math.round(sum((r) => r.messages) * k);
    return {
      calls: Math.round(messages * 2.5), messages, chats: Math.round(sum((r) => r.chats) * k), people: Math.round(sum((r) => r.people) * Math.min(k, 1.6)),
      input_tokens: input, output_tokens: output, cache_read_tokens: Math.round(input * 0.55), cache_write_tokens: Math.round(input * 0.04),
      reasoning_tokens: Math.round(output * 0.04), cost_usd: Math.round(sum((r) => r.cost) * k * 100) / 100,
      unpriced: Math.round(sum((r) => r.unpriced) * k), errors: Math.round(sum((r) => r.errors) * k), cancelled: 0,
    };
  }
  function usageInsights(a, params) {
    const period = params.period || "7d";
    if (!PERIOD_SECONDS[period]) throw error(422, "period must be one of 24h, 7d, 30d");
    const hubs = usageScope(a, params), k = SCALE[period];
    const base = hubs.map((h) => ({ key: h.key, ...(USAGE[h.key] || { messages: 0, chats: 0, people: 0, input: 0, output: 0, cost: 0, unpriced: 0, errors: 0, p50: null, p95: null }) }));
    const totals = usageTotals(base, k);
    const bucket = period === "24h" ? HOUR : 86400, n = PERIOD_SECONDS[period] / bucket, since = NOW - PERIOD_SECONDS[period];
    const weights = Array.from({ length: n }, (_, i) => 1 + ((i * 7) % 5) / 4);
    const wsum = weights.reduce((x, y) => x + y, 0);
    const share = (v, i) => Math.round((v * weights[i]) / wsum);
    return {
      period, hub: params.hub || null, generated: NOW, bucket, since, until: NOW, recording_since: NOW - 20 * 86400,
      totals, previous: period === "30d" ? null : usageTotals(base, k * 0.9),
      series: weights.map((_, i) => ({ start: since + i * bucket, input_tokens: share(totals.input_tokens, i), cache_read_tokens: share(totals.cache_read_tokens, i),
        output_tokens: share(totals.output_tokens, i), cost_usd: Math.round(totals.cost_usd * weights[i] / wsum * 100) / 100,
        p50_ms: totals.calls ? 7000 + (i % 3) * 600 : null, p95_ms: totals.calls ? 26000 + (i % 4) * 2500 : null })),
      by_surface: [["web", 0.45], ["slack", 0.25], ["workflow", 0.2], ["mcp", 0.1]].map(([surface, f]) => ({
        surface, calls: Math.round(totals.calls * f), messages: surface === "workflow" ? 0 : Math.round(totals.messages * f),
        tokens: Math.round((totals.input_tokens + totals.output_tokens) * f), cost_usd: Math.round(totals.cost_usd * f * 100) / 100 })),
      by_trigger: [["chat", 0.6], ["schedule", 0.2], ["manual", 0.1], ["mcp", 0.07], [null, 0.03]].map(([trigger, f]) => ({
        trigger, calls: Math.round(totals.calls * f), cost_usd: Math.round(totals.cost_usd * f * 100) / 100 })),
      by_model: [["claude-sonnet-4.5", 0.8, null], ["gpt-5-mini", 0.2, 0.3]].map(([model, f, reason]) => ({
        model, calls: Math.round(totals.calls * f), input_tokens: Math.round(totals.input_tokens * f), output_tokens: Math.round(totals.output_tokens * f),
        cache_read_tokens: Math.round(totals.cache_read_tokens * f), cache_write_tokens: 0,
        reasoning_tokens: reason == null ? null : Math.round(totals.output_tokens * f * reason),
        cost_usd: Math.round(totals.cost_usd * f * 100) / 100, unpriced: 0, errors: 0 })),
      by_hub: base.filter((r) => r.messages).map((r) => ({ key: r.key, ...usageTotals([r], k), p50_ms: r.p50, p95_ms: r.p95 })),
      latency: { first_token_p50_ms: totals.calls ? 1600 : null, p50_ms: totals.calls ? 7900 : null, p95_ms: totals.calls ? 31000 : null },
    };
  }
  const USAGE_PEOPLE = Array.from({ length: 19 }, (_, i) => ({
    subject: `person${String(i + 1).padStart(2, "0")}@example.com`, kind: "person", agents: [i % 3 ? "support" : "finance"],
    messages: 40 - i * 2, tokens: 90000 - i * 4000, cost_usd: Math.round((2.4 - i * 0.11) * 100) / 100, last: NOW - i * HOUR,
  })).concat([{ subject: "workflow:md:daily-close", kind: "schedule", agents: ["finance"], messages: 0, tokens: 120000, cost_usd: 1.95, last: NOW - 6 * HOUR }]);
  function usagePeople(a, params) {
    const period = params.period || "7d";
    if (!PERIOD_SECONDS[period]) throw error(422, "period must be one of 24h, 7d, 30d");
    const keys = new Set(usageScope(a, params).map((h) => h.key)), k = SCALE[period];
    const q = String(params.q || "").trim().toLowerCase();
    const by = { cost: "cost_usd", tokens: "tokens", messages: "messages", name: "subject", last: "last" }[params.sort || "cost"] || "cost_usd";
    const dir = params.order === "asc" ? 1 : -1;
    const rows = USAGE_PEOPLE.filter((r) => r.agents.some((x) => keys.has(x)))
      .map((r) => ({ ...r, messages: r.messages * k, tokens: r.tokens * k, cost_usd: Math.round(r.cost_usd * k * 100) / 100 }))
      .filter((r) => !q || r.subject.includes(q) || r.agents.some((x) => x.includes(q)))
      .sort((x, y) => (x[by] > y[by] ? 1 : x[by] < y[by] ? -1 : 0) * dir);
    const size = Number(params.size || 8), page = Number(params.page || 0);
    return { period, page, size, total: rows.length, rows: rows.slice(page * size, (page + 1) * size) };
  }

  async function handle(method, endpoint, params, body) {
    if (state.role === "none") throw error(401, "Sign in to continue.");
    // Signed-in non-admins have a personal workspace; only the admin APIs
    // below require Console privileges.
    if (method === "GET" && endpoint === "/my") return {
      subject: state.viewer, admin: state.role !== "user", blocked: false,
      web_app: false, connections: false, agents: [], schedules: [], reports: [], catalog: [],
    };
    if (method === "GET" && endpoint === "/my/runs") return { runs: [] };
    const a = admin();
    if (!a) throw error(403, "Sign in with an account allowed to manage agent access.");
    if (state.delays[endpoint]) await new Promise((r) => setTimeout(r, state.delays[endpoint]));
    if (method === "GET" && state.failNextGet && state.failNextGet.endpoint === endpoint) {
      const { status, detail } = state.failNextGet;
      state.failNextGet = null;
      throw error(status, detail);
    }
    if (method === "DELETE") state.mutations.push({ endpoint, method, ...body });
    if (method === "POST") {
      state.mutations.push({ endpoint, ...body });
      if (state.failNext && state.failNext.match(endpoint, body)) {
        const { status, detail } = state.failNext;
        state.failNext = null;
        throw error(status, detail);
      }
    }
    // One account (organization administrators): read, role, password, approve, delete.
    const acct = endpoint.match(/^\/accounts\/([^/]+)(?:\/(role|password|approve))?$/);
    if (acct && acct[1] !== "grant") {
      const email = decodeURIComponent(acct[1]);
      const id = state.identities[email];
      if (!a.org) throw error(403, "Only administrators can change a user's account or role.", "forbidden");
      if (!id || !id.owui_id) throw error(404, "No account uses this email.", "no_account");
      const consoleAdmin = () => state.grants.some(([s, h, p]) => s === email && h === ORG && p === MANAGE_ACCESS);
      const chatRole = () => (id.pending ? "pending" : state.chatRoles[email] ?? (consoleAdmin() ? "admin" : "user"));
      const view = () => {
        const c = consoleAdmin(), chat = chatRole();
        const administrator = chat === "pending" ? "pending" : c && chat === "admin" ? "admin" : c ? "console_only" : chat === "admin" ? "chat_only" : "user";
        return { subject: email, name: id.display, role: chat, sign_in: id.sign_in ?? "password", console_admin: c, chat_admin: chat === "admin", administrator };
      };
      if (method === "GET" && !acct[2]) return view();
      const lastAdmin = () => {
        const admins = state.grants.filter(([, h, p]) => h === ORG && p === MANAGE_ACCESS).map(([s]) => s);
        if (admins.length === 1 && admins[0] === email)
          throw error(409, "This is the last administrator. Make someone else an Administrator first.", "last_admin");
      };
      if (method === "POST" && acct[2] === "role") {
        const want = body.role === "admin";
        if (email === a.subject) throw error(409, "You can't change your own role.", "self");
        if (!want) lastAdmin();
        state.chatRoles[email] = want ? "admin" : "user";
        if (want && !consoleAdmin()) gs.grant(email, ORG, MANAGE_ACCESS, a.subject);
        if (!want && consoleAdmin()) gs.revoke(email, ORG, MANAGE_ACCESS, a.subject);
        return { ok: true, changed: true, ...view() };
      }
      if (method === "POST" && acct[2] === "password") {
        if (id.sign_in === "google") throw error(409, "This user signs in with Google, so their password is managed through Google.", "google_managed");
        return { ok: true };
      }
      if (method === "POST" && acct[2] === "approve") {
        id.pending = 0;
        return { ok: true };
      }
      if (method === "DELETE" && !acct[2]) {
        if (String(body?.confirm_email || "").toLowerCase() !== email) throw error(422, "Type their email to confirm.", "confirm_email");
        lastAdmin();
        state.grants = state.grants.filter(([s]) => s !== email);
        delete state.identities[email];
        return { ok: true };
      }
    }
    // A new one-time link for an invitation nobody has used.
    const invitation = endpoint.match(/^\/accounts\/([^/]+)\/invitation$/);
    if (invitation && method === "POST") {
      const email = decodeURIComponent(invitation[1]);
      if (!state.invited.has(email) || !(a.org || state.invited.get(email) === a.subject))
        throw error(403, "You can't make a new sign-in link for this person. Ask an organization administrator, or whoever invited them.", "cannot_renew");
      if (state.linkFault) {
        state.linkFault = false;
        throw error(503, "The account store didn't answer.", "accounts_unavailable");
      }
      return { ok: true, subject: email, link: "/auth/set-password?token=fixture-link", expires_at: Math.floor(Date.now() / 1000) + 72 * 3600 };
    }
    const budgets = endpoint.match(/^\/hubs\/([^/]+)\/budgets$/);
    if (budgets && method === "GET") {
      requireHub(a, budgets[1]);
      const capped = budgets[1] === "finance";
      return {
        present: capped, revision: "r1", yaml: capped ? "version: 1\nlimits:\n  month:\n    max_cost_usd: 50\n" : "version: 1\nlimits: {}\n",
        limits: capped ? { month: { max_cost_usd: 50 } } : {},
        month: { key: "2026-11", input_tokens: 400000, output_tokens: 52000, cost_usd: capped ? "41.20" : "3.10", unpriced_calls: 0 },
        reserved: { input_tokens: 0, output_tokens: 0, cost_usd: "0" }, open_reservations: [],
      };
    }
    switch (endpoint) {
      case "/usage": return usageInsights(a, params);
      case "/usage/people": return usagePeople(a, params);
      case "/me":
        return {
          web_app: state.webApp,
          subject: a.subject,
          org_admin: a.org,
          manageable: allowedHubs(a).map((h) => h.key),
          grantable: Object.fromEntries(allowedHubs(a).map((h) => [h.key, ceiling(a, h.key)])),
          account_admin: a.org,
          can_create_accounts: a.org || allowedHubs(a).length > 0,
          accounts_configured: true,
          sign_in: state.signIn,
        };
      case "/accounts": {
        if (method === "GET") {
          // Scoped like People: an agent manager sees their agents' people and
          // one account by its full email. Only real accounts are listed.
          const q = String(params.q || "").trim().toLowerCase();
          const scopes = allowedHubs(a).map((h) => h.key);
          const visible = new Set(state.grants.filter(([, h]) => scopes.includes(h)).map(([s]) => s));
          const rows = [];
          for (const [subject, id] of Object.entries(state.identities).sort()) {
            if (!id.owui_id || subject.startsWith("workflow:") || subject === EVERYONE) continue;
            if (!a.org && !visible.has(subject) && subject !== q) continue;
            if (q && !(subject + " " + (id.display || "")).toLowerCase().includes(q)) continue;
            rows.push({ subject, display: id.display, status: identityStatus(subject), ...accountFlags(subject), organization_admin: gs.can(subject, ORG, MANAGE_ACCESS) });
            if (rows.length >= Number(params.limit || 20)) break;
          }
          return { accounts: rows };
        }
        const email = String(body.email || "").trim().toLowerCase();
        const name = String(body.name || "").trim();
        const signIn = body.sign_in || "password";
        if (!EMAIL_RE.test(email)) throw error(422, "Enter a valid email address.", "invalid_email");
        if (!name) throw error(422, "Enter the person's name.", "invalid_name");
        if (signIn === "google") {
          if (!state.signIn.google) throw error(409, "Google sign-in isn't set up to attach to accounts on this deployment. Create the account with a password.", "google_unavailable");
          if (body.password) throw error(422, "An account that signs in with Google has no password to set.", "invalid_request");
        } else if (!body.password || String(body.password).length < 8) {
          throw error(422, "Use a password of at least 8 characters.", "invalid_password");
        }
        const grants = body.grants || [];
        if (!a.org && !grants.length) throw error(422, "Choose access in at least one agent you manage.", "grant_required");
        if (state.suspended.has(email)) throw error(409, "This person is blocked, so they can't be given access.", "blocked");
        const known = state.identities[email];
        if (known && known.owui_id && known.pending)
          throw error(409, "This person already signed up and is awaiting approval. Approve the account (here, or under People), then give access.", "pending", { subject: email });
        if (known && known.owui_id && !state.unavailable.has(email))
          throw error(409, "A user with this email already exists. Nothing was changed: edit that user's access instead.", "account_exists", { subject: email });
        checkGrants(a, email, grants);
        // The chat app refuses a duplicate it holds but this deployment hasn't recorded.
        if (state.chatOnly.has(email))
          throw error(409, "A user with this email already exists. Nothing was changed: edit that user's access instead.", "account_exists", { subject: email });
        state.accountsCreated.push(email);
        const fault = state.accountFault;
        state.accountFault = null;
        if (fault === "lost") {
          state.chatOnly.set(email, name);
          throw error(503, "The chat app didn't confirm whether the account was created. Try again: if it was created, you'll be offered to grant access to it instead, and it won't be created twice.", "uncertain");
        }
        state.identities[email] = { display: name, owui_id: `u_${state.accountsCreated.length}`, pending: 0, sign_in: signIn };
        gs.audit(a.subject, "account_create", email, ORG, null);
        state.revision += 1;
        if (fault === "partial")
          throw error(502, `The account for ${email} was created, but access was not granted. Access could not be saved. Try again to grant access; the account won't be created twice.`,
            "partial", { account: { subject: email, name, sign_in: signIn }, access_granted: false, recorded: true, reason: "Access could not be saved." });
        const out = {};
        for (const g of grants) {
          gs.grant(email, g.hub, g.permission, a.subject);
          (out[g.hub] ??= []).push(g.permission);
        }
        return { ok: true, subject: email, owui_id: state.identities[email].owui_id, name, role: "user", sign_in: signIn, grants: out, revision: state.revision };
      }
      case "/accounts/grant": {
        // Access for an account that exists; never creates one or an email-only grant.
        const email = String(body.email || "").trim().toLowerCase();
        const grants = body.grants || [];
        if (!grants.length) throw error(422, "Choose the access to give.", "grant_required");
        checkGrants(a, email, grants);
        let id = state.identities[email];
        if (!id || !id.owui_id) {
          if (!state.chatOnly.has(email)) throw error(404, "No account uses this email. Create a new account instead.", "no_account");
          id = state.identities[email] = { display: state.chatOnly.get(email), owui_id: `u_bound_${email}`, pending: 0 };
          state.chatOnly.delete(email);
        }
        if (state.suspended.has(email)) throw error(409, "This person is blocked, so they can't be given access.", "blocked");
        if (state.unavailable.has(email)) throw error(409, "This account is unavailable in the chat app.", "unavailable");
        const fault = state.grantFault;
        state.grantFault = null;
        if (fault === "refused") throw error(409, "This person's access changed while you were editing. Try again.", "conflict");
        const out = {};
        for (const g of grants) {
          if (fault === "partial" && Object.keys(out).length && !out[g.hub])
            throw error(503, `Access was granted in ${Object.keys(out).join(", ")}, but not in ${g.hub}. Access could not be saved.`, "partial_access", { granted: out, failed: [g.hub] });
          gs.grant(email, g.hub, g.permission, a.subject);
          (out[g.hub] ??= []).push(g.permission);
        }
        if (fault === "lost") throw error(503, "Access could not be confirmed.", "unavailable");
        const renew = state.invited.has(email) && (a.org || state.invited.get(email) === a.subject);
        return { ok: true, subject: email, name: id.display, grants: out, can_renew_invitation: renew };
      }
      case "/hubs":
        return { hubs: allowedHubs(a) };
      case "/permissions":
        requireHub(a, params.hub);
        return { hub: params.hub, permissions: catalogFor(params.hub) };
      case "/access": {
        const hub = params.hub;
        requireHub(a, hub);
        const rows = {};
        for (const [subject, domain, perm] of state.grants) {
          if (domain === hub || (domain === ORG && perm === MANAGE_ACCESS)) {
            const r = (rows[subject] ??= { subject, perms: [], inherited: [], kind: subject.startsWith("workflow:") ? "service" : "person" });
            r[domain === hub ? "perms" : "inherited"].push(perm);
          }
        }
        const q = (params.q || "").toLowerCase();
        const list = Object.values(rows)
          .map((r) => ({
            ...r,
            effective: gs.permissionsFor(r.subject, hub),
            display: state.identities[r.subject]?.display || r.subject,
            status: identityStatus(r.subject),
            ...accountFlags(r.subject),
          }))
          .filter((r) => (r.subject + " " + r.display).toLowerCase().includes(q))
          .sort((x, y) => x.subject.localeCompare(y.subject));
        const offset = Number(params.offset || 0);
        const limit = Number(params.limit || 50);
        return {
          hub,
          can_manage_admins: a.org,
          permissions: catalogFor(hub),
          total: list.length,
          public: gs.can("__signed_in_preview__", hub, USE_HUB),
          public_reliant: Object.entries(state.identities).filter(([subject, id]) =>
            id.owui_id && !id.pending && !subject.startsWith("workflow:") && !state.suspended.has(subject) &&
            !state.grants.some(([s, h, p]) => s === subject && h === hub && p === USE_HUB)).length,
          revision: state.revision,
          grantable: ceiling(a, hub),
          viewer: a.subject,
          rows: list.slice(offset, offset + limit),
        };
      }
      case "/access/grant":
      case "/access/revoke": {
        const revoke = endpoint.endsWith("revoke");
        const subject = String(body.subject || "").trim().toLowerCase();
        const hub = String(body.hub || "").trim().toLowerCase();
        const perm = String(body.permission || "").trim().toLowerCase();
        if (body.expected_revision != null && body.expected_revision !== state.revision)
          throw error(409, "Access changed since you loaded it — someone else edited it. Reload and review the current access before saving.");
        if (hub === ORG) {
          if (!a.org || perm !== MANAGE_ACCESS || subject === EVERYONE)
            throw error(403, "Only organization admins can manage organization administrators");
        } else {
          requireHub(a, hub);
          const entry = state.catalogs[hub].find((p) => p.permission === perm);
          const held = state.grants.some(([s, h, p]) => s === subject && h === hub && p === perm);
          if (!grantable(entry) && !(revoke && held)) throw error(422, "Unknown permission for this hub");
        }
        // Mirrors AccessService: nobody creates new access for everyone signed in;
        // an organization administrator may remove an existing one.
        if (subject === EVERYONE && !revoke)
          throw error(403, "New access for everyone signed in can't be created. Grant named people or workflow identities instead.");
        if (subject === EVERYONE && !(a.org && perm === USE_HUB)) throw error(403, "Only organization admins may remove access for everyone signed in");
        if (!a.org && (perm === MANAGE_ACCESS || (revoke && perm === USE_HUB && gs.can(subject, hub, MANAGE_ACCESS))))
          throw error(403, "Only organization admins may change administrator access");
        if (revoke) gs.revoke(subject, hub, perm, a.subject);
        else {
          if (state.suspended.has(subject)) throw error(409, "This person is blocked, so they can't be given access.");
          if (state.unavailable.has(subject))
            throw error(409, "This account is no longer in the chat app. Access resumes if it reappears.");
          gs.grant(subject, hub, perm, a.subject);
        }
        return { ok: true, revision: state.revision };
      }
      case "/access/apply": {
        const subject = String(body.subject || "").trim().toLowerCase();
        const hub = String(body.hub || "").trim().toLowerCase();
        requireHub(a, hub);
        if (subject === EVERYONE) throw error(403, "Public access is changed with the public-access toggle");
        const ops = body.operations || [];
        const existing = new Set(state.grants.filter(([, h]) => h === hub).map(([s, , p]) => `${s}|${p}`));
        let grants = false;
        for (const op of ops) {
          const perm = String(op.permission || "").trim().toLowerCase();
          if (!a.org && (perm === MANAGE_ACCESS || (op.action === "revoke" && perm === USE_HUB && gs.can(subject, hub, MANAGE_ACCESS))))
            throw error(403, "Only organization admins may change administrator access");
          const entry = state.catalogs[hub].find((p) => p.permission === perm);
          if (!grantable(entry) && !(op.action === "revoke" && existing.has(`${subject}|${perm}`)))
            throw error(422, entry?.default === "included" ? `${entry.label} comes with Use this agent; it has no grant of its own.` : "Unknown permission for this hub");
          grants = grants || op.action === "grant";
        }
        if (grants) {
          if (state.suspended.has(subject)) throw error(409, "This person is blocked, so they can't be given access.");
          if (state.unavailable.has(subject)) throw error(409, "This account is no longer in the chat app. Access resumes if it reappears.");
        }
        if (body.expected_revision != null && body.expected_revision !== state.revision)
          throw error(409, "Access changed since you loaded it — someone else edited it. Reload and review the current access before saving.");
        for (const op of ops) {
          const perm = String(op.permission || "").trim().toLowerCase();
          if (op.action === "revoke") gs.revoke(subject, hub, perm, a.subject);
          else gs.grant(subject, hub, perm, a.subject);
        }
        return { ok: true, revision: state.revision };
      }
      case "/people": {
        const scopes = allowedHubs(a).map((h) => h.key);
        const visible = new Set(state.grants.filter(([, h]) => a.org || scopes.includes(h)).map(([s]) => s));
        const q = (params.q || "").toLowerCase();
        if (params.agent) requireHub(a, params.agent);
        const rows = [];
        for (const [subject, id] of Object.entries(state.identities).sort()) {
          if (!a.org && !visible.has(subject)) continue;
          if (!(subject + " " + (id.display || "")).toLowerCase().includes(q)) continue;
          const orgAdmin = gs.can(subject, ORG, MANAGE_ACCESS);
          const access = Object.fromEntries(scopes.map((h) => [h, gs.permissionsFor(subject, h)]));
          const isService = subject.startsWith("workflow:");
          if (params.status && identityStatus(subject) !== params.status) continue;
          if (params.role === "admin" && !orgAdmin) continue;
          if (params.role === "service" && !isService) continue;
          if (params.role === "regular" && (orgAdmin || isService)) continue;
          if (params.agent && !(access[params.agent] || []).length) continue;
          rows.push({
            subject,
            email: subject.includes("@") ? subject : null,
            display: id.display,
            owui_id: id.owui_id,
            pending: id.pending,
            status: identityStatus(subject),
            ...accountFlags(subject),
            organization_admin: orgAdmin,
            access,
          });
        }
        const offset = Number(params.offset || 0);
        const limit = Number(params.limit || 50);
        return { people: rows.slice(offset, offset + limit), total: rows.length };
      }
      case "/people/refresh":
        if (!a.org) throw error(403, "Organization admin required");
        return { ok: true, count: Object.values(state.identities).filter((i) => i.owui_id).length };
      case "/people/block": {
        if (!a.org) throw error(403, "Organization admin required");
        const subject = String(body.subject || "").trim().toLowerCase();
        if (!subject || subject === EVERYONE) throw error(409, "a person or service is required");
        const suspended = body.suspended !== false;
        const admins = gs.orgAdmins();
        if (suspended && admins.includes(subject) && admins.length <= 1) throw error(409, "cannot suspend the last org admin");
        const before = accountFlags(subject);
        const changed = suspended || before.suspended;
        if (suspended) {
          state.grants = state.grants.filter(([s]) => s !== subject);
          state.suspended.add(subject);
          state.revision += 1;
        } else if (before.suspended) {
          state.suspended.delete(subject);
          state.revision += 1;
        }
        gs.audit(a.subject, suspended ? "suspend" : "reactivate", subject, ORG, null);
        const flags = accountFlags(subject);
        let message = null;
        if (!suspended && flags.account_unavailable)
          message =
            (changed ? "Admin block cleared. " : "Not blocked by an admin. ") +
            "This account is no longer in the chat app. Access resumes if it reappears.";
        return { ok: true, subject, changed, message, status: identityStatus(subject), ...flags };
      }
      case "/workflows": {
        const hubs = params.hub ? [params.hub] : allowedHubs(a).map((h) => h.key);
        if (params.hub) requireHub(a, params.hub);
        return { workflows: hubs.flatMap((h) => state.workflows[h].map((w) => decorate(w, state))) };
      }
      case "/webhooks": {
        if (params.hub) requireHub(a, params.hub);
        return { webhooks: [] };
      }
      case "/runs": {
        // A named agent scopes to one bridge (per-step detail on run_id); no agent
        // → cross-agent over every agent this admin may manage. All filters run
        // before pagination; ordering is (started desc, id desc) for determinism.
        const scopes = params.hub ? [params.hub] : allowedHubs(a).map((h) => h.key);
        if (params.hub) requireHub(a, params.hub);
        const scopeSet = new Set(scopes);
        let runs = [];
        for (const [key, list] of Object.entries(state.runs)) {
          if (scopeSet.has(key.split(":")[0])) runs.push(...list);
        }
        if (params.workflow) runs = runs.filter((r) => r.name === params.workflow);
        if (params.run_id) runs = runs.filter((r) => r.id === params.run_id);
        const want = resolveStatuses(params.status); // throws 422 on an unknown filter
        if (want) runs = runs.filter((r) => want.includes(r.status));
        // Date window is on `created` (the ordering/pagination key), matching DBOS.
        if (params.since) runs = runs.filter((r) => r.created != null && r.created >= Date.parse(params.since));
        if (params.until) runs = runs.filter((r) => r.created != null && r.created <= Date.parse(params.until));
        runs = runs
          .slice()
          .sort((x, y) => (y.created || 0) - (x.created || 0) || (x.id < y.id ? 1 : x.id > y.id ? -1 : 0));
        if (params.run_id) return { runs, has_more: false };
        const offset = Number(params.offset || 0);
        const limit = Number(params.limit || 50);
        return {
          runs: runs.slice(offset, offset + limit).map((r) => ({ ...r, steps: undefined })),
          has_more: runs.length > offset + limit,
        };
      }
      case "/audit": {
        const hubs = params.hub ? [params.hub] : allowedHubs(a).map((h) => h.key);
        if (params.hub) requireHub(a, params.hub);
        let rows = hubs.flatMap((h) => state.decisions[h].map((d) => ({ ...d, hub: h })));
        if (params.user) rows = rows.filter((r) => r.user === params.user.toLowerCase());
        if (params.outcome === "allow" || params.outcome === "deny")
          rows = rows.filter((r) => r.decision === params.outcome);
        else if (params.denied === "true") rows = rows.filter((r) => r.decision === "deny");
        if (params.tool) rows = rows.filter((r) => r.tool === params.tool);
        if (params.surface) rows = rows.filter((r) => r.surface === params.surface);
        if (params.since) rows = rows.filter((r) => r.ts >= params.since);
        if (params.until) rows = rows.filter((r) => r.ts <= params.until);
        rows.sort((x, y) => (x.ts < y.ts ? 1 : -1));
        const offset = Number(params.offset || 0);
        const limit = Number(params.limit || 50);
        return { rows: rows.slice(offset, offset + limit) };
      }
      case "/access-changes": {
        const scopes = params.hub ? [params.hub] : allowedHubs(a).map((h) => h.key);
        if (params.hub) requireHub(a, params.hub);
        if (a.org && !params.hub) scopes.push(ORG);
        let rows = state.audit.filter((r) => scopes.includes(r.hub));
        if (params.user) rows = rows.filter((r) => r.subject === params.user.toLowerCase());
        if (params.actor) rows = rows.filter((r) => r.actor === params.actor.toLowerCase());
        if (params.action) rows = rows.filter((r) => r.action === params.action);
        if (params.since) rows = rows.filter((r) => Number(r.ts) >= Number(params.since));
        if (params.until) rows = rows.filter((r) => Number(r.ts) <= Number(params.until));
        const offset = Number(params.offset || 0);
        const limit = Number(params.limit || 50);
        return { rows: rows.slice(offset, offset + limit) };
      }
      case "/summary": {
        const periods = { "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
        const period = params.period || "7d";
        if (!periods[period]) throw error(422, "period must be one of 24h, 7d, 30d");
        const scale = { "24h": 1, "7d": 6, "30d": 22 }[period];
        const usage = {
          finance: { chats: 12, messages: 48, active_users: 5, input_tokens: 182000, output_tokens: 24100, cost_usd: 1.84, unpriced: 0, last_activity: NOW - 2 * HOUR, denials: 2 },
          support: { chats: 30, messages: 95, active_users: 11, input_tokens: 410000, output_tokens: 61000, cost_usd: 3.9, unpriced: 3, last_activity: NOW - 300, denials: 0 },
          itops: { chats: 0, messages: 0, active_users: 0, input_tokens: 0, output_tokens: 0, cost_usd: null, unpriced: 0, last_activity: null, denials: 0 },
        };
        const hubs = allowedHubs(a).map((h) => {
          const u = usage[h.key] || {chats: 0, messages: 0, active_users: 0, input_tokens: 0, output_tokens: 0, cost_usd: null, unpriced: 0, last_activity: null, denials: 0};
          const flows = state.workflows[h.key] || [];
          const subjects = new Set(state.grants.filter(([s, hub]) => hub === h.key && !s.startsWith("workflow:")).map(([s]) => s));
          return {
            key: h.key, name: h.name,
            chats: u.chats * scale, messages: u.messages * scale, active_users: u.active_users,
            input_tokens: u.input_tokens * scale, output_tokens: u.output_tokens * scale,
            cost_usd: u.cost_usd == null ? null : Math.round(u.cost_usd * scale * 100) / 100,
            unpriced: u.unpriced * scale, errors: (h.key === "finance" ? 2 : h.key === "support" ? 1 : 0) * scale, last_activity: u.last_activity,
            users_with_access: [...subjects].filter((s) => s !== EVERYONE).length,
            everyone: subjects.has(EVERYONE),
            denials: u.denials * scale, has_workflows: flows.length > 0,
            runs: flows.length ? 4 * scale : null, failed: flows.length ? (h.key === "finance" ? scale : 0) : null,
            missed: flows.length ? (h.key === "itops" ? 3 : 0) : null,
          };
        });
        const sum = (k) => hubs.reduce((n, h) => n + (h[k] || 0), 0);
        const costs = hubs.map((h) => h.cost_usd).filter((c) => c != null);
        const withWork = hubs.some((h) => h.has_workflows);
        return {
          period, since: NOW - periods[period], generated: NOW, recording_since: NOW - 20 * 86400,
          has_workflows: withWork, runs_available: true,
          totals: {
            chats: sum("chats"), messages: sum("messages"), active_users: sum("active_users"),
            input_tokens: sum("input_tokens"), output_tokens: sum("output_tokens"),
            cost_usd: costs.length ? costs.reduce((a2, b) => a2 + b, 0) : null,
            unpriced: sum("unpriced"), denials: sum("denials"),
            runs: withWork ? sum("runs") : null, failed: withWork ? sum("failed") : null,
            missed: withWork ? sum("missed") : null,
          },
          hubs,
          // Sign-in accounts in the viewer's scope; the same for every period.
          user_accounts: { accounts: a.org ? 42 : 9, hubs: hubs.length },
        };
      }
      case "/overview": {
        const hs = allowedHubs(a);
        const keys = new Set(hs.map((h) => h.key));
        const grants = state.grants.filter(([, h]) => keys.has(h));
        return {
          hubs: hs.length,
          grants: grants.length,
          people: new Set(grants.filter(([s]) => s !== EVERYONE).map(([s]) => s)).size,
        };
      }
      default:
        throw error(404, "Not found");
    }
  }

  return { state, handle };
}

// Mirrors hubzoid/capabilities.py entries: the original four fields plus the
// Console's presentation fields. `extra` overrides the defaults.
function perm(permission, label, description, sensitive = false, extra = {}) {
  const group =
    permission === USE_HUB ? "hub" : permission === MANAGE_ACCESS ? "admin" : permission === "curator" ? "tools" : "restricted";
  return {
    permission, label, description, sensitive, group, section: "", surfaces: [], status: "", available: true,
    default: "grant", delegate_grantable: permission !== MANAGE_ACCESS, obsolete: false, ...extra,
  };
}
// The agent tools in Built-in tools, in the server's order (unsectioned rows,
// then From chat, then the Workflows section; registration order inside each).
// `workflows` overrides the workflow rows, e.g. a hub with the family off.
function agentTools(workflows = {}) {
  const tools = { group: "tools", surfaces: ["chat", "mcp"] };
  return [
    // Registration order inside a section (capabilities.catalog), not the id.
    perm("workflows_view", "See workflows and runs",
      "List this agent's workflows and schedules and check recent runs.",
      false, { ...tools, section: "workflows", ...workflows }),
    perm("workflows_manage", "Run and control workflows",
      "Start a workflow now, pause or resume its schedule, and cancel a run. Runs act as the workflow's own account.",
      true, { ...tools, section: "workflows", ...workflows }),
    perm("access_tools", "Manage access from chat",
      "See and propose access changes in the agents this person manages. Has an effect only for people who manage access. Every change is confirmed in the Console.",
      true, { ...tools, section: "from_chat", delegate_grantable: false }),
  ];
}
// A granted id that is no longer in the catalogue (capabilities._obsolete).
function obsoletePerm(permission) {
  return perm(permission, permission.replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase()),
    "This capability no longer exists in this agent. You can remove it, but it can't be granted again.",
    false, { group: "obsolete", status: "No longer available", available: false, obsolete: true });
}
// Grantable: current and not included with Use this agent (service._grantable).
const grantable = (p) => !!p && !p.obsolete && p.default !== "included";
function row(ts, actor, action, subject, hub, permission, surface = null) {
  return { ts, actor, action, subject, hub, permission, surface };
}
function wf(hub, name, schedule, timezone) {
  return { hub, name, schedule, timezone, error: null, source: `workflows/${name}/main.py` };
}
function decorate(w, state) {
  const stale = w.hub === "itops"; // the IT Ops bridge has no recent heartbeat
  const enabled = !!w.schedule;
  return {
    ...w,
    enabled,
    state: !w.schedule ? "manual" : stale ? "stale" : "scheduled",
    next_run: w.schedule && !stale ? new Date((NOW + 6 * HOUR) * 1000).toISOString() : null,
    last_dispatch: w.schedule ? new Date((NOW - 18 * HOUR) * 1000).toISOString() : null,
    missed: stale ? 2 : 0,
    heartbeat: stale ? new Date((NOW - 26 * HOUR) * 1000).toISOString() : state.schedulerHeartbeat,
    downtime: stale ? { since: new Date((NOW - 26 * HOUR) * 1000).toISOString(), until: new Date((NOW - 2 * HOUR) * 1000).toISOString(), missed: 2 } : null,
  };
}
function run(hub, name, id, status, startedSeconds, durationMs, output, err, steps) {
  const started = startedSeconds * 1000;
  return {
    hub,
    id,
    name,
    status,
    created: started, // synthetic runs create and start together
    started,
    completed: started + durationMs,
    duration_ms: durationMs,
    output,
    error: err,
    steps: steps.map((s) => ({ ...s, started: started + s.started, completed: started + s.completed })),
  };
}
function running(hub, name, id, startedSeconds) {
  return {
    hub,
    id,
    name,
    status: "PENDING",
    created: startedSeconds * 1000,
    started: startedSeconds * 1000,
    completed: null,
    duration_ms: null,
    output: null,
    error: null,
    steps: [],
  };
}
function step(name, started, completed, output, err = null) {
  return { name, started, completed, output, error: err };
}
function error(status, detail, code, extra) {
  const e = new Error(detail);
  e.status = status;
  e.detail = detail;
  e.code = code;
  e.extra = extra;
  return e;
}
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const conflict = (detail) => error(409, detail);

module.exports = { createFixture, perm };
