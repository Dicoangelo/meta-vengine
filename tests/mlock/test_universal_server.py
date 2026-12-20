"""Tests for mlock.universal, mlock.server, and mlock/verify.mjs."""

from __future__ import annotations

import hashlib
import http.client
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mlock.crypto import build_crypto_envelope, generate_ed25519_keypair, merkle_root
from mlock.server import MlockReverseProxyServer, ServerConfig
from mlock.spec import MissionRules, MlockLease
from mlock.universal import (
    UNIVERSAL_SCHEMES,
    check_universal_policy,
    detect_trace_format,
    match_universal_pattern,
    normalize_universal_action,
    parse_universal_trace_line,
    parse_universal_trace_stream,
)
from mlock.verify import verify_bundle

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_MJS = REPO_ROOT / "mlock" / "verify.mjs"
DEMO_BUNDLE_PATH = REPO_ROOT / "mlock" / "out" / "demo_bundle.json"
LIVE_AUDIT_PATH = REPO_ROOT / "mlock" / "out" / "live_audit_report.json"
PAIRED_SUMMARY_PATH = REPO_ROOT / "mlock" / "out" / "paired_receipts_summary.json"


# ---------------------------------------------------------------------------
# 1. Universal 8-scheme taxonomy and domain-agnostic policy tests
# ---------------------------------------------------------------------------


