"""HTTP pieces every control-plane route shares.

Errors are ``{"detail": {"code", "message", ...optional fields}}`` (the shape
``hubzoid.chat.common.error`` already uses), with optional ``fields``,
``retryable``, ``retry_after`` and ``current_revision`` beside the code. Each
response carries ``X-Request-ID``: the caller's own when it sent a sane one,
else a fresh UUID.
"""
from __future__ import annotations

import re
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException, Request

REQUEST_ID_HEADER = "X-Request-ID"
_SANE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def error(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    detail = {"code": code, "message": message}
    detail.update({k: v for k, v in extra.items() if v is not None})
    return HTTPException(status_code=status, detail=detail)


def conflict(current_revision: int | None, what: str = "this") -> HTTPException:
    return error(409, "revision_conflict",
                 f"Someone changed {what} since you loaded it. Reload and apply again.",
                 current_revision=current_revision)


#: The largest JSON body a control-plane route reads (#6): settings documents
#: are small, and a bigger body is refused before it is read in full.
BODY_LIMIT = 1024 * 1024


async def body(request: Request, limit: int = BODY_LIMIT) -> dict:
    """The JSON object body, counting bytes as they arrive: 413
    ``request_too_large`` past ``limit``, before the rest is read."""
    import json

    from starlette.requests import ClientDisconnect

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise error(413, "request_too_large", "That request is too large.")
    chunks, size = [], 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise error(413, "request_too_large", "That request is too large.")
            chunks.append(chunk)
    except ClientDisconnect:
        raise error(400, "client_disconnected", "The request ended before its body arrived.") from None
    try:
        data = json.loads(b"".join(chunks))
    except Exception as exc:  # noqa: BLE001
        raise error(400, "invalid_request", "The request body is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise error(400, "invalid_request", "The request body must be a JSON object.")
    return data


def idempotency_key(request: Request) -> str | None:
    return request.headers.get("idempotency-key")


def expected_revision(value: Any, *, allow_absent: bool = True) -> int | None:
    """``expected_revision`` from a body: an integer >= 0, or ``"absent"``
    (create only) which maps to None. Missing is invalid."""
    if value == "absent" and allow_absent:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise error(400, "invalid_request",
                    "expected_revision is required: the revision you loaded, or \"absent\" to create.")
    return value


def install_request_ids(app: FastAPI) -> None:
    """Echo or mint ``X-Request-ID`` on every response (once per app)."""
    if getattr(app.state, "hz_request_ids", False):
        return
    app.state.hz_request_ids = True

    @app.middleware("http")
    async def _request_id(request: Request, call_next):
        incoming = request.headers.get(REQUEST_ID_HEADER) or ""
        rid = incoming if _SANE_ID.match(incoming) else str(uuid.uuid4())
        request.state.request_id = rid
        response = await call_next(request)
        response.headers.setdefault(REQUEST_ID_HEADER, rid)
        return response
