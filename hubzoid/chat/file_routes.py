"""Routes for files and artifacts (``hubzoid.chat.file_service``).

  POST   /api/chat/files                            multipart ``file``, one request -> 201 the file
  GET    /api/chat/files[?conversation_id=]         your files, or a conversation's
  GET    /api/chat/files/{id}                       one file's descriptor
  GET    /api/chat/files/{id}/content               the bytes (Range; attachment unless a safe image)
  GET    /api/chat/files/{id}/preview               a text preview
  GET    /api/chat/files/{id}/references            where it is used (that you can see)
  DELETE /api/chat/files/{id}/references/{ref}      remove one use (bytes stay while others use it)
  DELETE /api/chat/files/{id}                       delete (only when nothing uses it)
  POST   /api/conversations/{id}/files/reuse        {file_id}: attach a file you can read, no new bytes
  *      /api/chat/files/uploads[...]               410: one request to POST /api/chat/files instead
  POST   /api/chat/files/doctor                     storage write probe (hub managers)
  GET    /api/chat/artifacts?conversation_id=       a conversation's artifacts and versions
  GET    /api/chat/artifacts/{id}
  GET    /api/chat/artifacts/{id}/versions/{v}/content   ?as=text, ?as=table (CSV/Excel rows), or the bytes
  POST   /api/chat/artifacts/{id}/versions          {content, base_version_id, expected_revision}
  GET    /api/chat/artifact-frame                   the sandboxed viewer frame (no network)

``POST /api/chat/files`` is the one upload for every caller outside the bridge
process (``hubzoid.attachments``): the web app and the API with a sign-in or a
personal key, and an app's embedded chat with its token. Slack, Telegram and
WhatsApp send the same multipart request to the bridge's internal
``/v1/files`` with the bridge key (the edge never forwards it). It needs no
conversation, so the first message can carry files. The returned ``file_id`` goes in the message's file part, and
the server attaches it to the chat when it saves the message.
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from .. import attachments
from ..artifacts import csp as artifact_csp
from ..control import authz
from . import files as files_mod
from . import engine_routes as er
from .common import error
from .file_service import FileService, service_for

SAFE_INLINE = {"image/png", "image/jpeg", "image/gif", "image/webp"}

def child_csp() -> str:
    """The generated document's own policy (``artifacts.csp``): scripts and
    styles inline or from the chart CDNs, media from data/blob only, no
    network requests, no frames, no forms."""
    return artifact_csp.policy()


def frame_csp() -> str:
    """The wrapper frame's policy. Its only child is a blob: document it made
    itself, so a generated page can't navigate itself (or anything) to a
    remote address. The blob: child inherits this policy and both apply, so it
    allows everything the child's own policy allows.

    No ``frame-ancestors`` here: Safari (WebKit) applies an inherited
    ``frame-ancestors`` to the blob: child, where the wrapper's sandboxed
    origin is opaque and never matches ``'self'``, so the page stayed blank.
    ``X-Frame-Options: SAMEORIGIN`` on the response keeps the wrapper framed
    only by the app, and a blob: document does not inherit it."""
    return artifact_csp.policy(frames="blob:") + "; child-src blob:"


#: Runs first inside the generated document (before the page's own code), with
#: the same policy as the page. It only reports: the page's width (so the frame
#: can fit a wide page to the panel) and the host of a script, style, font or
#: image the policy blocked or that failed to load (never a path or query).
#: The page could fake these messages; they change nothing but the frame's
#: scale and a notice, and the frame checks their shape.
PROBE = r"""(function () {
  // Runs inside the preview page. Reports two things to the frame around it:
  // what the preview policy blocked or what failed to load (host and kind,
  // so the notice can say what would help), and how wide the page is laid
  // out, again whenever it changes (late charts, content added by scripts).
  var G = __GEN__, sent = {}, last = "", timer = null;
  function post(m) { m.gen = G; try { parent.postMessage(m, "*"); } catch (e) {} }
  function host(u) {
    try { var h = new URL(u).hostname; return /^[A-Za-z0-9.-]{1,253}$/.test(h) ? h.toLowerCase() : ""; }
    catch (e) { return ""; }
  }
  // The effective directive names what was blocked: code (scripts and
  // styles), media (images, fonts, audio, video), connect (fetch, XHR,
  // websockets: never allowed in a preview) or frame.
  function what(directive) {
    var d = String(directive || "").replace(/-(elem|attr)$/, "");
    if (d === "script-src" || d === "style-src" || d === "worker-src") return "code";
    if (d === "img-src" || d === "font-src" || d === "media-src") return "media";
    if (d === "connect-src") return "connect";
    if (d === "frame-src" || d === "child-src") return "frame";
    return "";
  }
  function report(h, why, kind) {
    // One notice a host and kind: a load that failed because the policy
    // blocked it is reported as blocked, never also as a network failure.
    var k = h + " " + kind;
    if (h && kind && !sent[k]) { sent[k] = 1; post({ type: "hz-blocked", host: h, why: why, what: kind }); }
  }
  document.addEventListener("securitypolicyviolation", function (e) {
    report(host(e.blockedURI), "blocked", what(e.effectiveDirective || e.violatedDirective));
  });
  window.addEventListener("error", function (e) {
    var t = e.target, src = t && t !== window && (t.src || t.href);
    if (!src) return;
    var tag = String(t.tagName || "").toLowerCase();
    var kind = tag === "script" || tag === "link" ? "code" : (tag === "img" || tag === "video" || tag === "audio" || tag === "source") ? "media" : "";
    var h = host(src);
    setTimeout(function () { report(h, "failed", kind); }, 50);   // a policy block reports first
  }, true);
  function size() {
    timer = null;
    var d = document.documentElement, b = document.body;
    var m = { type: "hz-size", width: Math.max(d.scrollWidth, b ? b.scrollWidth : 0), view: window.innerWidth };
    var key = m.width + "x" + m.view;
    if (key !== last) { last = key; post(m); }
  }
  function soon() { if (!timer) timer = setTimeout(size, 200); }   // at most five times a second
  window.addEventListener("load", function () {
    size();
    try { new MutationObserver(soon).observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true }); } catch (e) {}
    try { var r = new ResizeObserver(soon); r.observe(document.documentElement); if (document.body) r.observe(document.body); } catch (e) {}
    setTimeout(soon, 400); setTimeout(soon, 1500);
  });
  window.addEventListener("message", function (e) {
    if (e.source === parent && e.data && e.data.type === "hz-measure") { last = ""; size(); }
  });
})();"""

FRAME_PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Preview</title>
<style>html,body{margin:0;height:100%;overflow:hidden;background:#fff}iframe{border:0;width:100%;height:100%;display:block;transform-origin:0 0}</style>
</head><body><iframe id="f" sandbox="allow-scripts" referrerpolicy="no-referrer" title="Preview"></iframe>
<script>
(function () {
  // Fit to width: a page laid out wider than the panel is shown at its own
  // width, scaled down to fit (never below MIN, so text stays readable; past
  // that it scrolls). The page lays out at a fixed width, so a responsive
  // chart never chases its own size. "Actual size" turns it off.
  // It settles: the width only grows (to at most 20000px), only from a
  // measurement taken at the width the page is laid out at now, and only
  // when the page overflows that width. A window resize starts over.
  var MIN = 0.6;
  var frame = document.getElementById("f"), url = null, gen = 0, fit = true, need = 0, sent = {};
  var meta = '<meta http-equiv="Content-Security-Policy" content="' + __CSP__ + '">';
  var probe = __PROBE__;
  function head() { return meta + "<script>" + probe.replace("__GEN__", String(gen)) + "<\/script>"; }
  function svg(source) {
    // An SVG with a fixed width and height but no viewBox can't scale: give it one.
    return source.replace(/<svg\b[^>]*>/i, function (tag) {
      if (/\sviewBox\s*=/i.test(tag)) return tag;
      var w = /\swidth\s*=\s*["']?\s*([\d.]+)(px)?\s*["'\s>]/i.exec(tag), h = /\sheight\s*=\s*["']?\s*([\d.]+)(px)?\s*["'\s>]/i.exec(tag);
      return w && h ? tag.replace(/^<svg/i, '<svg viewBox="0 0 ' + parseFloat(w[1]) + " " + parseFloat(h[1]) + '"') : tag;
    });
  }
  function wrap(kind, source) {
    if (kind === "svg") return "<!doctype html><html><head>" + head() +
      "<style>body{margin:0}svg{display:block;max-width:100%;height:auto}</style></head><body>" + svg(source) + "</body></html>";
    var m = /^\s*<!doctype[^>]*>/i.exec(source);
    return m ? m[0] + head() + source.slice(m[0].length) : "<!doctype html>" + head() + source;
  }
  function layout() {
    var w = document.documentElement.clientWidth, h = document.documentElement.clientHeight;
    var wide = need > w + 1, s = 1, width = w;
    if (fit && wide) { s = Math.max(MIN, w / need); width = Math.min(need, Math.floor(w / MIN)); }
    frame.style.width = s < 1 ? width + "px" : "100%";
    frame.style.height = s < 1 ? Math.ceil(h / s) + "px" : "100%";
    frame.style.transform = s < 1 ? "scale(" + s + ")" : "";
    window.parent.postMessage({ type: "hz-frame-fit", wide: wide, scale: Math.round(s * 100) / 100 }, "*");
  }
  function remeasure() {
    need = 0;
    layout();
    if (frame.contentWindow) frame.contentWindow.postMessage({ type: "hz-measure" }, "*");
  }
  window.addEventListener("message", function (e) {
    var d = e.data || {};
    if (e.source === window.parent) {
      if (d.type === "hz-fit") { fit = !!d.fit; layout(); return; }
      if (d.type !== "hz-render" || typeof d.source !== "string") return;
      if (url) URL.revokeObjectURL(url);
      gen += 1; need = 0; sent = {};
      layout();
      url = URL.createObjectURL(new Blob([wrap(d.kind, d.source)], { type: "text/html" }));
      frame.src = url;
      return;
    }
    if (e.source !== frame.contentWindow || d.gen !== gen) return;   // only the current page
    if (d.type === "hz-size" && typeof d.width === "number" && typeof d.view === "number") {
      // Measured at the width the page is laid out at now; grow, never shrink, until a re-measure.
      if (Math.abs(d.view - frame.clientWidth) <= 2 && d.width > d.view + 1 && d.width > need) {
        need = Math.min(d.width, 20000);
        layout();
      }
    } else if (d.type === "hz-blocked" && typeof d.host === "string" && /^[a-z0-9.-]{1,253}$/.test(d.host) &&
               (d.why === "blocked" || d.why === "failed") && /^(code|media|connect|frame)$/.test(d.what) &&
               !sent[d.host + d.why + d.what]) {
      sent[d.host + d.why + d.what] = 1;
      window.parent.postMessage({ type: "hz-frame-blocked", host: d.host, why: d.why, what: d.what }, "*");
    }
  });
  var timer = null;
  window.addEventListener("resize", function () { clearTimeout(timer); timer = setTimeout(remeasure, 150); });
  window.parent.postMessage({ type: "hz-frame-ready" }, "*");
})();
</script></body></html>"""