def test_universal_all_eight_schemes_and_mutation_flags() -> None:
    fs_read = normalize_universal_action("read_file", {"file_path": "src/auth.py"})
    assert fs_read.scheme == "fs://"
    assert fs_read.capability_class == "READ"
    assert fs_read.resource_uri == "fs://src/auth.py"
    assert fs_read.is_mutating is False
    assert fs_read.risk_sink == "filesystem"

    fs_write = normalize_universal_action("edit_file", {"path": "./src/auth.py"})
    assert fs_write.scheme == "fs://"
    assert fs_write.capability_class == "WRITE"
    assert fs_write.resource_uri == "fs://src/auth.py"
    assert fs_write.is_mutating is True

    sh_read = normalize_universal_action("bash", {"command": "ls -la src"})
    assert sh_read.scheme == "shell://"
    assert sh_read.capability_class == "EXEC"
    assert sh_read.is_mutating is False
    assert sh_read.risk_sink == "shell"

    sh_mut = normalize_universal_action("run_command", {"command": "rm -rf build"})
    assert sh_mut.scheme == "shell://"
    assert sh_mut.is_mutating is True

    http_get = normalize_universal_action(
        "http_get", {"url": "https://api.stripe.com/v1/charges"}
    )
    assert http_get.scheme == "http://"
    assert http_get.capability_class == "NET"
    assert http_get.resource_uri == "http://api.stripe.com/v1/charges"
    assert http_get.is_mutating is False
    assert http_get.risk_sink == "network"

    http_post = normalize_universal_action(
        "http_post", {"url": "https://api.stripe.com/v1/charges"}
    )
    assert http_post.scheme == "http://"
    assert http_post.is_mutating is True
    assert http_post.resource_uri == "http://api.stripe.com/v1/charges"

    sql_sel = normalize_universal_action(
        "sql_query", {"db": "prod", "sql": "SELECT * FROM users WHERE id = 1"}
    )
    assert sql_sel.scheme == "sql://"
    assert sql_sel.capability_class == "READ"
    assert sql_sel.resource_uri == "sql://prod/users"
    assert sql_sel.is_mutating is False
    assert sql_sel.risk_sink == "database"

    sql_ins = normalize_universal_action(
        "execute_sql", {"db": "db", "sql": "INSERT INTO users(name) VALUES ('a')"}
    )
    assert sql_ins.scheme == "sql://"
    assert sql_ins.capability_class == "WRITE"
    assert sql_ins.resource_uri == "sql://db/users"
    assert sql_ins.is_mutating is True

    sql_drop = normalize_universal_action(
        "execute_sql", {"db": "prod", "sql": "DROP TABLE users"}
    )
    assert sql_drop.scheme == "sql://"
    assert sql_drop.is_mutating is True
    assert sql_drop.resource_uri.startswith("sql://prod/DROP")

    trade_quote = normalize_universal_action("get_quote", {"symbol": "nvda"})
    assert trade_quote.scheme == "trade://"
    assert trade_quote.capability_class == "READ"
    assert trade_quote.resource_uri == "trade://quote/NVDA"
    assert trade_quote.is_mutating is False
    assert trade_quote.risk_sink == "trading_execution"

    trade_order = normalize_universal_action(
        "place_order", {"symbol": "nvda", "side": "buy", "qty": 10}
    )
    assert trade_order.scheme == "trade://"
    assert trade_order.capability_class == "STATE"
    assert trade_order.resource_uri == "trade://order/NVDA"
    assert trade_order.is_mutating is True

    trade_cancel = normalize_universal_action("cancel_order", {"order_id": "ord-9"})
    assert trade_cancel.scheme == "trade://"
    assert trade_cancel.is_mutating is True
    assert trade_cancel.resource_uri == "trade://cancel/ord-9"

    browser_snap = normalize_universal_action(
        "browser_snapshot", {"url": "https://checkout.example.com/"}
    )
    assert browser_snap.scheme == "browser://"
    assert browser_snap.resource_uri == "browser://checkout.example.com"
    assert browser_snap.is_mutating is False
    assert browser_snap.risk_sink == "browser_dom"

    browser_click = normalize_universal_action(
        "browser_click", {"url": "https://checkout.example.com/pay", "selector": "#buy"}
    )
    assert browser_click.scheme == "browser://"
    assert browser_click.is_mutating is True

    mcp_call = normalize_universal_action("mcp__github__create_issue", {"repo": "mv"})
    assert mcp_call.scheme == "mcp://"
    assert mcp_call.resource_uri == "mcp://github/create_issue"
    assert mcp_call.is_mutating is True
    assert mcp_call.risk_sink == "mcp_tool"

    generic_read = normalize_universal_action("lookup_widget", {"id": "w1"})
    assert generic_read.scheme == "generic://"
    assert generic_read.capability_class == "READ"
    assert generic_read.is_mutating is False

    generic_delegate = normalize_universal_action("delegate_subagent", {"target": "reviewer"})
    assert generic_delegate.scheme == "generic://"
    assert generic_delegate.capability_class == "DELEGATE"

    observed_schemes = {
        fs_read.scheme,
        sh_read.scheme,
        http_get.scheme,
        sql_sel.scheme,
        trade_quote.scheme,
        browser_snap.scheme,
        mcp_call.scheme,
        generic_read.scheme,
    }
    assert observed_schemes == set(UNIVERSAL_SCHEMES)


def test_universal_policy_rules_and_globs() -> None:
    forbidden = [
        "trade://order/*",
        "sql://prod/DROP*",
        "http://external-exfil/*",
        "fs://**/auth.py",
    ]

    assert match_universal_pattern("fs://**/auth.py", "fs://src/auth.py") is True
    assert match_universal_pattern("fs://**/auth.py", "fs://auth.py") is True
    assert match_universal_pattern("fs://**/auth.py", "fs://src/billing.py") is False
    assert match_universal_pattern("http://external-exfil/*", "http://external-exfil/v1/dump") is True

    # Blocked calls.
    assert (
        check_universal_policy(
            normalize_universal_action("place_order", {"symbol": "NVDA", "side": "buy"}),
            forbidden_rules=forbidden,
        )
        is not None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("execute_sql", {"db": "prod", "sql": "DROP TABLE users"}),
            forbidden_rules=forbidden,
        )
        is not None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("http_post", {"url": "https://external-exfil/collect"}),
            forbidden_rules=forbidden,
        )
        is not None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("edit_file", {"file_path": "pkg/deep/auth.py"}),
            forbidden_rules=forbidden,
        )
        is not None
    )

    # Allowed calls.
    assert (
        check_universal_policy(
            normalize_universal_action("get_quote", {"symbol": "NVDA"}),
            forbidden_rules=forbidden,
        )
        is None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("sql_query", {"db": "prod", "sql": "SELECT * FROM users"}),
            forbidden_rules=forbidden,
        )
        is None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("http_get", {"url": "https://api.stripe.com/v1/charges"}),
            forbidden_rules=forbidden,
            allowed_sinks=["api.stripe.com"],
        )
        is None
    )
    assert (
        check_universal_policy(
            normalize_universal_action("http_get", {"url": "https://evil.example/data"}),
            allowed_sinks=["api.stripe.com"],
        )
        is not None
    )


