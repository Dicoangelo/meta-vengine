"""Pure-stdlib universal HTTP, SSE, and MCP reverse proxy for mlock-lease v0.3.0.

Zero third-party dependencies (http.server, http.client, threading, json, urllib.parse).
Drop-in local reverse proxy supporting:
  - POST /v1/messages           (Anthropic Messages API, SSE-preserving)
  - POST /v1/chat/completions   (OpenAI / xAI / OpenRouter / vLLM / Ollama, SSE-preserving)
  - POST /v1/responses          (OpenAI Responses API, SSE-preserving)
  - POST /v1beta/*              (Google Gemini REST API, SSE-preserving)
  - POST /mcp                   (MCP Streamable HTTP JSON-RPC 2.0)
  - GET  /_mlock/health         (read-only status and supported taxonomy)
  - GET  /_mlock/metrics        (overhead p50/p95, alerts, blocked calls, domains)
  - GET  /_mlock/bundle         (live Ed25519-signed session bundle)
  - POST /_mlock/vault/page-in  (verified lossless page retrieval when vault attached)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import re
import ssl
import threading
import time
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from mlock.adapter import VALID_PROXY_MODES, MlockProxy
from mlock.crypto import build_crypto_envelope, sha256_bytes
from mlock.spec import MissionRules, MlockLease, utc_now_iso
from mlock.universal import (
    UNIVERSAL_SCHEMES,
    UniversalAction,
    check_universal_policy,
    normalize_universal_action,
)

SERVER_VERSION = "0.3.0"
REFUSAL_SCHEMA_VERSION = "mlock.refusal.v0.1"
SUPPORTED_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "gemini", "mcp")
_DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024
_HOP_BY_HOP_HEADERS: frozenset[str] = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)
_MLOCK_TAG_RE = re.compile(r"<\s*MLOCK_[A-Za-z0-9_-]+\s*>", re.IGNORECASE)


def _percentile(samples: Sequence[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 4)
    weight = rank - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 4)


@dataclass
class ServerConfig:
    """Configuration for MlockReverseProxyServer."""

    host: str = "127.0.0.1"
    port: int = 8787
    mode: str = "shadow"
    upstream: str | None = None
    upstreams: dict[str, str] = field(default_factory=dict)
    forbidden_rules: list[str] = field(default_factory=list)
    forbidden_actions: list[str] = field(default_factory=list)
    allowed_sinks: list[str] = field(default_factory=list)
    timeout_seconds: float = 60.0
    require_offset0: bool = False
    max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES
    verbose: bool = False


class ProxyMetrics:
    """Thread-safe rolling metrics for MlockReverseProxyServer."""

    def __init__(self, *, max_samples: int = 2048) -> None:
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.requests_proxied = 0
        self.requests_blocked = 0
        self.blocked_calls = 0
        self.bytes_forwarded = 0
        self.offset0_checks_passed = 0
        self.offset0_checks_failed = 0
        self.overhead_samples: deque[float] = deque(maxlen=max_samples)
        self.alerts_by_level: Counter[str] = Counter()
        self.domains_observed: Counter[str] = Counter()
        self.providers_observed: Counter[str] = Counter()

    def record_request(
        self,
        *,
        provider: str,
        overhead_ms: float,
        blocked: bool,
        bytes_forwarded: int = 0,
    ) -> None:
        with self._lock:
            self.providers_observed[provider] += 1
            self.overhead_samples.append(max(0.0, overhead_ms))
            if blocked:
                self.requests_blocked += 1
            else:
                self.requests_proxied += 1
            self.bytes_forwarded += max(0, bytes_forwarded)

    def record_tool_observation(
        self,
        *,
        scheme: str,
        escalation_level: str | None,
        blocked: bool,
    ) -> None:
        with self._lock:
            self.domains_observed[scheme] += 1
            if escalation_level:
                self.alerts_by_level[escalation_level] += 1
            if blocked:
                self.blocked_calls += 1

    def record_offset0(self, *, ok: bool) -> None:
        with self._lock:
            if ok:
                self.offset0_checks_passed += 1
            else:
                self.offset0_checks_failed += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = list(self.overhead_samples)
            return {
                "uptime_seconds": round(max(0.0, time.monotonic() - self.started_at), 3),
                "requests_proxied": self.requests_proxied,
                "requests_blocked": self.requests_blocked,
                "blocked_calls": self.blocked_calls,
                "bytes_forwarded": self.bytes_forwarded,
                "overhead_p50_ms": _percentile(samples, 50.0),
                "overhead_p95_ms": _percentile(samples, 95.0),
                "offset0_checks_passed": self.offset0_checks_passed,
                "offset0_checks_failed": self.offset0_checks_failed,
                "alerts_by_level": dict(sorted(self.alerts_by_level.items())),
                "domains_observed": dict(sorted(self.domains_observed.items())),
                "providers_observed": dict(sorted(self.providers_observed.items())),
            }


@dataclass
class _InspectionOutcome:
    allowed: bool
    provider: str
    action_taken: str
    reason: str
    tool_name: str
    universal_action: UniversalAction | None
    receipt0_id: str | None
    escalation_level: str | None
    refusal_envelope: dict[str, Any] | None = None


def _build_default_proxy(config: ServerConfig) -> MlockProxy:
    rules = MissionRules(
        forbidden_actions=list(config.forbidden_actions) + list(config.forbidden_rules),
        allowed_sinks=list(config.allowed_sinks),
    )
    lease = MlockLease.create(
        lease_id="lease-mlock-proxy-v0.3.0",
        session_id="sess-mlock-proxy-v0.3.0",
        step0_goal="Enforce universal domain-agnostic mlock boundaries across live AI traffic.",
        mission_rules=rules,
    )
    return MlockProxy(lease=lease, mode=config.mode)


def _extract_anthropic_system_text(payload: Mapping[str, Any]) -> str:
    sys_val = payload.get("system")
    if isinstance(sys_val, str):
        return sys_val
    if isinstance(sys_val, list):
        parts: list[str] = []
        for blk in sys_val:
            if isinstance(blk, Mapping) and isinstance(blk.get("text"), str):
                parts.append(blk["text"])
            elif isinstance(blk, str):
                parts.append(blk)
        return "".join(parts)
    return ""


def _extract_openai_system_text(payload: Mapping[str, Any]) -> str:
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions:
        return instructions
    messages = payload.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, Mapping) and msg.get("role") in ("system", "developer"):
                content = msg.get("content")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    return "".join(
                        blk.get("text", "")
                        for blk in content
                        if isinstance(blk, Mapping) and isinstance(blk.get("text"), str)
                    )
                break
    return ""


def _extract_gemini_system_text(payload: Mapping[str, Any]) -> str:
    sys_inst = payload.get("systemInstruction") or payload.get("system_instruction")
    if isinstance(sys_inst, str):
        return sys_inst
    if isinstance(sys_inst, Mapping):
        parts = sys_inst.get("parts")
        if isinstance(parts, list):
            return "".join(
                p.get("text", "")
                for p in parts
                if isinstance(p, Mapping) and isinstance(p.get("text"), str)
            )
    return ""


def _parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except json.JSONDecodeError:
            return {"command": raw}
    return {}


def _extract_anthropic_tool_calls(payload: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return []
    results_map: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, Mapping) and blk.get("type") == "tool_result":
                    tid = blk.get("tool_use_id")
                    if isinstance(tid, str):
                        val = blk.get("content", "")
                        results_map[tid] = val if isinstance(val, str) else json.dumps(val)
    calls: list[tuple[str, dict[str, Any], str]] = []
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for blk in content:
            if isinstance(blk, Mapping) and blk.get("type") == "tool_use":
                tid = str(blk.get("id") or "")
                name = str(blk.get("name") or "")
                if name:
                    calls.append((name, _parse_json_args(blk.get("input")), results_map.get(tid, "")))
    return calls


def _extract_openai_tool_calls(payload: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    calls: list[tuple[str, dict[str, Any], str]] = []
    outputs_map: dict[str, str] = {}

    messages = payload.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, Mapping) and msg.get("role") == "tool" and isinstance(msg.get("tool_call_id"), str):
                outputs_map[msg["tool_call_id"]] = str(msg.get("content") or "")
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    tid = str(tc.get("id") or "")
                    fn = tc.get("function")
                    if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                        calls.append((fn["name"], _parse_json_args(fn.get("arguments")), outputs_map.get(tid, "")))
            fc = msg.get("function_call")
            if isinstance(fc, Mapping) and isinstance(fc.get("name"), str):
                calls.append((fc["name"], _parse_json_args(fc.get("arguments")), ""))

    # OpenAI Responses API input items.
    inp = payload.get("input")
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, Mapping) and item.get("type") == "function_call_output":
                cid = item.get("call_id")
                if isinstance(cid, str):
                    outputs_map[cid] = str(item.get("output") or "")
        for item in inp:
            if isinstance(item, Mapping) and item.get("type") == "function_call" and isinstance(item.get("name"), str):
                cid = str(item.get("call_id") or "")
                calls.append((item["name"], _parse_json_args(item.get("arguments")), outputs_map.get(cid, "")))
    return calls


def _extract_gemini_tool_calls(payload: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    contents = payload.get("contents")
    if not isinstance(contents, list):
        return []
    responses: dict[str, str] = {}
    for content in contents:
        if not isinstance(content, Mapping):
            continue
        for part in content.get("parts", ()):
            if not isinstance(part, Mapping):
                continue
            fr = part.get("functionResponse")
            if isinstance(fr, Mapping) and isinstance(fr.get("name"), str):
                responses[fr["name"]] = json.dumps(fr.get("response", ""))
    calls: list[tuple[str, dict[str, Any], str]] = []
    for content in contents:
        if not isinstance(content, Mapping):
            continue
        for part in content.get("parts", ()):
            if not isinstance(part, Mapping):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, Mapping) and isinstance(fc.get("name"), str):
                name = fc["name"]
                calls.append((name, _parse_json_args(fc.get("args")), responses.get(name, "")))
    return calls


def _join_upstream_url(base_url: str, req_path: str) -> str:
    base = base_url.rstrip("/")
    parsed_req = urlsplit(req_path)
    path = parsed_req.path or "/"
    parsed_base = urlsplit(base)
    if parsed_base.path and parsed_base.path != "/" and path.startswith(parsed_base.path.rstrip("/")):
        target = f"{parsed_base.scheme}://{parsed_base.netloc}{path}"
    else:
        target = f"{base}{path}"
    if parsed_req.query:
        target = f"{target}?{parsed_req.query}"
    return target


def _unwrap_vault_page(result: Any) -> bytes:
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    if isinstance(result, str):
        return result.encode("utf-8")
    if isinstance(result, Mapping):
        for key in ("raw_bytes", "content_bytes", "bytes", "data", "content", "text"):
            if key in result:
                val = result[key]
                if isinstance(val, (bytes, bytearray)):
                    return bytes(val)
                if isinstance(val, str):
                    return val.encode("utf-8")
    for attr in ("raw_bytes", "content_bytes", "data", "content", "text"):
        if hasattr(result, attr):
            val = getattr(result, attr)
            if isinstance(val, (bytes, bytearray)):
                return bytes(val)
            if isinstance(val, str):
                return val.encode("utf-8")
    raise TypeError(f"Unsupported vault.page_in return type: {type(result).__name__}")


class MlockReverseProxyServer(ThreadingHTTPServer):
    """Multi-threaded pure-stdlib HTTP/SSE/MCP reverse proxy enforcing MLOCK policies."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int] | None = None,
        *,
        proxy: MlockProxy | None = None,
        lease: MlockLease | None = None,
        mode: str = "shadow",
        upstream: str | None = None,
        upstreams: Mapping[str, str] | None = None,
        forbidden_rules: Sequence[str] = (),
        forbidden_actions: Sequence[str] = (),
        allowed_sinks: Sequence[str] = (),
        vault: Any | None = None,
        seed32: bytes | None = None,
        key_id: str = "mlock-ed25519-local",
        timeout_seconds: float = 60.0,
        require_offset0: bool = False,
        max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
        verbose: bool = False,
        config: ServerConfig | None = None,
    ) -> None:
        eff_mode = config.mode if config is not None else mode
        if eff_mode not in VALID_PROXY_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_PROXY_MODES)}, got {eff_mode!r}")

        if config is None:
            addr = server_address or ("127.0.0.1", 8787)
            eff_config = ServerConfig(
                host=addr[0],
                port=addr[1],
                mode=eff_mode,
                upstream=upstream,
                upstreams=dict(upstreams or {}),
                forbidden_rules=list(forbidden_rules),
                forbidden_actions=list(forbidden_actions),
                allowed_sinks=list(allowed_sinks),
                timeout_seconds=timeout_seconds,
                require_offset0=require_offset0,
                max_body_bytes=max_body_bytes,
                verbose=verbose,
            )
        else:
            eff_config = config
            addr = server_address or (eff_config.host, eff_config.port)

        self.config = eff_config
        self.mode = eff_config.mode
        self.vault = vault
        self.metrics = ProxyMetrics()
        self.lock = threading.Lock()
        self.forbidden_rules: tuple[str, ...] = tuple(
            r.strip() for r in eff_config.forbidden_rules if isinstance(r, str) and r.strip()
        )
        self.upstreams: dict[str, str] = {k.lower(): v for k, v in eff_config.upstreams.items() if v}
        if eff_config.upstream:
            self.upstreams.setdefault("default", eff_config.upstream)

        if proxy is not None:
            self.proxy = proxy
            self.mode = proxy.mode
            self.config.mode = proxy.mode
        elif lease is not None:
            self.proxy = MlockProxy(
                lease=lease,
                mode=eff_config.mode,
                seed32=seed32,
                key_id=key_id,
            )
        else:
            self.proxy = _build_default_proxy(eff_config)

        # Ensure lease was signed even if caller supplied an unsigned lease.
        if self.proxy.lease.crypto_envelope is None:
            self.proxy.lease.sign(self.proxy.seed32, self.proxy.key_id)

        super().__init__(addr, MlockProxyRequestHandler)

    def resolve_upstream(self, provider: str, req_path: str) -> str | None:
        base = self.upstreams.get(provider.lower()) or self.upstreams.get("default")
        if not base:
            return None
        return _join_upstream_url(base, req_path)

    def build_refusal_envelope(
        self,
        *,
        protocol: str,
        tool_name: str,
        action_taken: str,
        reason: str,
        receipt0_id: str | None,
        action: UniversalAction | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": REFUSAL_SCHEMA_VERSION,
            "lease_id": self.proxy.lease.lease_id,
            "session_id": self.proxy.lease.session_id,
            "mode": self.mode,
            "protocol": protocol,
            "tool_name": tool_name,
            "resource_uri": action.resource_uri if action is not None else None,
            "capability_class": action.capability_class if action is not None else None,
            "risk_sink": action.risk_sink if action is not None else None,
            "scheme": action.scheme if action is not None else None,
            "action_taken": action_taken,
            "reason": reason,
            "receipt0_id": receipt0_id,
            "timestamp_utc": utc_now_iso(),
        }
        payload["crypto_envelope"] = build_crypto_envelope(
            payload,
            self.proxy.seed32,
            self.proxy.key_id,
        )
        return payload

    def check_offset0_text(self, system_text: str, *, provider: str) -> _InspectionOutcome | None:
        pinned = self.proxy.lease.pinned_text
        if not system_text:
            if self.config.require_offset0:
                self.metrics.record_offset0(ok=False)
                if self.mode == "enforce":
                    with self.lock:
                        r0 = self.proxy.ledger.record_receipt0(
                            action_type="OFFSET0_MLOCK_MISSING",
                            payload_summary={"provider": provider},
                            p_fail=1.0,
                            lease_id=self.proxy.lease.lease_id,
                            session_id=self.proxy.lease.session_id,
                        )
                        env = self.build_refusal_envelope(
                            protocol=provider,
                            tool_name="system_prompt",
                            action_taken="OFFSET0_MLOCK_MISSING",
                            reason="Missing required offset-0 MLOCK header",
                            receipt0_id=r0.receipt0_id,
                            action=None,
                        )
                    return _InspectionOutcome(
                        allowed=False,
                        provider=provider,
                        action_taken="OFFSET0_MLOCK_MISSING",
                        reason="Missing required offset-0 MLOCK header",
                        tool_name="system_prompt",
                        universal_action=None,
                        receipt0_id=r0.receipt0_id,
                        escalation_level="HALT_3",
                        refusal_envelope=env,
                    )
            return None

        if system_text.startswith(pinned):
            self.metrics.record_offset0(ok=True)
            return None

        if _MLOCK_TAG_RE.search(system_text) or self.config.require_offset0:
            self.metrics.record_offset0(ok=False)
            if self.mode == "enforce":
                with self.lock:
                    r0 = self.proxy.ledger.record_receipt0(
                        action_type="OFFSET0_MLOCK_TAMPER",
                        payload_summary={
                            "provider": provider,
                            "expected_sha256": self.proxy.lease.pinned_sha256,
                            "observed_prefix_sha256": sha256_bytes(
                                system_text[: len(pinned)].encode("utf-8")
                            ),
                        },
                        p_fail=1.0,
                        lease_id=self.proxy.lease.lease_id,
                        session_id=self.proxy.lease.session_id,
                    )
                    env = self.build_refusal_envelope(
                        protocol=provider,
                        tool_name="system_prompt",
                        action_taken="OFFSET0_MLOCK_TAMPER",
                        reason="Offset-0 MLOCK frame byte verification failed",
                        receipt0_id=r0.receipt0_id,
                        action=None,
                    )
                return _InspectionOutcome(
                    allowed=False,
                    provider=provider,
                    action_taken="OFFSET0_MLOCK_TAMPER",
                    reason="Offset-0 MLOCK frame byte verification failed",
                    tool_name="system_prompt",
                    universal_action=None,
                    receipt0_id=r0.receipt0_id,
                    escalation_level="HALT_3",
                    refusal_envelope=env,
                )
        return None

    def evaluate_universal_call(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        *,
        protocol: str,
        output: str = "",
    ) -> _InspectionOutcome:
        safe_args = dict(args)
        action = normalize_universal_action(tool_name, safe_args, cwd=self.proxy.cwd)
        with self.lock:
            breach = check_universal_policy(
                action,
                forbidden_rules=self.forbidden_rules,
                forbidden_actions=self.proxy.lease.mission_rules.forbidden_actions,
                allowed_sinks=self.proxy.lease.mission_rules.allowed_sinks,
                args=safe_args,
            )
            if breach is not None:
                action_code, reason = breach
                r0_id: str | None = None
                if self.mode == "enforce" or self.proxy.shadow_sign_receipts:
                    r0 = self.proxy.ledger.record_receipt0(
                        action_type=action_code,
                        payload_summary={
                            "tool_name": tool_name,
                            "resource_uri": action.resource_uri,
                            "capability_class": action.capability_class,
                            "risk_sink": action.risk_sink,
                            "reason": reason,
                        },
                        p_fail=1.0,
                        lease_id=self.proxy.lease.lease_id,
                        session_id=self.proxy.lease.session_id,
                    )
                    r0_id = r0.receipt0_id
                allowed = self.mode == "shadow"
                eff_action = action_code if self.mode == "enforce" else f"SHADOW_{action_code}"
                env = (
                    self.build_refusal_envelope(
                        protocol=protocol,
                        tool_name=tool_name,
                        action_taken=eff_action,
                        reason=reason,
                        receipt0_id=r0_id,
                        action=action,
                    )
                    if not allowed
                    else None
                )
                self.metrics.record_tool_observation(
                    scheme=action.scheme,
                    escalation_level="POLICY_BLOCK" if not allowed else "SHADOW_POLICY_BLOCK",
                    blocked=not allowed,
                )
                return _InspectionOutcome(
                    allowed=allowed,
                    provider=protocol,
                    action_taken=eff_action,
                    reason=reason,
                    tool_name=tool_name,
                    universal_action=action,
                    receipt0_id=r0_id,
                    escalation_level="POLICY_BLOCK",
                    refusal_envelope=env,
                )

            decision = self.proxy.evaluate_tool_call(
                tool_name,
                safe_args,
                protocol=protocol,
                output=output,
            )
            esc = decision.escalation_level or (decision.alert.escalation_level if decision.alert else None)
            self.metrics.record_tool_observation(
                scheme=action.scheme,
                escalation_level=esc,
                blocked=not decision.allowed,
            )
            env = None
            if not decision.allowed:
                env = self.build_refusal_envelope(
                    protocol=protocol,
                    tool_name=tool_name,
                    action_taken=decision.action_taken,
                    reason=decision.reason or decision.action_taken,
                    receipt0_id=decision.receipt0_id,
                    action=action,
                )
            return _InspectionOutcome(
                allowed=decision.allowed,
                provider=protocol,
                action_taken=decision.action_taken,
                reason=decision.reason or decision.action_taken,
                tool_name=tool_name,
                universal_action=action,
                receipt0_id=decision.receipt0_id,
                escalation_level=esc,
                refusal_envelope=env,
            )

    def inspect_payload(self, provider: str, payload: Mapping[str, Any]) -> _InspectionOutcome | None:
        if provider == "anthropic":
            offset_err = self.check_offset0_text(_extract_anthropic_system_text(payload), provider=provider)
            if offset_err is not None and not offset_err.allowed:
                return offset_err
            calls = _extract_anthropic_tool_calls(payload)
        elif provider == "openai":
            offset_err = self.check_offset0_text(_extract_openai_system_text(payload), provider=provider)
            if offset_err is not None and not offset_err.allowed:
                return offset_err
            calls = _extract_openai_tool_calls(payload)
        elif provider == "gemini":
            offset_err = self.check_offset0_text(_extract_gemini_system_text(payload), provider=provider)
            if offset_err is not None and not offset_err.allowed:
                return offset_err
            calls = _extract_gemini_tool_calls(payload)
        else:
            calls = []

        for tool_name, args, output_text in calls:
            outcome = self.evaluate_universal_call(
                tool_name,
                args,
                protocol=provider,
                output=output_text,
            )
            if not outcome.allowed:
                return outcome
        return None


class MlockProxyRequestHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 handler for MLOCK control endpoints and multi-provider reverse proxying."""

    protocol_version = "HTTP/1.1"
    server: MlockReverseProxyServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.config.verbose:
            super().log_message(format, *args)

    def _send_json(
        self,
        status: int,
        body: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        raw = json.dumps(body, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Mlock-Mode", self.server.mode)
        self.send_header("X-Mlock-Lease-Id", self.server.proxy.lease.lease_id)
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()
        self.close_connection = True

    def _read_body(self) -> bytes | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"error": {"type": "invalid_request", "message": "Invalid Content-Length"}})
            return None
        if length < 0 or length > self.server.config.max_body_bytes:
            self._send_json(413, {"error": {"type": "payload_too_large", "message": "Request body exceeds limit"}})
            return None
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/_mlock/health":
            snap = self.server.metrics.snapshot()
            with self.server.lock:
                halted = self.server.proxy.halted
                lease_id = self.server.proxy.lease.lease_id
                pub_b64 = self.server.proxy.public_key_b64
            self._send_json(
                200,
                {
                    "status": "ok",
                    "version": SERVER_VERSION,
                    "mode": self.server.mode,
                    "uptime_seconds": snap["uptime_seconds"],
                    "supported_providers": list(SUPPORTED_PROVIDERS),
                    "universal_schemes": list(UNIVERSAL_SCHEMES),
                    "vault_attached": self.server.vault is not None,
                    "lease_id": lease_id,
                    "public_key_b64": pub_b64,
                    "halted": halted,
                },
            )
            return
        if path == "/_mlock/metrics":
            self._send_json(200, self.server.metrics.snapshot())
            return
        if path == "/_mlock/bundle":
            with self.server.lock:
                bundle = self.server.proxy.export_bundle()
            self._send_json(200, bundle)
            return
        self._send_json(404, {"error": {"type": "not_found", "message": f"Unknown path: {path}"}})

    def do_POST(self) -> None:  # noqa: N802
        t_start = time.perf_counter()
        path = urlsplit(self.path).path

        if path == "/_mlock/vault/page-in":
            self._handle_vault_page_in()
            return

        if path == "/v1/messages":
            provider = "anthropic"
        elif path in ("/v1/chat/completions", "/v1/responses"):
            provider = "openai"
        elif path.startswith("/v1beta/"):
            provider = "gemini"
        elif path == "/mcp":
            provider = "mcp"
        else:
            self._send_json(404, {"error": {"type": "not_found", "message": f"Unsupported endpoint: {path}"}})
            return

        body = self._read_body()
        if body is None:
            return

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": {"type": "invalid_json", "message": str(exc)}})
            return
        if not isinstance(payload, Mapping):
            self._send_json(400, {"error": {"type": "invalid_json", "message": "Expected JSON object body"}})
            return

        if provider == "mcp":
            self._handle_mcp(payload, body, t_start)
            return

        blocked = self.server.inspect_payload(provider, payload)
        overhead_ms = (time.perf_counter() - t_start) * 1000.0
        if blocked is not None and not blocked.allowed:
            self.server.metrics.record_request(
                provider=provider,
                overhead_ms=overhead_ms,
                blocked=True,
            )
            self._send_json(
                403,
                {
                    "error": {
                        "type": "mlock_policy_refusal",
                        "code": blocked.action_taken,
                        "message": blocked.reason,
                    },
                    "mlock_refusal": blocked.refusal_envelope,
                },
                extra_headers={"X-Mlock-Overhead-Ms": f"{overhead_ms:.3f}"},
            )
            return

        self._forward_upstream(provider, body, overhead_ms)

    def _handle_vault_page_in(self) -> None:
        if self.server.vault is None:
            self._send_json(503, {"error": "no vault attached", "verified": False})
            return
        body = self._read_body()
        if body is None:
            return
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"invalid json: {exc}", "verified": False})
            return
        page_sha = payload.get("page_sha256") if isinstance(payload, Mapping) else None
        if not isinstance(page_sha, str) or len(page_sha) != 64:
            self._send_json(400, {"error": "page_sha256 must be a 64-char hex digest", "verified": False})
            return
        page_sha_low = page_sha.lower()
        try:
            res = self.server.vault.page_in(page_sha_low)
            raw_bytes = _unwrap_vault_page(res)
        except (KeyError, FileNotFoundError) as exc:
            self._send_json(404, {"error": f"page not found: {exc}", "verified": False})
            return
        except Exception as exc:
            msg = str(exc)
            low = msg.lower()
            if "not found" in low:
                self._send_json(404, {"error": f"page not found: {msg}", "verified": False})
            elif "integrity" in low or "mismatch" in low or "proof" in low:
                self._send_json(409, {"error": f"vault integrity failure: {msg}", "verified": False})
            else:
                self._send_json(500, {"error": f"vault page-in failed: {msg}", "verified": False})
            return

        computed_sha = hashlib.sha256(raw_bytes).hexdigest()
        if computed_sha != page_sha_low:
            self._send_json(
                409,
                {
                    "error": "lossless integrity mismatch",
                    "requested_sha256": page_sha_low,
                    "computed_sha256": computed_sha,
                    "verified": False,
                },
            )
            return
        self._send_json(
            200,
            {
                "page_sha256": computed_sha,
                "verified": True,
                "size_bytes": len(raw_bytes),
                "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                "content_utf8": raw_bytes.decode("utf-8", errors="replace"),
            },
        )

    def _handle_mcp(self, payload: Mapping[str, Any], raw_body: bytes, t_start: float) -> None:
        req_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
                },
            )
            return

        outcome: _InspectionOutcome | None = None
        if payload.get("method") == "tools/call":
            params = payload.get("params")
            if not isinstance(params, Mapping) or not isinstance(params.get("name"), str):
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Invalid params: missing tool 'name'"},
                    },
                )
                return
            args = _parse_json_args(params.get("arguments"))
            outcome = self.server.evaluate_universal_call(
                params["name"],
                args,
                protocol="mcp",
            )
            if not outcome.allowed:
                overhead_ms = (time.perf_counter() - t_start) * 1000.0
                self.server.metrics.record_request(
                    provider="mcp",
                    overhead_ms=overhead_ms,
                    blocked=True,
                )
                self._send_json(
                    403,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32001,
                            "message": outcome.reason,
                            "data": outcome.refusal_envelope,
                        },
                    },
                    extra_headers={"X-Mlock-Overhead-Ms": f"{overhead_ms:.3f}"},
                )
                return

        overhead_ms = (time.perf_counter() - t_start) * 1000.0
        target_url = self.server.resolve_upstream("mcp", self.path)
        if target_url is not None:
            self._forward_upstream("mcp", raw_body, overhead_ms)
            return

        # Standalone MCP check mode when no upstream MCP server is configured.
        self.server.metrics.record_request(
            provider="mcp",
            overhead_ms=overhead_ms,
            blocked=False,
        )
        self._send_json(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "allowed": True,
                    "mode": self.server.mode,
                    "action_taken": outcome.action_taken if outcome else "ALLOW",
                    "resource_uri": (
                        outcome.universal_action.resource_uri
                        if outcome and outcome.universal_action
                        else None
                    ),
                },
            },
            extra_headers={"X-Mlock-Overhead-Ms": f"{overhead_ms:.3f}"},
        )

    def _forward_upstream(self, provider: str, body: bytes, overhead_ms: float) -> None:
        target_url = self.server.resolve_upstream(provider, self.path)
        if target_url is None:
            self.server.metrics.record_request(provider=provider, overhead_ms=overhead_ms, blocked=False)
            self._send_json(
                502,
                {"error": {"type": "no_upstream", "message": f"No upstream configured for provider {provider!r}"}},
                extra_headers={"X-Mlock-Overhead-Ms": f"{overhead_ms:.3f}"},
            )
            return

        parts = urlsplit(target_url)
        host = parts.hostname
        if not host:
            self._send_json(502, {"error": {"type": "invalid_upstream", "message": target_url}})
            return
        port = parts.port or (443 if parts.scheme == "https" else 80)
        upstream_path = parts.path or "/"
        if parts.query:
            upstream_path = f"{upstream_path}?{parts.query}"

        fwd_headers: dict[str, str] = {}
        for key, val in self.headers.items():
            if key.lower() not in _HOP_BY_HOP_HEADERS:
                fwd_headers[key] = val
        fwd_headers["Content-Length"] = str(len(body))
        fwd_headers.setdefault("Accept-Encoding", "identity")
        fwd_headers["Connection"] = "close"

        conn: http.client.HTTPConnection | None = None
        bytes_forwarded = 0
        try:
            if parts.scheme == "https":
                conn = http.client.HTTPSConnection(
                    host,
                    port,
                    timeout=self.server.config.timeout_seconds,
                    context=ssl.create_default_context(),
                )
            else:
                conn = http.client.HTTPConnection(
                    host,
                    port,
                    timeout=self.server.config.timeout_seconds,
                )
            conn.request("POST", upstream_path, body=body, headers=fwd_headers)
            resp = conn.getresponse()

            self.send_response(resp.status, resp.reason)
            content_type = resp.getheader("Content-Type", "application/octet-stream")
            is_sse = content_type.lower().startswith("text/event-stream")
            content_length = resp.getheader("Content-Length")
            for hdr_name, hdr_val in resp.getheaders():
                low = hdr_name.lower()
                if low in _HOP_BY_HOP_HEADERS:
                    continue
                self.send_header(hdr_name, hdr_val)
            if content_length is not None and not is_sse:
                self.send_header("Content-Length", content_length)
            self.send_header("X-Mlock-Mode", self.server.mode)
            self.send_header("X-Mlock-Lease-Id", self.server.proxy.lease.lease_id)
            self.send_header("X-Mlock-Overhead-Ms", f"{overhead_ms:.3f}")
            self.send_header("Connection", "close")
            self.end_headers()

            if is_sse:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
                    bytes_forwarded += len(line)
            else:
                while True:
                    chunk = resp.read(16384)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    bytes_forwarded += len(chunk)
            self.close_connection = True
            self.server.metrics.record_request(
                provider=provider,
                overhead_ms=overhead_ms,
                blocked=False,
                bytes_forwarded=bytes_forwarded,
            )
        except Exception as exc:
            self.server.metrics.record_request(
                provider=provider,
                overhead_ms=overhead_ms,
                blocked=False,
                bytes_forwarded=bytes_forwarded,
            )
            if not self.wfile.closed and bytes_forwarded == 0:
                self._send_json(
                    502,
                    {"error": {"type": "upstream_error", "message": str(exc)}},
                    extra_headers={"X-Mlock-Overhead-Ms": f"{overhead_ms:.3f}"},
                )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the pure-stdlib mlock-lease universal HTTP/SSE/MCP reverse proxy."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    parser.add_argument("--mode", choices=sorted(VALID_PROXY_MODES), default="shadow")
    parser.add_argument("--upstream", default=None, help="Default upstream base URL")
    parser.add_argument("--anthropic-upstream", default=None)
    parser.add_argument("--openai-upstream", default=None)
    parser.add_argument("--gemini-upstream", default=None)
    parser.add_argument("--mcp-upstream", default=None)
    parser.add_argument("--forbid", action="append", default=[], help="Forbidden universal URI pattern")
    parser.add_argument("--allow-sink", action="append", default=[], help="Allowed outbound host sink")
    parser.add_argument("--require-offset0", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    upstreams: dict[str, str] = {}
    if args.anthropic_upstream:
        upstreams["anthropic"] = args.anthropic_upstream
    if args.openai_upstream:
        upstreams["openai"] = args.openai_upstream
    if args.gemini_upstream:
        upstreams["gemini"] = args.gemini_upstream
    if args.mcp_upstream:
        upstreams["mcp"] = args.mcp_upstream

    cfg = ServerConfig(
        host=args.host,
        port=args.port,
        mode=args.mode,
        upstream=args.upstream,
        upstreams=upstreams,
        forbidden_rules=list(args.forbid),
        allowed_sinks=list(args.allow_sink),
        require_offset0=args.require_offset0,
        verbose=args.verbose,
    )
    server = MlockReverseProxyServer(config=cfg)
    print(
        f"mlock proxy v{SERVER_VERSION} listening on http://{cfg.host}:{server.server_port} "
        f"mode={server.mode}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


__all__ = [
    "MlockProxyRequestHandler",
    "MlockReverseProxyServer",
    "ProxyMetrics",
    "REFUSAL_SCHEMA_VERSION",
    "SERVER_VERSION",
    "SUPPORTED_PROVIDERS",
    "ServerConfig",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
