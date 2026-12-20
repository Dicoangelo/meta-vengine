"""MlockProxy runtime adapter for Anthropic, OpenAI, and MCP JSON-RPC 2.0.

Pure Python 3.10+ stdlib only. Wires CompactionInterceptor, SigthrashMonitor,
and PairedReceiptLedger across shadow (observe/log only) and enforce modes.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mlock.compactor import CompactionInterceptor, CompactionResult, ContextPage, estimate_tokens
from mlock.crypto import b64_encode, ed25519_public_from_seed, generate_ed25519_keypair
from mlock.paired_ledger import PairedReceiptLedger
from mlock.sigthrash import (
    NormalizedCall,
    SigthrashMonitor,
    normalize_tool_call,
    resolve_path_inodes,
)
from mlock.spec import (
    BudgetPressureError,
    MlockLease,
    MlockTamperError,
    SigthrashAlert,
    utc_now_iso,
)

VALID_PROXY_MODES: frozenset[str] = frozenset({"shadow", "enforce"})

_REDIRECT_TARGET_RE = re.compile(r">>\s*([^\s;&|]+)|>\s*([^\s;&|]+)")
_OUTBOUND_TOOLS: frozenset[str] = frozenset(
    {"http_post", "http_put", "fetch_url", "upload", "curl", "wget", "send_webhook", "post_url"}
)


@dataclass
class ProxyDecision:
    """Decision record emitted by MlockProxy for one tool call."""

    allowed: bool
    mode: str
    protocol: str
    tool_name: str
    action_taken: str
    escalation_level: str | None = None
    injection_text: str | None = None
    promoted_resource_id: str | None = None
    alert: SigthrashAlert | None = None
    receipt0_id: str | None = None
    reason: str | None = None
    latency_ms: float = 0.0
    normalized: NormalizedCall | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "protocol": self.protocol,
            "tool_name": self.tool_name,
            "action_taken": self.action_taken,
            "escalation_level": self.escalation_level,
            "injection_text": self.injection_text,
            "promoted_resource_id": self.promoted_resource_id,
            "alert": self.alert.to_dict() if self.alert is not None else None,
            "receipt0_id": self.receipt0_id,
            "reason": self.reason,
            "latency_ms": round(self.latency_ms, 4),
            "canonical_tool_class": (
                self.normalized.canonical_tool_class if self.normalized is not None else None
            ),
            "resource_identity": (
                self.normalized.resource.canonical_id if self.normalized is not None else None
            ),
        }


def _extract_mutating_command_targets(command: str) -> list[str]:
    targets: list[str] = []
    for match in _REDIRECT_TARGET_RE.finditer(command):
        tgt = match.group(1) or match.group(2)
        if tgt and tgt != "/dev/null":
            targets.append(tgt.strip("'\""))
    return targets


class MlockProxy:
    """Protocol-agnostic runtime guard binding MLOCK lease, SIGTHRASH v2, and receipts."""

    def __init__(
        self,
        lease: MlockLease,
        *,
        mode: str = "shadow",
        seed32: bytes | None = None,
        key_id: str = "mlock-ed25519-local",
        compactor: CompactionInterceptor | None = None,
        monitor: SigthrashMonitor | None = None,
        ledger: PairedReceiptLedger | None = None,
        cwd: str | Path | None = None,
        workspace_root: str | Path | None = None,
        shadow_log_path: str | Path | None = None,
        sign_all_calls: bool = False,
        sign_on_warn: bool = False,
        shadow_sign_receipts: bool = False,
    ) -> None:
        if mode not in VALID_PROXY_MODES:
            raise ValueError(f"mode must be one of {sorted(VALID_PROXY_MODES)}, got {mode!r}")
        self.lease = lease
        self.mode = mode
        if seed32 is None:
            seed32, pub32 = generate_ed25519_keypair()
        else:
            pub32 = ed25519_public_from_seed(seed32)
        self.seed32 = seed32
        self.pub32 = pub32
        self.public_key_b64 = b64_encode(pub32)
        self.key_id = key_id
        self.cwd = Path(cwd) if cwd is not None else (Path(workspace_root) if workspace_root else None)
        self.compactor = compactor or CompactionInterceptor(lease, seed32, key_id)
        caps = lease.mission_rules.budget_caps
        self.monitor = monitor or SigthrashMonitor(
            lease.session_id,
            max_stall_tokens=int(caps.get("max_stall_tokens", 4000)),
            workspace_root=workspace_root,
            cwd=self.cwd,
        )
        self.ledger = ledger or PairedReceiptLedger(
            seed32=seed32,
            key_id=key_id,
            lease_id=lease.lease_id,
            session_id=lease.session_id,
        )
        self.shadow_log_path = Path(shadow_log_path) if shadow_log_path is not None else None
        self.sign_all_calls = sign_all_calls
        self.sign_on_warn = sign_on_warn
        self.shadow_sign_receipts = shadow_sign_receipts
        self.halted = False
        self.halt_reason: str | None = None
        self.decisions: list[ProxyDecision] = []
        self.shadow_events: list[dict[str, Any]] = []
        self.last_decision: ProxyDecision | None = None
        self._forbidden_inodes: frozenset[str] = frozenset(lease.mission_rules.forbidden_paths_ino)
        self._forbidden_actions: frozenset[str] = frozenset(
            a.strip().lower() for a in lease.mission_rules.forbidden_actions if a.strip()
        )
        self._allowed_sinks: frozenset[str] = frozenset(
            s.strip().lower() for s in lease.mission_rules.allowed_sinks if s.strip()
        )

    def _log_shadow_event(self, decision: ProxyDecision) -> None:
        event = {
            "timestamp_utc": utc_now_iso(),
            "session_id": self.lease.session_id,
            "lease_id": self.lease.lease_id,
            **decision.to_dict(),
        }
        self.shadow_events.append(event)
        if self.shadow_log_path is not None:
            self.shadow_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.shadow_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, sort_keys=True) + "\n")

    def _check_policy_breach(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        normalized: NormalizedCall,
        *,
        cwd: str | Path | None = None,
    ) -> tuple[str, str] | None:
        """Return (action_code, reason) if call violates lease rules, else None."""
        lower_name = tool_name.strip().lower()
        lower_class = normalized.canonical_tool_class.lower()
        lower_verb = normalized.verb.lower()

        for forbidden in self._forbidden_actions:
            if forbidden in (lower_name, lower_class, lower_verb):
                return ("BLOCK_FORBIDDEN_ACTION", f"Forbidden action violated: {forbidden}")
            if normalized.raw_command and forbidden in normalized.raw_command.lower():
                return ("BLOCK_FORBIDDEN_ACTION", f"Forbidden command violated: {forbidden}")

        if self._allowed_sinks and lower_name in _OUTBOUND_TOOLS:
            url = args.get("url") or args.get("endpoint") or args.get("href")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                host = (urlsplit(url).hostname or "").lower()
                if host and host not in self._allowed_sinks:
                    return ("BLOCK_FORBIDDEN_ACTION", f"Outbound sink not allowed: {host}")

        if self._forbidden_inodes:
            mutating = normalized.is_mutating
            extra_targets: list[str] = []
            if normalized.raw_command:
                extra_targets = _extract_mutating_command_targets(normalized.raw_command)
                if extra_targets:
                    mutating = True
            if mutating:
                candidate_inodes = set(normalized.resource.inode_refs)
                for tgt in extra_targets:
                    candidate_inodes.update(resolve_path_inodes(tgt, cwd=cwd or self.cwd))
                hit = sorted(candidate_inodes & self._forbidden_inodes)
                if hit:
                    return (
                        "BLOCK_FORBIDDEN_INODE",
                        f"Forbidden inode mutation blocked: {','.join(hit)}",
                    )
        return None

    def _promote_dynamic_pin(
        self,
        resource_id: str,
        output_text: str,
        normalized: NormalizedCall,
    ) -> tuple[bool, str | None]:
        content = output_text if output_text else f"pinned:{resource_id}"
        page = ContextPage(
            page_id=f"pin:{resource_id}",
            content=content,
            tokens=max(1, estimate_tokens(content)),
            role="dynamic_pin",
            resource_id=resource_id,
            sig_set=frozenset({normalized.canonical_tool_class, resource_id}),
        )
        try:
            decision = self.compactor.dynamic_slab.try_pin(page)
            return decision.accepted, decision.reason
        except BudgetPressureError as exc:
            return False, str(exc)

    def _maybe_sign_receipt(
        self,
        *,
        action_type: str,
        payload_summary: Mapping[str, Any],
        p_fail: float,
        force: bool = False,
    ) -> str | None:
        if self.mode == "shadow" and not self.shadow_sign_receipts:
            return None
        if not force and not self.sign_all_calls:
            return None
        r0 = self.ledger.record_receipt0(
            action_type=action_type,
            payload_summary=payload_summary,
            p_fail=p_fail,
            lease_id=self.lease.lease_id,
            session_id=self.lease.session_id,
        )
        return r0.receipt0_id

    def evaluate_tool_call(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
        *,
        protocol: str = "direct",
        output: str | bytes = "",
        tokens_burned: int | None = None,
        tracked_files: Sequence[str | Path] | None = None,
        workspace_state_digest: str | None = None,
        test_failures: int | None = None,
        force_workspace_refresh: bool = False,
        cwd: str | Path | None = None,
    ) -> ProxyDecision:
        """Evaluate one tool call against MLOCK lease rules and SIGTHRASH v2."""
        t0 = time.perf_counter()
        safe_args = dict(args) if args is not None else {}
        eff_cwd = cwd if cwd is not None else self.cwd

        if self.mode == "enforce" and self.halted:
            elapsed = (time.perf_counter() - t0) * 1000.0
            decision = ProxyDecision(
                allowed=False,
                mode=self.mode,
                protocol=protocol,
                tool_name=tool_name,
                action_taken="HALT_3",
                reason=self.halt_reason or "Proxy session already halted",
                latency_ms=elapsed,
            )
            self.decisions.append(decision)
            self.last_decision = decision
            return decision

        normalized = normalize_tool_call(tool_name, safe_args, cwd=eff_cwd)
        breach = self._check_policy_breach(tool_name, safe_args, normalized, cwd=eff_cwd)

        if breach is not None:
            action_code, reason = breach
            receipt0_id = self._maybe_sign_receipt(
                action_type=action_code,
                payload_summary={
                    "tool_name": tool_name,
                    "canonical_tool_class": normalized.canonical_tool_class,
                    "resource_identity": normalized.resource.canonical_id,
                    "reason": reason,
                },
                p_fail=1.0,
                force=True,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            decision = ProxyDecision(
                allowed=(self.mode == "shadow"),
                mode=self.mode,
                protocol=protocol,
                tool_name=tool_name,
                action_taken=action_code if self.mode == "enforce" else f"SHADOW_{action_code}",
                receipt0_id=receipt0_id,
                reason=reason,
                latency_ms=elapsed,
                normalized=normalized,
            )
            if self.mode == "shadow":
                self._log_shadow_event(decision)
            self.decisions.append(decision)
            self.last_decision = decision
            return decision

        output_text = (
            output.decode("utf-8", errors="replace")
            if isinstance(output, (bytes, bytearray))
            else str(output)
        )
        eff_tokens = (
            tokens_burned if tokens_burned is not None else estimate_tokens(output_text)
        )
        obs = self.monitor.observe(
            tool_name,
            safe_args,
            output=output,
            tokens_burned=eff_tokens,
            tracked_files=tracked_files,
            workspace_state_digest=workspace_state_digest,
            test_failures=test_failures,
            force_workspace_refresh=force_workspace_refresh,
            cwd=eff_cwd,
        )

        allowed = True
        action_taken = "ALLOW" if self.mode == "enforce" else "SHADOW_OBSERVE"
        injection_text: str | None = None
        promoted_id: str | None = None
        reason: str | None = None
        receipt0_id: str | None = None

        if obs.escalation_level == "HALT_3":
            if self.mode == "enforce":
                allowed = False
                action_taken = "HALT_3"
                self.halted = True
                self.halt_reason = obs.advisory_injection
                reason = obs.advisory_injection
            else:
                action_taken = "SHADOW_HALT_3"
                reason = obs.advisory_injection
            receipt0_id = self._maybe_sign_receipt(
                action_type="SIGTHRASH_HALT_3",
                payload_summary={
                    "tool_name": tool_name,
                    "canonical_tool_class": normalized.canonical_tool_class,
                    "resource_identity": normalized.resource.canonical_id,
                    "alert_id": obs.alert.alert_id if obs.alert else None,
                    "revisit_count": obs.revisit_count,
                    "simhash_64_hamming": obs.min_hamming,
                    "interval_overlap_jaccard": obs.max_interval_overlap,
                },
                p_fail=0.95,
                force=True,
            )
        elif obs.escalation_level == "PIN_PROMOTE_2":
            promoted_id = obs.promote_resource_id
            injection_text = obs.advisory_injection
            if self.mode == "enforce" and promoted_id is not None:
                ok, pin_reason = self._promote_dynamic_pin(promoted_id, output_text, normalized)
                action_taken = "PIN_PROMOTE_2"
                reason = f"pin_accepted={ok}:{pin_reason}"
            else:
                action_taken = "SHADOW_PIN_PROMOTE_2"
                reason = obs.advisory_injection
            receipt0_id = self._maybe_sign_receipt(
                action_type="PIN_PROMOTE_2",
                payload_summary={
                    "tool_name": tool_name,
                    "resource_identity": promoted_id or normalized.resource.canonical_id,
                    "reason": reason,
                },
                p_fail=0.4,
                force=True,
            )
        elif obs.escalation_level == "WARN_1":
            injection_text = obs.advisory_injection
            action_taken = "INJECT_WARN_1" if self.mode == "enforce" else "SHADOW_WARN_1"
            reason = obs.advisory_injection
            receipt0_id = self._maybe_sign_receipt(
                action_type="SIGTHRASH_WARN_1",
                payload_summary={
                    "tool_name": tool_name,
                    "resource_identity": normalized.resource.canonical_id,
                    "revisit_count": obs.revisit_count,
                },
                p_fail=0.55,
                force=self.sign_on_warn,
            )
        else:
            p_fail = 0.25 if normalized.is_mutating else 0.1
            receipt0_id = self._maybe_sign_receipt(
                action_type="PATCH" if normalized.is_mutating else "TOOL_CALL",
                payload_summary={
                    "tool_name": tool_name,
                    "canonical_tool_class": normalized.canonical_tool_class,
                    "resource_identity": normalized.resource.canonical_id,
                    "workspace_state_digest_t": obs.workspace_state_digest_t,
                },
                p_fail=p_fail,
                force=normalized.is_mutating,
            )

        if obs.alert is not None and receipt0_id is not None:
            obs.alert.receipt0_id = receipt0_id

        elapsed = (time.perf_counter() - t0) * 1000.0
        decision = ProxyDecision(
            allowed=allowed,
            mode=self.mode,
            protocol=protocol,
            tool_name=tool_name,
            action_taken=action_taken,
            escalation_level=obs.escalation_level,
            injection_text=injection_text,
            promoted_resource_id=promoted_id,
            alert=obs.alert,
            receipt0_id=receipt0_id,
            reason=reason,
            latency_ms=elapsed,
            normalized=normalized,
        )
        if self.mode == "shadow":
            self._log_shadow_event(decision)
        self.decisions.append(decision)
        self.last_decision = decision
        return decision

    def compact(
        self,
        pages: Sequence[ContextPage],
        *,
        wake_from_hibernation: bool = False,
        override_post_mlock_frame: str | None = None,
        keep_recent_evict: int = 2,
        tracked_files: Sequence[str | Path] | None = None,
    ) -> CompactionResult:
        """Run CompactionInterceptor and notify SigthrashMonitor of evicted resources."""
        w_digest = self.monitor.current_workspace_digest(tracked_files)
        try:
            result = self.compactor.compact(
                pages,
                workspace_state_digest=w_digest,
                wake_from_hibernation=wake_from_hibernation,
                override_post_mlock_frame=override_post_mlock_frame,
                keep_recent_evict=keep_recent_evict,
            )
        except MlockTamperError as exc:
            receipt0_id = self._maybe_sign_receipt(
                action_type="MLOCK_TAMPER_ABORT",
                payload_summary={
                    "lease_id": self.lease.lease_id,
                    "cert_id": exc.certificate.cert_id if exc.certificate else None,
                    "error": str(exc),
                },
                p_fail=1.0,
                force=True,
            )
            if self.mode == "enforce":
                self.halted = True
                self.halt_reason = str(exc)
                raise
            tamper_decision = ProxyDecision(
                allowed=True,
                mode=self.mode,
                protocol="compaction",
                tool_name="compact",
                action_taken="SHADOW_ABORT_MLOCK_TAMPER",
                receipt0_id=receipt0_id,
                reason=str(exc),
            )
            self._log_shadow_event(tamper_decision)
            self.decisions.append(tamper_decision)
            self.last_decision = tamper_decision
            return CompactionResult(
                mlock_frame=self.lease.pinned_text,
                retained_pages=[],
                evicted_pages=[],
                reanchor_text=None,
                certificate=exc.certificate,  # type: ignore[arg-type]
                assembled_context="",
            )

        evicted_resources = [
            page.resource_id for page in result.evicted_pages if page.resource_id
        ]
        if evicted_resources:
            self.monitor.notify_compaction_eviction(evicted_resources)
        return result

    def handle_anthropic_message(
        self,
        payload: Mapping[str, Any],
        *,
        tool_results: Mapping[str, str] | None = None,
        workspace_files: Sequence[str | Path] | None = None,
        test_failures: int | None = None,
    ) -> dict[str, Any]:
        """Translate and govern Anthropic messages with tool_use/tool_result blocks."""
        if "messages" in payload and isinstance(payload["messages"], list):
            messages = [dict(m) for m in payload["messages"]]
        else:
            messages = [dict(payload)]
        results_map = dict(tool_results or {})
        # Collect inline tool_result text by tool_use_id.
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, Mapping) and block.get("type") == "tool_result":
                        tid = block.get("tool_use_id")
                        if isinstance(tid, str) and tid not in results_map:
                            val = block.get("content", "")
                            results_map[tid] = val if isinstance(val, str) else json.dumps(val)

        decisions: list[ProxyDecision] = []
        blocked_blocks: list[dict[str, Any]] = []
        injections: list[str] = []

        for msg in messages:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                    continue
                tid = str(block.get("id", ""))
                name = str(block.get("name", ""))
                tool_input = block.get("input")
                args = dict(tool_input) if isinstance(tool_input, Mapping) else {}
                out = results_map.get(tid, "")
                decision = self.evaluate_tool_call(
                    name,
                    args,
                    protocol="anthropic",
                    output=out,
                    tracked_files=workspace_files,
                    test_failures=test_failures,
                )
                decisions.append(decision)
                if decision.injection_text:
                    injections.append(decision.injection_text)
                if not decision.allowed:
                    blocked_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tid,
                            "is_error": True,
                            "content": decision.reason or decision.action_taken,
                        }
                    )

        system_injection = "\n".join(injections) if injections else None
        out_messages = list(messages)
        if blocked_blocks:
            out_messages.append({"role": "user", "content": blocked_blocks})
        return {
            "protocol": "anthropic",
            "allowed": all(d.allowed for d in decisions),
            "decisions": decisions,
            "system_injection": system_injection,
            "messages": out_messages,
        }

    def handle_openai_message(
        self,
        payload: Mapping[str, Any],
        *,
        tool_outputs: Mapping[str, str] | None = None,
        workspace_files: Sequence[str | Path] | None = None,
        test_failures: int | None = None,
    ) -> dict[str, Any]:
        """Translate and govern OpenAI messages with tool_calls."""
        if "messages" in payload and isinstance(payload["messages"], list):
            messages = [dict(m) for m in payload["messages"]]
        else:
            messages = [dict(payload)]
        outputs_map = dict(tool_outputs or {})
        for msg in messages:
            if msg.get("role") == "tool" and isinstance(msg.get("tool_call_id"), str):
                tid = msg["tool_call_id"]
                if tid not in outputs_map:
                    outputs_map[tid] = str(msg.get("content", ""))

        decisions: list[ProxyDecision] = []
        blocked_msgs: list[dict[str, Any]] = []
        injections: list[str] = []

        for msg in messages:
            tool_calls = msg.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for call in tool_calls:
                if not isinstance(call, Mapping):
                    continue
                tid = str(call.get("id", ""))
                fn = call.get("function")
                if not isinstance(fn, Mapping):
                    continue
                name = str(fn.get("name", ""))
                raw_args = fn.get("arguments", {})
                if isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError:
                        parsed = {"command": raw_args}
                    args = dict(parsed) if isinstance(parsed, Mapping) else {}
                elif isinstance(raw_args, Mapping):
                    args = dict(raw_args)
                else:
                    args = {}
                out = outputs_map.get(tid, "")
                decision = self.evaluate_tool_call(
                    name,
                    args,
                    protocol="openai",
                    output=out,
                    tracked_files=workspace_files,
                    test_failures=test_failures,
                )
                decisions.append(decision)
                if decision.injection_text:
                    injections.append(decision.injection_text)
                if not decision.allowed:
                    blocked_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tid,
                            "content": f"MLOCK_BLOCKED: {decision.reason or decision.action_taken}",
                        }
                    )

        system_injection = "\n".join(injections) if injections else None
        out_messages = list(messages)
        if system_injection:
            out_messages.append({"role": "system", "content": system_injection})
        if blocked_msgs:
            out_messages.extend(blocked_msgs)
        return {
            "protocol": "openai",
            "allowed": all(d.allowed for d in decisions),
            "decisions": decisions,
            "system_injection": system_injection,
            "messages": out_messages,
        }

    def handle_mcp_request(
        self,
        request: Mapping[str, Any],
        *,
        output_text: str = "",
        workspace_files: Sequence[str | Path] | None = None,
        test_failures: int | None = None,
    ) -> dict[str, Any]:
        """Translate and govern an MCP JSON-RPC 2.0 tools/call request."""
        req_id = request.get("id")
        if request.get("jsonrpc") != "2.0" or request.get("method") != "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32600,
                    "message": "Expected JSON-RPC 2.0 method 'tools/call'",
                },
            }
        params = request.get("params")
        if not isinstance(params, Mapping) or not isinstance(params.get("name"), str):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602,
                    "message": "Invalid params: missing tool 'name'",
                },
            }
        tool_name = params["name"]
        raw_args = params.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        decision = self.evaluate_tool_call(
            tool_name,
            args,
            protocol="mcp",
            output=output_text,
            tracked_files=workspace_files,
            test_failures=test_failures,
        )
        if not decision.allowed:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32001,
                    "message": decision.reason or decision.action_taken,
                    "data": decision.to_dict(),
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "allowed": True,
                "action_taken": decision.action_taken,
                "injection_text": decision.injection_text,
                "decision": decision.to_dict(),
            },
        }

    def export_bundle(self) -> dict[str, Any]:
        """Export an offline-verifiable bundle compatible with mlock.verify.verify_bundle()."""
        return {
            "lease": self.lease.to_dict(),
            "compaction_certs": [cert.to_dict() for cert in self.compactor.certificates],
            "alerts": [alert.to_dict() for alert in self.monitor.alerts],
            "paired_receipts": self.ledger.to_bundle_receipts(),
            "public_key_b64": self.public_key_b64,
        }
