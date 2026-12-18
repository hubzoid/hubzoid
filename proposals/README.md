# proposals/

A bigger or design-level change to Hubzoid comes with a short proposal: what you
want to change and why, in plain language. Where it goes depends on whether you
have code yet (see [`CONTRIBUTING.md`](../CONTRIBUTING.md)).

- **You have code, even rough code.** Open one draft PR with the code and put the
  proposal at the top of the PR description. You don't need a file here. Add one
  in the same PR only if the reasoning is worth keeping after it merges.
- **You want agreement before writing any code.** Write the proposal as a file in
  this folder and open a PR with just that file. We discuss it in the PR, and once
  it's agreed and merged, we (or an agent) build it. This is also the lane for
  non-developers who want to shape Hubzoid.

Small fixes and clear features don't need a proposal at all. Just open a PR with
the code.

## Writing a proposal file

1. Copy [`TEMPLATE.md`](TEMPLATE.md) to `proposals/YYYY-MM-DD-<slug>.md`.
2. Fill it in. A thin idea with honest gaps is fine, better than an inflated one.
3. Open a PR with only that file. Title: `proposal: <what it is>`.

The [`propose-change`](../skills/propose-change.md) skill will do all of this
with you if you point a coding agent at it.

The same sections work at the top of a draft PR: the problem, what should
happen, scope and non-goals, and open questions.
