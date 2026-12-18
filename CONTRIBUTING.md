# Contributing

Thanks for being here. Hubzoid is Apache-2.0 and we're glad to have you.

Hubzoid is built by a small team that does not want to maintain a large surface.
So the contribution model is deliberately **light**: if you have code, send it
as code. A bigger change only needs a short note on top saying what it does and
why, so we can judge the idea and the code in one place.

Not sure yet, or just have a question or "would you take X?"? Start in
[GitHub Discussions](https://github.com/hubzoid/hubzoid/discussions). It's the
front door for ideas, design questions and "is this a bug or am I holding it
wrong". Bugs you've confirmed go to [issues](https://github.com/hubzoid/hubzoid/issues).

When you're ready to change something, pick one of three lanes.

| You have | Open | Proposal |
|---|---|---|
| A small fix or a clear feature | A PR with the code | None |
| A bigger or design-level change | One **draft** PR with the code, rough is fine | Short, at the top of the PR description |
| An idea you want agreed before writing any code | A PR with only a `proposals/` file | The whole PR |

If you're between two lanes, take the one with code. A draft PR is cheap to
change and cheap to close.

## 1. Small fixes and clear features: open a PR with the code

Typo, doc fix, a scoped bug fix with a test, or a feature whose shape is clear:
it follows a pattern the code already has and doesn't change how Hubzoid works
for anyone who doesn't use it. Just send it. Say what it changes in the PR
description; no proposal needed.

Sign your commits off (DCO):

```bash
git commit -s -m "fix: ..."
```

The `-s` adds a `Signed-off-by` line certifying you wrote the change and can
contribute it under the Apache License 2.0 (see [DCO](https://developercertificate.org/)).
That's all we ask, no CLA.

## 2. Bigger or design-level changes: one draft PR, proposal on top, code below

A change is bigger when reviewers have to agree on the design, not just check
the code. For example, it:

- adds or changes a public surface: the CLI, an HTTP route, a setting or env
  var, a hub file format, or `factory.build_agent`;
- adds a dependency or a new piece of infrastructure;
- changes the database, the access model or what a runtime backend must do
  (see [runtime neutrality](#runtime-neutrality-important));
- or touches many areas at once.

Open **one draft PR** with your code, even if it's rough or half done. Put a
short proposal at the top of the PR description, using the sections of
[`proposals/TEMPLATE.md`](proposals/TEMPLATE.md): the problem, what should
happen, scope and non-goals, and open questions. A few lines each is plenty.
The [pull request template](.github/pull_request_template.md) has the place for it.

We review the design first and the code in the same PR, so there's no second
round trip. If the design changes, update the proposal and the code together.
Mark the PR ready for review when the design is agreed and the code and tests
are finished.

If the reasoning is worth keeping after the PR merges (a lasting design
decision, not just this change), also add the proposal as
`proposals/YYYY-MM-DD-<slug>.md` in the same PR.

## 3. A proposal alone: when you want agreement before writing any code

Use this lane when you'd rather not write code that might be declined, or when
you're not writing the code yourself (non-developers can shape Hubzoid too).
Write the *intent* as a short markdown file in [`proposals/`](proposals/) and
open a PR with just that file. We (or an agent) discuss it there, and once it's
agreed and merged it can be built.

The [`propose-change`](skills/propose-change.md) skill will walk you through
writing one; [`proposals/TEMPLATE.md`](proposals/TEMPLATE.md) is the form.

If you already have working code, don't hold it back to send a proposal alone.
Use lane 2 and put the proposal on top of the code.

## Honest note

Hubzoid is released under Apache-2.0 so you're never locked in. We steer direction,
and we may decline good code simply because we don't want to maintain it. That's
not a knock on your work; it's the doctrine that keeps the project small enough
to trust. The proposal on top of a draft PR is there so we can say so early,
before you've spent time polishing the code.

## Dev setup

```bash
git clone https://github.com/hubzoid/hubzoid.git
cd hubzoid
pip install -e '.[dev]'
pytest
```

## Running tests

Hubzoid has one chat interface, its own web app (see the
[chat-interface release checks](docs/RELEASING.md#chat-interface-validation)).
Release CI runs a live sign-in, streamed-chat and restart check, plus chat and
Settings browser journeys. Record remaining deployment and real-provider
acceptance separately.

Every pull request and every push to `main` runs
[`.github/workflows/tests.yml`](.github/workflows/tests.yml) in a few minutes:
the fast default tests (no `slow` or end-to-end tests) on SQLite, without
browsers, live models or Docker, spread over two machines and run in parallel
on each (`pytest-xdist`), and the web app's lint (`npm run lint` in `portal/`).
Publishing a release runs every test: slow, `heavy` and end-to-end ones too.

A test that took 5 s or more in `.test_durations` is marked `heavy` and left
out of pull-request CI; run them locally before a change to the workflow
engine, the gateway or process handling. With the development dependencies installed, a test still
running after two minutes fails through `pytest-timeout`. A timeout or an
excluded critical test does not count as a pass. After
adding or speeding up slow tests, refresh the timings with
`pytest -m "" --store-durations`.

```bash
pytest -q -n auto --dist loadfile         # pull request and main
pytest -q -m "" -n auto --dist loadfile   # release: everything
pytest -q -m heavy            # the heavy tests pull-request CI leaves out
(cd portal && npm ci && npm run lint)
```

Publishing a GitHub release runs the automated validation in `ci.yml`: the
whole suite, the live interface check, chat and
Settings browser journeys, a clean wheel install and Docker images on both CPU
architectures. Maintainers: see
[publishing a release](docs/RELEASING.md).

```bash
pytest                       # fast default: no LLM calls, skips `slow` DBOS/Postgres tests
pytest -m ""                 # everything, including checks excluded from CI
pytest -m e2e_llm            # also run real-LLM end-to-end (uses MODEL=claude-local subscription credit)
pytest -m e2e_browser        # shared-browser sidecar (HUBZOID_BROWSER); needs Node, pooled case needs Docker
```

CI also scans every push and pull request for secrets with gitleaks
(`.gitleaks.toml`). Run it before pushing with
`gitleaks git --config .gitleaks.toml --redact .` A fake key a test needs gets a
`# gitleaks:allow` comment on its line.

The shared browser (`HUBZOID_BROWSER`) gives every agent one shared,
resource-limited Playwright browser — see [docs/BROWSER.md](docs/BROWSER.md).

The e2e tests boot the FastAPI bridge against a fresh `hubzoid init` starter
and hit a real provider. They are skipped automatically if no provider key is set.

## Code conventions

- Python 3.11+, tested up to 3.12.
- Keep the public API small. The blast radius of a breaking change in
  `factory.build_agent` or the CLI is large.
- Loaders go in `hubzoid/loaders/`, tools in `hubzoid/tools/`.
- Tools that need hub state take it via a context object in `make(ctx)`.
- Tests live in `tests/`. End-to-end tests in `tests/e2e/`.
- Document any new env var in `hubzoid/settings.py`.
- Read [`AGENTS.md`](AGENTS.md) first — especially the "keep it thin" rule.

## Runtime neutrality (important)

Hubzoid runs hub folders through more than one backend (today: OpenAI Agents
SDK, Claude Agent SDK via `MODEL=claude-local`, and Codex app-server). The same
hub must produce the same observable surface — tool names, schemas, skills, knowledge,
sub-agents — under any backend. Manual testing is done against one backend
at a time; divergence creates bug-report magnets.

To keep the invariant:

- `hubzoid/loaders/*` (except `tools_local.py`) must not import from a
  runtime SDK. They return plain data.
- `hubzoid/tools/*` and `loaders/tools_local.py` may use OpenAI Agents SDK
  `FunctionTool` as the canonical tool shape. Other runtimes adapt via the
  four exposed fields (`name`, `description`, `params_json_schema`,
  `on_invoke_tool`).
- Runtime construction (`Agent(...)`, `ClaudeAgentOptions(...)`, runners,
  `query(...)`) lives only in `factory.py`, `factory_claude.py`, `factory_codex.py`,
  `runtime.py`, `server.py`, `cli.py`.
- When adding a tool or loader, sanity-check every supported backend. New tools
  should not rely on OpenAI-SDK-specific behavior the other runtime adapters
  can't replicate.

## License

By contributing, you agree your contribution is licensed under the Apache-2.0
License (see `LICENSE`), and you certify the DCO sign-off above.
