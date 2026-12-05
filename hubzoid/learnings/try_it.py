"""Try it: one preview turn with a suggested learning applied, before anyone
approves it.

The safest boundary there is: a single model call with no tools at all, on a
separate copy of the text (the main instructions and the file as the agent
would read them with the suggestion applied). Nothing acts, nothing is
written, no memory is read or saved, no offer is made, no workflow starts.
The tools the agent would have had are listed as not available.
"""
from __future__ import annotations

from pathlib import Path

from . import service, view


def _acting_tools(hub_dir: Path) -> list[str]:
    names: list[str] = []
    try:
        from ..loaders import tools_local

        names += sorted(tools_local.load_all(hub_dir))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..loaders import mcp as mcp_loader

        names += sorted(getattr(s, "name", str(s)) for s in (mcp_loader.load_all(hub_dir) or []))
    except Exception:  # noqa: BLE001
        pass
    return names


def preview(hub_dir: Path, lid: int, question: str, *, viewer: str) -> dict:
    ch = service.get(hub_dir, lid)
    if ch is None:
        raise service.LearningError("Learning not found.", code="not_found", status=404)
    q = " ".join(str(question or "").split())[:2000]
    if not q:
        raise service.LearningError("Type a question first.", code="missing_question")
    rel = ch["path"]
    raw = service._raw(hub_dir, rel)
    base_body = view.split_frontmatter(raw)[1] if raw is not None else ""
    others = [i for i in view.approved_for(hub_dir, rel) if i.id != ch["id"]]
    base, _ = view.apply(base_body, others)
    item = view.Item(ch["id"], rel, ch["kind"], ch.get("find_text"), ch.get("new_text"), ch["revision"])
    after, st = view.apply(base, [item])
    main_raw = service._raw(hub_dir, "AGENTS.md") or ""
    main = view.body(hub_dir, Path(hub_dir) / "AGENTS.md", view.split_frontmatter(main_raw)[1])
    if rel == "AGENTS.md":
        main = after
    system = (main.strip() + "\n\n[This is a preview turn. You have no tools. Answer from the text below and your "
              "instructions only. If the answer would need a tool, say which kind of action you would take.]")
    prompt = (f"Reference ({rel}, as you would read it):\n\n{after.strip()}\n\n---\n\nQuestion: {q}"
              if rel != "AGENTS.md" else f"Question: {q}")
    from .. import runtime

    out = runtime.complete_once(hub_dir, {"prompt": prompt, "system": system, "response_format": "text"},
                                subject=viewer, surface="web", kind="try_learning")
    return {"answer": (out.get("text") or "").strip(), "model": out.get("model"),
            "state": st.get(ch["id"]), "saved": False,
            "not_available": _acting_tools(hub_dir),
            "note": "Preview only: no tools, nothing saved, no memory read, no offers."}