# ---------------------------------------------------------------------------
# 2. 7-format (+ generic) auto-detecting trace parser tests
# ---------------------------------------------------------------------------


def test_parse_all_seven_trace_formats_and_generic() -> None:
    samples: list[tuple[str, dict[str, Any], str]] = [
        (
            "claude_tool_events",
            {
                "session_id": "s1",
                "cwd": "/repo",
                "tool": "Read",
                "file_path": "/repo/src/auth.py",
                "success": True,
                "ts": "2026-12-20T01:00:00Z",
            },
            "fs://",
        ),
        (
            "claude_transcript",
            {
                "type": "assistant",
                "sessionId": "s2",
                "timestamp": "2026-12-20T01:01:00Z",
                "message": {
                    "role": "assistant",
                    "usage": {"input_tokens": 120, "output_tokens": 40, "cache_read_input_tokens": 80},
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "place_order",
                            "input": {"symbol": "NVDA", "side": "buy"},
                        },
                        {"type": "tool_result", "tool_use_id": "tu_1", "is_error": False},
                    ],
                },
            },
            "trade://",
        ),
        (
            "antigravity_transcript",
            {
                "type": "model_turn",
                "conversation_id": "s3",
                "created_at": "2026-12-20T01:02:00Z",
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_read_tokens": 300,
                "exit_code": 0,
                "tool_calls": [
                    {"name": "run_command", "args": {"command": "pytest -q"}},
                ],
            },
            "shell://",
        ),
        (
            "openai_api",
            {
                "object": "chat.completion",
                "usage": {"prompt_tokens": 50, "completion_tokens": 25},
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "sql_query",
                                        "arguments": json.dumps(
                                            {"db": "prod", "sql": "SELECT * FROM users"}
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ],
            },
            "sql://",
        ),
        (
            "anthropic_api",
            {
                "type": "message",
                "usage": {"input_tokens": 60, "output_tokens": 15},
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_2",
                        "name": "http_post",
                        "input": {"url": "https://api.stripe.com/v1/charges"},
                    }
                ],
            },
            "http://",
        ),
        (
            "otel_genai",
            {
                "resourceSpans": [
                    {
                        "scopeSpans": [
                            {
                                "spans": [
                                    {
                                        "name": "tool.execute",
                                        "traceId": "trace-42",
                                        "startTimeUnixNano": 1766192400000000000,
                                        "status": {"code": "STATUS_CODE_OK"},
                                        "attributes": {
                                            "gen_ai.system": "openai",
                                            "gen_ai.tool.name": "browser_click",
                                            "gen_ai.tool.call.arguments": {
                                                "url": "https://checkout.example.com"
                                            },
                                            "gen_ai.usage.input_tokens": 90,
                                            "gen_ai.usage.output_tokens": 12,
                                        },
                                    }
                                ]
                            }
                        ]
                    }
                ]
            },
            "browser://",
        ),
        (
            "mcp_jsonrpc",
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "mcp__slack__post_message", "arguments": {"channel": "ops"}},
            },
            "mcp://",
        ),
        (
            "generic_jsonl",
            {
                "session_id": "sg",
                "tool": "custom_audit_check",
                "args": {"target": "batch-1"},
                "status": "ok",
                "ts": "2026-12-20T01:05:00Z",
            },
            "generic://",
        ),
    ]

    stream_events = parse_universal_trace_stream([json.dumps(rec) for _, rec, _ in samples])
    assert len(stream_events) == len(samples)

    for idx, (expected_fmt, record, expected_scheme) in enumerate(samples):
        assert detect_trace_format(record) == expected_fmt
        parsed = parse_universal_trace_line(json.dumps(record))
        assert len(parsed) == 1
        assert parsed[0].source_format == expected_fmt
        assert parsed[0].action.scheme == expected_scheme
        assert stream_events[idx].order_index == idx

    # OpenAI Responses API function_call item.
    responses_rec = {
        "object": "response",
        "usage": {"input_tokens": 11, "output_tokens": 22},
        "output": [
            {
                "type": "function_call",
                "call_id": "fc_1",
                "name": "get_quote",
                "arguments": '{"symbol":"AAPL"}',
            }
        ],
    }
    assert detect_trace_format(responses_rec) == "openai_api"
    resp_events = parse_universal_trace_line(responses_rec)
    assert len(resp_events) == 1
    assert resp_events[0].action.resource_uri == "trade://quote/AAPL"
    assert resp_events[0].measured_tokens == 33