def frame_page() -> str:
    return FRAME_PAGE.replace("__CSP__", json.dumps(child_csp())).replace("__PROBE__", json.dumps(PROBE))


def _range(header: str | None, size: int) -> tuple[int, int | None] | None:
    if not header:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        raise error(416, "invalid_range", "That byte range is not valid.")
    if not m.group(1):
        n = int(m.group(2))
        return max(0, size - n), size - 1
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start > end or start >= size:
        raise error(416, "invalid_range", "That byte range is outside the file.")
    return start, min(end, size - 1)


def _bytes_response(desc: dict, data: bytes, *, inline: bool, rng: tuple[int, int | None] | None) -> Response:
    mime = desc["mime_type"]
    show = inline and mime in SAFE_INLINE
    name = quote(desc.get("name") or "file")
    headers = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'",
               "Cache-Control": "private, no-store", "ETag": f'"{desc.get("content_sha256", "")}"',
               "Accept-Ranges": "bytes", "Referrer-Policy": "no-referrer",
               "Content-Disposition": f"{'inline' if show else 'attachment'}; filename*=UTF-8''{name}"}
    media = mime if show else "application/octet-stream"
    if rng is not None:
        start, end = rng
        headers["Content-Range"] = f"bytes {start}-{end}/{desc['size_bytes']}"
        return Response(data, status_code=206, media_type=media, headers=headers)
    return Response(data, media_type=media, headers=headers)


