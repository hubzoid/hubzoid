"""The eval check for a learning: the hub's own eval cases, run before and after.

What it does, in order:

1. Picks the safe cases under ``evals/`` (at most ``limit``, 10 by default).
   A case that needs a tool to answer (``expect_tools``, ``forbid_tools``,
   ``expect_tool_args``, ``fake_tools``, ``real_tools``), a conversation of
   several turns, or that runs as another person is skipped and listed with
   its reason. No tool runs and no outside MCP server is contacted, because
   every call is one tool-free model call (``runtime.complete_once``).
2. Runs each case twice with a fixed yardstick: the same case, the same
   model, the same rubric and judge prompt. "Before" reads the file as the
   agent reads it today; "after" reads it with this learning applied. Nothing
   else differs.
3. Grades with ``contains`` and ``not_contains`` and, when the case has
   criteria, the eval judge's own prompt and score.
4. Runs a case whose result changed once more. The card says "confirmed" when
   the second run agrees, "not confirmed" when it does not.

Missing, skipped, failed and errored cases are listed apart and none counts
as passed. The result is stored in the activity log on the learning.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 10


def _skip_reason(case) -> str | None:
    if getattr(case, "fake_tools", None) or getattr(case, "real_tools", None):
        return "uses tool fixtures or real tools"
    if case.expect_tools or case.forbid_tools or getattr(case, "expect_tool_args", None):
        return "needs tools, which a test can't use"
    if getattr(case, "turns", None):
        return "has several turns"
    if getattr(case, "run_as", None):
        return "runs as another person"
    if not case.enabled:
        return "is turned off"
    if not (case.contains or case.not_contains or case.criteria):
        return "has nothing to grade (no contains, not_contains or criteria)"
    return None


def _texts(hub_dir: Path, ch: dict) -> tuple[tuple[str, str], tuple[str, str]]:
    """((system, reference) before, (system, reference) after) for this learning."""
    from ..learnings import service, view

    rel = ch["path"]
    raw = service._raw(hub_dir, rel)
    body = view.split_frontmatter(raw)[1] if raw is not None else ""
    others = [i for i in view.approved_for(hub_dir, rel) if i.id != ch["id"]]
    before, _ = view.apply(body, others)
    item = view.Item(ch["id"], rel, ch["kind"], ch.get("find_text"), ch.get("new_text"), ch["revision"])
    after, _ = view.apply(before, [item])
    if ch["status"] in ("retired", "reversed"):
        before, after = after, before    # checking a retirement: the "after" is the file without it
    main_raw = service._raw(hub_dir, "AGENTS.md") or ""
    main = view.body(hub_dir, Path(hub_dir) / "AGENTS.md", view.split_frontmatter(main_raw)[1])
    if rel == "AGENTS.md":
        return (before, ""), (after, "")
    return (main, f"Reference ({rel}, as you would read it):\n\n{before.strip()}"), \
        (main, f"Reference ({rel}, as you would read it):\n\n{after.strip()}")


_NOTE = ("\n\n[This is an eval check. You have no tools. Answer from your instructions and the reference "
         "below only.]")


def _answer(hub_dir: Path, system: str, reference: str, prompt: str, *, subject: str) -> str:
    from .. import runtime

    full = f"{reference}\n\n---\n\nQuestion: {prompt}" if reference else prompt
    out = runtime.complete_once(hub_dir, {"prompt": full, "system": system.strip() + _NOTE,
                                          "response_format": "text"},
                                subject=subject, surface="web", kind="learning_check")
    return (out.get("text") or "").strip()


def _grade(hub_dir: Path, case, answer: str, *, subject: str, spec: str) -> dict:
    from ..evals import assertions, judge

    clean = assertions.strip_chrome(answer)
    checks = assertions.check_contains(clean, case.contains) + assertions.check_not_contains(clean, case.not_contains)
    out = {"passed": all(c.passed for c in checks), "failed": [c.detail for c in checks if not c.passed]}
    if case.criteria:
        from .. import runtime

        prompt = judge.build_prompt(spec, case, clean, [], [])
        reply = runtime.complete_once(hub_dir, {"prompt": prompt, "response_format": "text"},
                                      subject=subject, surface="web", kind="learning_check_judge")
        score, _why = judge.parse_verdict(reply.get("text") or "")
        if score is None:
            raise RuntimeError("the judge's reply had no score")
        out["score"] = score
        if score < case.threshold:
            out["passed"] = False
            out["failed"].append(f"judge {score}/10, needs {case.threshold}")
    return out


def run(hub_dir: Path, lid: int, *, actor: str, limit: int = DEFAULT_LIMIT, answer=None) -> dict:
    """Run the check for one learning and store the result. ``answer`` is a test seam
    with the signature ``(system, reference, prompt) -> text``."""
    from ..evals import cases as eval_cases, judge
    from ..learnings import log as activity, service

    hub_dir = Path(hub_dir)
    ch = service.get(hub_dir, lid)
    if ch is None:
        raise service.LearningError("There is no such learning.", code="not_found", status=404)
    started = time.time()
    errors: list[tuple[str, str]] = []
    try:
        found = eval_cases.discover(hub_dir, strict=False, errors=errors)
    except Exception as exc:  # noqa: BLE001
        found, errors = [], [("evals", str(exc))]
    (b_sys, b_ref), (a_sys, a_ref) = _texts(hub_dir, ch)
    spec = judge.hub_spec(hub_dir)
    ask = answer or (lambda system, reference, prompt: _answer(hub_dir, system, reference, prompt,
                                                               subject=actor))
    results: list[dict] = []
    skipped = [{"case": name, "reason": f"could not be read: {why}"} for name, why in errors]
    ran = 0
    for case in found:
        why = _skip_reason(case)
        if why:
            skipped.append({"case": case.name, "reason": why})
            continue
        if ran >= limit:
            skipped.append({"case": case.name, "reason": f"over the limit of {limit} cases"})
            continue
        ran += 1
        row: dict = {"case": case.name}
        try:
            before = _grade(hub_dir, case, ask(b_sys, b_ref, case.prompt), subject=actor, spec=spec)
            after = _grade(hub_dir, case, ask(a_sys, a_ref, case.prompt), subject=actor, spec=spec)
            row.update(before=before, after=after, changed=before["passed"] != after["passed"])
            if row["changed"]:
                b2 = _grade(hub_dir, case, ask(b_sys, b_ref, case.prompt), subject=actor, spec=spec)
                a2 = _grade(hub_dir, case, ask(a_sys, a_ref, case.prompt), subject=actor, spec=spec)
                same = (b2["passed"], a2["passed"]) == (before["passed"], after["passed"])
                row["runs"] = 2
                row["confirmed"] = same
            else:
                row["runs"] = 1
        except Exception as exc:  # noqa: BLE001 - one case's error never hides the others
            from ..budgets import BudgetError

            # A spending limit says so in plain words, as everywhere else.
            row.update(error=(exc.message if isinstance(exc, BudgetError) else f"{type(exc).__name__}: {exc}")[:300])
        results.append(row)
    summary = {
        "ran": len([r for r in results if "error" not in r]),
        "errored": len([r for r in results if "error" in r]),
        "skipped": len(skipped),
        "better": len([r for r in results if r.get("changed") and r["after"]["passed"]]),
        "worse": len([r for r in results if r.get("changed") and not r["after"]["passed"]]),
        "same": len([r for r in results if "error" not in r and not r.get("changed")]),
    }
    if not found and not errors:
        summary["note"] = "This agent has no eval cases. Add some under evals/ to check learnings."
    out = {"learning": int(lid), "revision": ch["revision"], "at": time.time(), "seconds": round(time.time() - started, 1),
           "summary": summary, "cases": results, "skipped": skipped, "tools": "none (no tool ran, no MCP server contacted)"}
    activity.record(hub_dir, actor=actor, via="app", action="eval_check", kind="learning", target=lid, detail=out)
    return out


def latest(hub_dir: Path, lid: int) -> dict | None:
    from ..learnings import log as activity

    for e in activity.history(hub_dir, kind="learning", target=str(lid), limit=200):
        if e["action"] == "eval_check" and not e["refused"]:
            return e["detail"]
    return None


def line(result: dict | None, revision: int | None = None) -> str:
    """The one line on the card."""
    if not result:
        return "Eval checks not run."
    s = result["summary"]
    if s.get("note"):
        return s["note"]
    stale = " (for an earlier revision)" if revision is not None and result.get("revision") != revision else ""
    parts = [f"{s['ran']} ran"]
    if s["better"]:
        parts.append(f"{s['better']} better")
    if s["worse"]:
        parts.append(f"{s['worse']} worse")
    parts.append(f"{s['same']} unchanged")
    if s["skipped"]:
        parts.append(f"{s['skipped']} skipped")
    if s["errored"]:
        parts.append(f"{s['errored']} errored")
    return "Eval check: " + ", ".join(parts) + stale + "."