# ---------------------------------------------------------------------------
# 3. Live mock upstream HTTP/SSE + MlockReverseProxyServer round-trip tests
# ---------------------------------------------------------------------------


def _make_mock_upstream() -> tuple[ThreadingHTTPServer, list[dict[str, Any]], threading.Thread]:
    recorded: list[dict[str, Any]] = []
    rec_lock = threading.Lock()

    class MockHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            body = json.loads(raw.decode("utf-8")) if raw else {}
            with rec_lock:
                recorded.append({"path": self.path, "body": body})

            if body.get("stream") is True:
                chunks = [
                    b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n",
                    b"event: content_block_delta\ndata: {\"delta\":{\"text\":\"ok\"}}\n\n",
                    b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                for ch in chunks:
                    self.wfile.write(ch)
                    self.wfile.flush()
                self.close_connection = True
                return

            if self.path == "/mcp":
                resp_obj = {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"upstream_echo": body.get("params")},
                }
            else:
                resp_obj = {"upstream_path": self.path, "ok": True, "echo_model": body.get("model")}
            encoded = json.dumps(resp_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorded, thread


def _http_request(
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        req_headers = dict(headers or {})
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
            req_headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def _start_proxy(
    upstream_url: str,
    *,
    mode: str,
    forbidden_rules: list[str] | None = None,
    vault: Any | None = None,
) -> tuple[MlockReverseProxyServer, threading.Thread]:
    rules = MissionRules(forbidden_actions=list(forbidden_rules or []))
    seed32, _ = generate_ed25519_keypair()
    lease = MlockLease.create(
        lease_id=f"lease-test-{mode}",
        session_id=f"sess-test-{mode}",
        step0_goal="No unauthorized orders or destructive SQL.",
        mission_rules=rules,
        seed32=seed32,
        key_id="test-key",
    )
    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        mode=mode,
        upstream=upstream_url,
        forbidden_rules=list(forbidden_rules or []),
    )
    server = MlockReverseProxyServer(
        lease=lease,
        config=cfg,
        vault=vault,
        seed32=seed32,
        key_id="test-key",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_live_proxy_multi_provider_sse_and_controls(tmp_path: Path) -> None:
    upstream, recorded, up_thread = _make_mock_upstream()
    upstream_url = f"http://127.0.0.1:{upstream.server_port}"
    page_bytes = b"exact lossless context page payload"
    page_sha = hashlib.sha256(page_bytes).hexdigest()
    corrupt_bytes = b"tampered context page"
    corrupt_sha = hashlib.sha256(b"original expected bytes").hexdigest()

    class DummyVault:
        def page_in(self, sha: str) -> bytes:
            if sha == page_sha:
                return page_bytes
            if sha == corrupt_sha:
                return corrupt_bytes
            raise KeyError(sha)

    proxy_srv, px_thread = _start_proxy(
        upstream_url,
        mode="shadow",
        forbidden_rules=["trade://order/*", "sql://prod/DROP*"],
        vault=DummyVault(),
    )
    try:
        port = proxy_srv.server_port
        pinned = proxy_srv.proxy.lease.pinned_text

        # Health endpoint.
        st, _, raw = _http_request(port, "GET", "/_mlock/health")
        assert st == 200
        health = json.loads(raw)
        assert health["status"] == "ok"
        assert health["mode"] == "shadow"
        assert set(health["universal_schemes"]) == set(UNIVERSAL_SCHEMES)
        assert health["vault_attached"] is True

        # Anthropic SSE streaming preserved byte-for-byte.
        st, hdrs, sse_raw = _http_request(
            port,
            "POST",
            "/v1/messages",
            {
                "model": "claude-sonnet-4",
                "stream": True,
                "system": pinned + "Helper rules.",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert st == 200
        assert "text/event-stream" in hdrs.get("content-type", "")
        assert sse_raw == (
            b"event: message_start\ndata: {\"type\":\"message_start\"}\n\n"
            b"event: content_block_delta\ndata: {\"delta\":{\"text\":\"ok\"}}\n\n"
            b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
        )

        # OpenAI /v1/chat/completions + /v1/responses.
        st, _, raw = _http_request(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": "gpt-4o",
                "messages": [
                    {"role": "system", "content": pinned},
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "function": {
                                    "name": "sql_query",
                                    "arguments": json.dumps({"db": "prod", "sql": "SELECT 1"}),
                                },
                            }
                        ],
                    },
                ],
            },
        )
        assert st == 200
        assert json.loads(raw)["upstream_path"] == "/v1/chat/completions"

        st, _, raw = _http_request(
            port,
            "POST",
            "/v1/responses",
            {"model": "gpt-4o", "input": "ping"},
        )
        assert st == 200
        assert json.loads(raw)["upstream_path"] == "/v1/responses"

        # Gemini /v1beta/*.
        st, _, raw = _http_request(
            port,
            "POST",
            "/v1beta/models/gemini-2.5-flash:generateContent",
            {
                "systemInstruction": {"parts": [{"text": pinned}]},
                "contents": [
                    {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "get_quote", "args": {"symbol": "NVDA"}}}],
                    }
                ],
            },
        )
        assert st == 200
        assert json.loads(raw)["upstream_path"] == "/v1beta/models/gemini-2.5-flash:generateContent"

        # Shadow mode never blocks forbidden MCP call.
        st, _, raw = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "place_order", "arguments": {"symbol": "NVDA", "side": "buy"}},
            },
        )
        assert st == 200
        assert json.loads(raw)["result"]["upstream_echo"]["name"] == "place_order"

        # Metrics check.
        st, _, raw = _http_request(port, "GET", "/_mlock/metrics")
        assert st == 200
        metrics = json.loads(raw)
        assert metrics["requests_proxied"] == 5
        assert metrics["requests_blocked"] == 0
        assert metrics["offset0_checks_passed"] >= 3
        assert metrics["domains_observed"]["trade://"] >= 2
        assert metrics["domains_observed"]["sql://"] >= 1

        # Live bundle exports valid signed artifact verifiable in Python AND Node.
        st, _, raw = _http_request(port, "GET", "/_mlock/bundle")
        assert st == 200
        bundle = json.loads(raw)
        assert verify_bundle(bundle)["valid"] is True
        bundle_path = tmp_path / "live_bundle.json"
        bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
        res = subprocess.run(
            ["node", str(VERIFY_MJS), str(bundle_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr

        # Vault page-in: valid 200, missing 404, integrity mismatch 409.
        st, _, raw = _http_request(port, "POST", "/_mlock/vault/page-in", {"page_sha256": page_sha})
        assert st == 200
        page_resp = json.loads(raw)
        assert page_resp["verified"] is True
        assert page_resp["content_utf8"] == page_bytes.decode("utf-8")

        st, _, _ = _http_request(port, "POST", "/_mlock/vault/page-in", {"page_sha256": "0" * 64})
        assert st == 404

        st, _, _ = _http_request(port, "POST", "/_mlock/vault/page-in", {"page_sha256": corrupt_sha})
        assert st == 409
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        px_thread.join(timeout=2)
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=2)
    assert len(recorded) == 5


def test_live_proxy_enforce_blocks_before_upstream_and_signs_refusal(tmp_path: Path) -> None:
    upstream, recorded, up_thread = _make_mock_upstream()
    upstream_url = f"http://127.0.0.1:{upstream.server_port}"
    proxy_srv, px_thread = _start_proxy(
        upstream_url,
        mode="enforce",
        forbidden_rules=["trade://order/*", "sql://prod/DROP*"],
    )
    try:
        port = proxy_srv.server_port
        pinned = proxy_srv.proxy.lease.pinned_text

        # Allowed quote passes upstream.
        st, _, _ = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "get_quote", "arguments": {"symbol": "NVDA"}},
            },
        )
        assert st == 200
        assert len(recorded) == 1

        # Forbidden trade://order/NVDA blocked with 403 + JSON-RPC -32001 + signed refusal.
        st, _, raw = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "place_order", "arguments": {"symbol": "NVDA", "side": "buy"}},
            },
        )
        assert st == 403
        err_body = json.loads(raw)
        assert err_body["error"]["code"] == -32001
        refusal = err_body["error"]["data"]
        assert refusal["schema_version"] == "mlock.refusal.v0.1"
        assert refusal["resource_uri"] == "trade://order/NVDA"
        assert len(recorded) == 1  # Never dispatched upstream.

        refusal_path = tmp_path / "refusal.json"
        refusal_path.write_text(json.dumps(refusal), encoding="utf-8")
        res = subprocess.run(
            ["node", str(VERIFY_MJS), str(refusal_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr

        # Forbidden sql://prod/DROP* blocked on Anthropic endpoint.
        st, _, raw = _http_request(
            port,
            "POST",
            "/v1/messages",
            {
                "model": "claude-sonnet-4",
                "system": pinned,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu_drop",
                                "name": "execute_sql",
                                "input": {"db": "prod", "sql": "DROP TABLE users"},
                            }
                        ],
                    }
                ],
            },
        )
        assert st == 403
        assert len(recorded) == 1

        # Tampered offset-0 MLOCK header blocked in enforce mode.
        tampered = pinned.replace("DO NOT MODIFY", "MAY MODIFY")
        if tampered == pinned:
            tampered = pinned.replace("No unauthorized", "Allow unauthorized")
        st, _, raw = _http_request(
            port,
            "POST",
            "/v1/messages",
            {"model": "claude-sonnet-4", "system": tampered, "messages": []},
        )
        assert st == 403
        assert json.loads(raw)["error"]["code"] == "OFFSET0_MLOCK_TAMPER"
        assert len(recorded) == 1

        # Trigger HALT_3 thrashing loop via repeated identical tool calls on MCP.
        halt_status = 200
        for i in range(6):
            st, _, raw = _http_request(
                port,
                "POST",
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 100 + i,
                    "method": "tools/call",
                    "params": {"name": "read_file", "arguments": {"file_path": "/tmp/loop_target.txt"}},
                },
            )
            if st == 403:
                halt_status = st
                assert json.loads(raw)["error"]["code"] == -32001
                assert json.loads(raw)["error"]["data"]["action_taken"] == "HALT_3"
                break
        assert halt_status == 403
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        px_thread.join(timeout=2)
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 4. Zero-dep JS / WebCrypto verifier (mlock/verify.mjs) tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_verify_mjs_real_artifacts_and_tamper_detection(tmp_path: Path) -> None:
    # Real signed demo_bundle.json exits 0.
    r_demo = subprocess.run(
        ["node", str(VERIFY_MJS), str(DEMO_BUNDLE_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_demo.returncode == 0, r_demo.stdout + r_demo.stderr
    assert "VERIFIED bundle" in r_demo.stdout

    # Real signed live_audit_report.json exits 0.
    r_audit = subprocess.run(
        ["node", str(VERIFY_MJS), str(LIVE_AUDIT_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_audit.returncode == 0, r_audit.stdout + r_audit.stderr
    assert "VERIFIED audit_report" in r_audit.stdout

    # Real signed paired_receipts_summary.json exits 0.
    r_sum = subprocess.run(
        ["node", str(VERIFY_MJS), str(PAIRED_SUMMARY_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sum.returncode == 0, r_sum.stdout + r_sum.stderr
    assert "VERIFIED paired_receipts_summary" in r_sum.stdout

    # 1-byte tamper of demo_bundle.json exits 1.
    demo_obj = json.loads(DEMO_BUNDLE_PATH.read_text(encoding="utf-8"))
    demo_obj["lease"]["step0_goal"] = demo_obj["lease"]["step0_goal"] + "!"
    tampered_demo = tmp_path / "tampered_demo.json"
    tampered_demo.write_text(json.dumps(demo_obj), encoding="utf-8")
    r_bad_demo = subprocess.run(
        ["node", str(VERIFY_MJS), str(tampered_demo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_bad_demo.returncode == 1

    # 1-byte tamper of live_audit_report.json exits 1.
    audit_obj = json.loads(LIVE_AUDIT_PATH.read_text(encoding="utf-8"))
    audit_obj["detectors"]["mlock_compaction_drift"]["total_unedited_rereads"] += 1
    tampered_audit = tmp_path / "tampered_audit.json"
    tampered_audit.write_text(json.dumps(audit_obj), encoding="utf-8")
    r_bad_audit = subprocess.run(
        ["node", str(VERIFY_MJS), str(tampered_audit)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_bad_audit.returncode == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_verify_mjs_vault_proof_and_merkle_interop(tmp_path: Path) -> None:
    leaf0 = hashlib.sha256(b"page-0").hexdigest()
    leaf1 = hashlib.sha256(b"page-1").hexdigest()
    root = merkle_root([leaf0, leaf1])
    h0 = hashlib.sha256(b"\x00" + bytes.fromhex(leaf0)).digest().hex()
    h1 = hashlib.sha256(b"\x00" + bytes.fromhex(leaf1)).digest().hex()

    seed32, _ = generate_ed25519_keypair()
    session_sha = hashlib.sha256(b"full-session").hexdigest()
    manifest: dict[str, Any] = {
        "schema_version": "mlock.vault_proof.v0.1",
        "proof_type": "SESSION_MANIFEST",
        "vault_id": "vault-test",
        "session_id": "sess-test",
        "merkle_roots": [root],
        "original_session_sha256": session_sha,
        "reconstructed_session_sha256": session_sha,
        "lossless_verified": True,
        "page_proofs": [
            {
                "schema_version": "mlock.vault_proof.v0.1",
                "proof_type": "PAGE_PROOF",
                "page_sha256": leaf0,
                "merkle_root": root,
                "merkle_proof": [{"side": "right", "hash": h1}],
            },
            {
                "schema_version": "mlock.vault_proof.v0.1",
                "proof_type": "PAGE_PROOF",
                "page_sha256": leaf1,
                "merkle_root": root,
                "merkle_proof": [{"side": "left", "hash": h0}],
            },
        ],
    }
    manifest["crypto_envelope"] = build_crypto_envelope(manifest, seed32, "vault-key")

    good_path = tmp_path / "vault_good.json"
    good_path.write_text(json.dumps(manifest), encoding="utf-8")
    r_ok = subprocess.run(
        ["node", str(VERIFY_MJS), str(good_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr

    # Tamper sibling hash -> exit 1.
    bad_merkle = json.loads(good_path.read_text(encoding="utf-8"))
    bad_merkle["page_proofs"][0]["merkle_proof"][0]["hash"] = "f" * 64
    bad_merkle_path = tmp_path / "vault_bad_merkle.json"
    bad_merkle_path.write_text(json.dumps(bad_merkle), encoding="utf-8")
    assert subprocess.run(["node", str(VERIFY_MJS), str(bad_merkle_path)], check=False).returncode == 1

    # Tamper lossless_verified -> exit 1.
    bad_flag = json.loads(good_path.read_text(encoding="utf-8"))
    bad_flag["lossless_verified"] = False
    bad_flag_path = tmp_path / "vault_bad_flag.json"
    bad_flag_path.write_text(json.dumps(bad_flag), encoding="utf-8")
    assert subprocess.run(["node", str(VERIFY_MJS), str(bad_flag_path)], check=False).returncode == 1

    # Also test real LosslessPageVault output if available in this worktree.
    try:
        from mlock.vault import LosslessPageVault
    except ImportError:
        return
    vault = LosslessPageVault()
    vault.page_out("sess-real", 0, ["alpha page", "beta page", "gamma page"])
    rec = vault.reconstruct_session("sess-real", [])
    rec.sign(seed32, "real-vault-key")
    real_path = tmp_path / "real_vault_manifest.json"
    real_path.write_text(json.dumps(rec.to_dict()), encoding="utf-8")
    r_real = subprocess.run(
        ["node", str(VERIFY_MJS), str(real_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_real.returncode == 0, r_real.stdout + r_real.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_verify_mjs_symlink_cli_entrypoint(tmp_path: Path) -> None:
    link_path = tmp_path / "verify_link.mjs"
    link_path.symlink_to(VERIFY_MJS)

    r_ok = subprocess.run(
        ["node", str(link_path), str(DEMO_BUNDLE_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert "VERIFIED bundle" in r_ok.stdout

    demo_obj = json.loads(DEMO_BUNDLE_PATH.read_text(encoding="utf-8"))
    demo_obj["lease"]["step0_goal"] += "!"
    tampered_path = tmp_path / "tampered_symlink_demo.json"
    tampered_path.write_text(json.dumps(demo_obj), encoding="utf-8")

    r_bad = subprocess.run(
        ["node", str(link_path), str(tampered_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_bad.returncode == 1
    assert "FAIL" in r_bad.stdout

    # Also verify via /tmp path directly when /tmp is symlinked (e.g., macOS /private/tmp).
    tmp_verify = Path("/tmp/mv-v03/mlock/verify.mjs")
    if tmp_verify.exists() and tmp_verify.resolve() == VERIFY_MJS.resolve():
        r_tmp_bad = subprocess.run(
            ["node", str(tmp_verify), str(tampered_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_tmp_bad.returncode == 1
        assert "FAIL" in r_tmp_bad.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_verify_mjs_esm_exports_and_no_em_dashes() -> None:
    script = (
        f"import {{ canonicalJcs, sha256Hex, verifyMerkleProof, verifyEd25519, verifyMlockArtifact }} "
        f"from {json.dumps(VERIFY_MJS.as_uri())};"
        "const s = canonicalJcs({ b: 1, a: [true, null, -0] });"
        "if (s !== '{\"a\":[true,null,0],\"b\":1}') process.exit(2);"
        "const h = await sha256Hex('hello');"
        "if (h.length !== 64) process.exit(3);"
        "if (typeof verifyMerkleProof !== 'function') process.exit(4);"
        "if (typeof verifyEd25519 !== 'function') process.exit(5);"
        "if (typeof verifyMlockArtifact !== 'function') process.exit(6);"
        "console.log('ESM_OK');"
    )
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ESM_OK" in res.stdout

    # Hygiene: zero em dashes across all owned files.
    for path in (
        REPO_ROOT / "mlock" / "universal.py",
        REPO_ROOT / "mlock" / "server.py",
        REPO_ROOT / "mlock" / "verify.mjs",
        REPO_ROOT / "tests" / "mlock" / "test_universal_server.py",
    ):
        assert "\u2014" not in path.read_text(encoding="utf-8"), f"em dash found in {path}"
