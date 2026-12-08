#!/usr/bin/env python3
"""Atheris harness: daemon bearer-token auth parsing and versioned JSON schema gate.

Properties:
* ``_extract_bearer_token`` and ``_authorization_header`` never raise on
  arbitrary header bytes/strings;
* non-Bearer schemes, empty tokens, and missing headers return ``None``;
* ``BearerAuthMiddleware`` rejects wrong/missing tokens with 401/403, passes
  valid tokens to the inner app with CORS headers, short-circuits ``OPTIONS``
  with 204, and never leaks the expected bearer token in error responses;
* ``read_versioned`` accepts only JSON objects whose ``schema_version`` equals
  ``expected_schema`` and raises ``SchemaVersionUnsupportedError`` or
  ``json.JSONDecodeError`` on anything else.

Run: ``python fuzz/fuzz_auth_and_schemas.py -atheris_runs=100000 fuzz/corpus/auth_and_schemas``
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fuzz_common import Provider, instrument, main

with instrument(__name__ == "__main__"):
    from sov_daemon.auth import (
        BearerAuthMiddleware,
        _authorization_header,
        _extract_bearer_token,
    )
    from sov_engine.schemas import SchemaVersionUnsupportedError, read_versioned


async def _invoke_middleware(
    middleware: BearerAuthMiddleware,
    method: str,
    headers: list[tuple[bytes, bytes]],
) -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
    status = 0
    resp_headers: list[tuple[bytes, bytes]] = []
    body_chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, resp_headers
        if message["type"] == "http.response.start":
            status = int(message["status"])
            resp_headers = list(message.get("headers", []))
        elif message["type"] == "http.response.body":
            body_chunks.append(bytes(message.get("body", b"")))

    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": "/health",
        "headers": headers,
    }
    await middleware(scope, receive, send)
    return status, b"".join(body_chunks), resp_headers


def _run_checks(data: bytes, work_dir: Path) -> None:
    p = Provider(data)
    mode = p.int_in_range(0, 2)

    if mode == 0:
        # Mode 0: header extraction + bearer parsing invariants
        raw_header = p.bytes(p.int_in_range(0, 96))
        scope: dict[str, Any] = {
            "type": "http",
            "headers": [(b"authorization", raw_header)],
        }
        extracted_hdr = _authorization_header(scope)
        tok = _extract_bearer_token(extracted_hdr)
        assert tok is None or (isinstance(tok, str) and len(tok) > 0 and tok == tok.strip())

        if tok is not None and extracted_hdr is not None:
            scheme = extracted_hdr.split(None, 1)[0]
            assert scheme.lower() == "bearer"

    elif mode == 1:
        # Mode 1: ASGI BearerAuthMiddleware gating + zero token-leakage invariant
        expected = "tok_" + (p.text(24).replace("\r", "").replace("\n", "").strip() or "secret")
        presented_raw = p.bytes(p.int_in_range(0, 64))
        method = p.pick(("GET", "POST", "OPTIONS", "HEAD"))

        async def ok_app(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        mw = BearerAuthMiddleware(ok_app, expected_token=expected)
        headers = [(b"authorization", presented_raw)] if p.bool() else []
        status, body, resp_headers = asyncio.run(_invoke_middleware(mw, method, headers))

        header_names = {k.lower() for k, _ in resp_headers}
        assert b"access-control-allow-origin" in header_names

        if method == "OPTIONS":
            assert status == 204
        else:
            parsed_tok = _extract_bearer_token(_authorization_header({"headers": headers}))
            if parsed_tok is None:
                assert status == 401
                assert expected.encode("utf-8") not in body
            elif parsed_tok == expected:
                assert status == 200
                assert body == b"ok"
            else:
                assert status == 403
                assert expected.encode("utf-8") not in body

    else:
        # Mode 2: read_versioned forward-bump and malformed JSON boundary
        schema_path = work_dir / "versioned.json"
        expected_ver = p.int_in_range(1, 5)
        if p.bool():
            schema_path.write_text(p.rest_text(), encoding="utf-8")
        else:
            found_ver = p.pick((-1, 0, 1, 2, 99, None, "1", True))
            payload: Any = (
                {"schema_version": found_ver, "data": p.text(16)}
                if p.bool()
                else [{"schema_version": expected_ver}]
            )
            schema_path.write_text(json.dumps(payload), encoding="utf-8")

        try:
            doc = read_versioned(schema_path, expected_schema=expected_ver, file_class="fuzz-doc")
        except (SchemaVersionUnsupportedError, json.JSONDecodeError):
            pass
        else:
            assert isinstance(doc, dict)
            assert doc.get("schema_version") == expected_ver


def check_auth_and_schemas(data: bytes, *, work_dir: Path | None = None) -> None:
    if work_dir is not None:
        _run_checks(data, work_dir)
        return
    with tempfile.TemporaryDirectory() as tmp:
        _run_checks(data, Path(tmp))


def TestOneInput(data: bytes) -> None:  # noqa: N802
    check_auth_and_schemas(data)


if __name__ == "__main__":
    sys.exit(main(TestOneInput))