def mount(app: FastAPI, ctx) -> FileService:
    engine = ctx.engine
    svc = service_for(ctx.hub_dir, engine.engine, ctx.hub, engine)
    ctx.files = svc
    svc.notify = lambda cid: engine.notify(cid)  # the current chain (search indexing joins it later)
    try:
        svc.recover()
    except Exception:  # noqa: BLE001 - never block the bridge start
        pass
    call = er.call

    def _reuse(actor, file_id: str, cid: str) -> dict:
        """Attach a file the person may read to a conversation they may write in."""
        try:
            part = attachments.attach_conversation(ctx.hub_dir, actor, file_id, cid)
        except attachments.AttachmentError as exc:
            raise error(404 if exc.status == 400 else exc.status, exc.code, exc.message)
        return {**part, "id": file_id}

    async def actor_of(request: Request, mutation: bool = False):
        user = await (ctx.mutation(request) if mutation else ctx.user(request))
        return user, await asyncio.to_thread(engine.actor, user)

    # -- uploads ---------------------------------------------------------------------------
    async def uploader(request: Request) -> str:
        """Who the upload belongs to: an app's person (embedded chat token), or
        the signed-in person or their key. A bridge key is refused here (this
        route is public behind the edge); channels upload to the bridge's
        internal ``/v1/files``."""
        raw = request.headers.get("authorization", "")
        token = raw[7:].strip() if raw[:7].lower() == "bearer " else ""
        if token and not token.startswith("hzp_") and token in set(ctx.settings.bridge_api_keys):
            raise error(401, "unauthenticated", "Bridge keys upload to the bridge's own /v1/files.")
        from ..auth.sessions import app_bearer

        if token.count(".") == 2 and not token.startswith("hzp_") and not app_bearer(request, ctx.hub_dir):
            # An embedding app's person. An API app's machine token is an
            # account credential instead, handled below like a key.
            from ..embed import agui

            caller = await agui._caller(request, ctx.hub_dir)
            agui._hub_allowed(ctx, caller)
            return caller.subject
        user, actor = await actor_of(request, True)
        await ctx.may_use_hub(user)
        return actor.id

    @app.post("/api/chat/files", status_code=201)
    async def upload(request: Request):
        if not svc.settings()["enabled"]:
            raise error(403, "feature_disabled", "File uploads are turned off for this deployment.")
        owner = await uploader(request)
        name, mime, payload = await files_mod.receive_one(request, int(ctx.settings.max_upload_bytes))
        desc = await call(attachments.save, ctx.hub_dir, payload, name, mime, owner)
        return JSONResponse({**desc, "id": desc["file_id"], "mime": desc["mime_type"], "size": desc["size_bytes"],
                             "kind": attachments.kind_of(desc["mime_type"])}, status_code=201)

    @app.api_route("/api/chat/files/uploads", methods=["POST"])
    @app.api_route("/api/chat/files/uploads/{rest:path}", methods=["PUT", "POST", "DELETE"])
    async def chunked_gone(request: Request, rest: str = ""):
        raise error(410, "upload_route_gone", "Upload each file in one request to POST /api/chat/files "
                                              "(multipart field 'file'), then send its file_id in the message.")

    # -- files -------------------------------------------------------------------------------
    @app.get("/api/chat/files")
    async def list_files(request: Request):
        _, actor = await actor_of(request)
        q = request.query_params
        return await call(svc.list, actor, conversation_id=q.get("conversation_id"),
                          limit=int(q.get("limit") or 50), cursor=q.get("cursor"))

    @app.get("/api/chat/files/{file_id}")
    async def get_file(file_id: str, request: Request):
        _, actor = await actor_of(request)
        return await call(svc.get, actor, file_id)

    @app.get("/api/chat/files/{file_id}/content")
    async def content(file_id: str, request: Request):
        _, actor = await actor_of(request)
        desc = await call(svc.get, actor, file_id)
        rng = _range(request.headers.get("range"), desc["size_bytes"])
        desc, data = await call(svc.content, actor, file_id, start=rng[0] if rng else 0, end=rng[1] if rng else None)
        return _bytes_response(desc, data, inline=request.query_params.get("disposition") == "inline", rng=rng)

    @app.get("/api/chat/files/{file_id}/preview")
    async def preview(file_id: str, request: Request):
        _, actor = await actor_of(request)
        q = request.query_params
        return await call(svc.preview, actor, file_id, offset=int(q.get("offset") or 0), limit=int(q.get("limit") or 200))

    @app.get("/api/chat/files/{file_id}/references")
    async def refs(file_id: str, request: Request):
        _, actor = await actor_of(request)
        return {"items": await call(svc.references_of, actor, file_id)}

    @app.delete("/api/chat/files/{file_id}/references/{ref_id}", status_code=204)
    async def detach(file_id: str, ref_id: str, request: Request):
        _, actor = await actor_of(request, True)
        await call(svc.detach, actor, file_id, ref_id)
        return Response(status_code=204)

    @app.delete("/api/chat/files/{file_id}")
    async def delete_file(file_id: str, request: Request):
        _, actor = await actor_of(request, True)
        body = await er.read_json(request)
        return JSONResponse(await call(svc.delete, actor, file_id, body.get("expected_revision")), status_code=202)

    @app.post("/api/conversations/{cid}/files/reuse", status_code=201)
    async def reuse(cid: str, request: Request):
        user, actor = await actor_of(request, True)
        await ctx.may_use_hub(user)
        body = await er.read_json(request)
        part = await call(_reuse, actor, str(body.get("file_id") or ""), cid)
        return JSONResponse(part, status_code=201)

    @app.post("/api/chat/files/doctor")
    async def doctor(request: Request):
        user, _ = await actor_of(request, True)
        p = await asyncio.to_thread(authz.principal_for, user, ctx.hub_dir)
        if not p.can("admin.diagnostics.run", ctx.hub):
            raise authz.denied("admin.diagnostics.run")
        body = await er.read_json(request)
        return await asyncio.to_thread(svc.doctor, write_probe=body.get("write_probe", True) is not False)

    # -- artifacts ---------------------------------------------------------------------------
    @app.get("/api/chat/artifacts")
    async def list_artifacts(request: Request):
        _, actor = await actor_of(request)
        return {"items": await call(svc.list_artifacts, actor, request.query_params.get("conversation_id") or "")}

    @app.get("/api/chat/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str, request: Request):
        _, actor = await actor_of(request)
        return await call(svc.get_artifact, actor, artifact_id)

    @app.get("/api/chat/artifacts/{artifact_id}/versions/{version_id}/content")
    async def version_content(artifact_id: str, version_id: str, request: Request):
        _, actor = await actor_of(request)
        art, ver, data = await call(svc.version_content, actor, artifact_id, version_id)
        desc = {"mime_type": ver["mime_type"], "name": ver["name"], "size_bytes": len(data),
                "content_sha256": next((v["content_sha256"] for v in art["versions"]
                                        if v["version_id"] == ver["version_id"]), "")}
        if request.query_params.get("as") == "table":
            # A spreadsheet or CSV as rows of plain text, read here (table_preview).
            from .. import table_preview

            try:
                out = await asyncio.to_thread(table_preview.table, ver["name"] or art["title"], data)
            except table_preview.TablePreviewError as exc:
                raise error(422, "preview_unsupported", exc.message)
            return JSONResponse({"version": ver, **out}, headers={"Cache-Control": "private, no-store"})
        if request.query_params.get("as") == "text":
            # The viewer reads a version's source as text and renders it itself,
            # inside the sandboxed frame; it is never served as a page here.
            return JSONResponse({"version": ver, "text": data.decode("utf-8", "replace")},
                                headers={"Cache-Control": "private, no-store"})
        return _bytes_response(desc, data, inline=request.query_params.get("disposition") == "inline", rng=None)

    @app.post("/api/chat/artifacts/{artifact_id}/versions", status_code=201)
    async def revise(artifact_id: str, request: Request):
        _, actor = await actor_of(request, True)
        body = await er.read_json(request, er.MESSAGE_BODY_LIMIT)
        text = body.get("content")
        if not isinstance(text, str):
            raise error(422, "validation_failed", "content is the new version's text.")
        return JSONResponse(await call(svc.revise, actor, artifact_id, content=text.encode(),
                                       base_version_id=body.get("base_version_id"),
                                       expected_revision=body.get("expected_revision")), status_code=201)

    @app.get("/api/chat/artifact-frame")
    async def artifact_frame():
        return HTMLResponse(frame_page(), headers={"Content-Security-Policy": frame_csp(), "X-Frame-Options": "SAMEORIGIN",
                                                 "X-Content-Type-Options": "nosniff",
                                                 "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache"})

    return svc
