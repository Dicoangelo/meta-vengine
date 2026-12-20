"""Read-only shadow trace auditor for BoundaryCore mlock-lease v0.2.0.

Pure Python 3.10+ stdlib only. Ingests Claude Code tool-events.jsonl,
OpenAI/Anthropic/MCP JSON-RPC JSONL streams, and Antigravity transcript.jsonl
with mandatory privacy filtering, redaction, four deterministic empirical
detectors, Ed25519 + RFC 8785 JCS signed JSON output, and a self-contained
Black Amethyst executive HTML report.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mlock.benchmark import wilson_ci
from mlock.crypto import (
    PQC_RESERVED_ALG,
    b64_encode,
    build_crypto_envelope,
    ed25519_public_from_seed,
    generate_ed25519_keypair,
    merkle_root,
    sha256_bytes,
    sha256_canonical,
)
from mlock.paired_ledger import PairedReceiptLedger
from mlock.sigthrash import SigthrashMonitor
from mlock.spec import utc_now_iso

AUDIT_REPORT_SCHEMA_VERSION = "mlock.audit_report.v0.1"
PAIRED_RECEIPTS_SUMMARY_SCHEMA_VERSION = "metaventions.paired_receipts_summary.v0.1"
AUDITOR_VERSION = "0.2.0"

# Generic security/secret keywords safe for public OSS source.
# Employer, client, or personal terms are supplied via --deny-keywords / --deny-file
# or MLOCK_DENY_KEYWORDS and are never echoed in plaintext in output artifacts.
DEFAULT_DENY_KEYWORDS: tuple[str, ...] = (
    "begin private key",
    "begin rsa private key",
    "begin openssh private key",
    "begin ec private key",
    "aws_secret_access_key",
    "client_secret=",
    "refresh_token=",
    "id_token=",
)

# Token-boundary regex catching API keys and bearer tokens without falsely
# dropping ordinary identifiers such as "task-123".
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:sk-(?:ant-|proj-)?|ghp_|gho_|github_pat_|xoxb-|xoxp-|AIza|AKIA|ASIA|glpat-|hf_)"
    r"[A-Za-z0-9._-]{4,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{6,}",
    re.IGNORECASE,
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_HOME_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._-]+(?:/[^\s\"'`,;)]*)?|"
    r"/home/[A-Za-z0-9._-]+(?:/[^\s\"'`,;)]*)?|"
    r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\[^\s\"'`,;)]*)?)"
)

_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "edit",
        "write",
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "apply_patch",
        "patch",
        "create_file",
        "append_file",
        "delete_file",
    }
)
_READ_SEARCH_TOOLS: frozenset[str] = frozenset(
    {
        "read",
        "read_file",
        "grep",
        "grep_search",
        "glob",
        "find_by_name",
        "list_dir",
        "search",
        "view_file",
    }
)
_EXEC_TOOLS: frozenset[str] = frozenset(
    {
        "bash",
        "run_command",
        "shell",
        "exec",
        "terminal",
        "execute",
        "sh",
        "zsh",
    }
)
_MECHANICAL_CMD_RE = re.compile(
    r"^\s*(?:ruff|eslint|prettier|black|flake8|mypy|tsc|gofmt|cargo\s+(?:fmt|check|clippy)|"
    r"pytest|git\s+(?:status|diff|log)|ls|cat|head|tail|grep|rg)\b",
    re.IGNORECASE,
)

# Conservative deterministic call-to-token estimates used ONLY when traces
# lack measured token fields (never conflated with measured trace tokens).
EST_TOKENS_BY_CLASS: dict[str, int] = {
    "READ": 420,
    "GREP": 260,
    "GLOB": 180,
    "EDIT": 320,
    "WRITE": 380,
    "BASH": 300,
    "DEFAULT": 250,
}

UPDATE3_PILOT_MIN_N = 500
UPDATE3_PUBLIC_MIN_N = 1000
UPDATE3_PILOT_MIN_POSITIVES = 10
UPDATE3_PUBLIC_MIN_POSITIVES = 30
UPDATE3_BASE_RATE_MIN = 0.05
UPDATE3_BASE_RATE_MAX = 0.95
COMPACTION_GAP_THRESHOLD = 10


@dataclass
class NormalizedTraceEvent:
    """Single privacy-filtered normalized tool call extracted from any supported trace."""

    session_id: str
    order_index: int
    ts_epoch: float | None
    ts_iso: str | None
    source_format: str
    tool_name: str
    tool_lower: str
    repo_label: str
    resource_id: str
    has_resource: bool
    is_mutating: bool
    is_read_search: bool
    is_exec: bool
    success: bool | None
    exit_code: int | None
    error_category: str | None
    has_mechanical_cmd: bool
    redacted_cmd: str | None
    measured_tokens: int | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    interval: tuple[int, int] | None = None
    extra_args: dict[str, Any] = field(default_factory=dict)


def _short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:length]


def _classify_error_marker(marker: Any, success: bool | None, exit_code: int | None) -> str | None:
    """Map arbitrary error text to a safe, non-leaking category token."""
    if marker is None or marker == "":
        if exit_code is not None and exit_code != 0:
            return "exit_nonzero"
        if success is False:
            return "failed"
        return None
    low = str(marker).lower()
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if "traceback" in low:
        return "traceback"
    if "not found" in low or "no such file" in low:
        return "not_found"
    if "permission" in low or "denied" in low:
        return "permission_denied"
    if "fail" in low:
        return "failed"
    if "error" in low:
        return "error"
    return "other_error"


def _parse_timestamp(raw_ts: Any) -> tuple[float | None, str | None]:
    """Parse Unix epoch numbers or ISO-8601 strings into (epoch, iso_utc)."""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None, None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val) or val <= 0:
            return None, None
        # Normalize millisecond epochs if encountered.
        if val > 1e12:
            val /= 1000.0
        try:
            iso = datetime.fromtimestamp(val, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            return val, iso
        except (OSError, OverflowError, ValueError):
            return val, None
    if isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return None, None
        try:
            as_num = float(text)
            return _parse_timestamp(as_num)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp(), dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            return None, None
    return None, None


def _estimate_call_tokens(tool_lower: str) -> int:
    if tool_lower in ("read", "read_file", "view_file"):
        return EST_TOKENS_BY_CLASS["READ"]
    if tool_lower in ("grep", "grep_search", "search"):
        return EST_TOKENS_BY_CLASS["GREP"]
    if tool_lower in ("glob", "find_by_name", "list_dir"):
        return EST_TOKENS_BY_CLASS["GLOB"]
    if tool_lower in ("edit", "edit_file", "replace_file_content", "multi_replace_file_content", "patch", "apply_patch"):
        return EST_TOKENS_BY_CLASS["EDIT"]
    if tool_lower in ("write", "write_file", "create_file", "append_file", "delete_file"):
        return EST_TOKENS_BY_CLASS["WRITE"]
    if tool_lower in _EXEC_TOOLS:
        return EST_TOKENS_BY_CLASS["BASH"]
    return EST_TOKENS_BY_CLASS["DEFAULT"]


def _scrub_inline_pii(text: str) -> str:
    """Replace emails, secret tokens, and home paths in freeform text."""
    cleaned = _EMAIL_RE.sub("<email_redacted>", text)
    cleaned = _SECRET_TOKEN_RE.sub("<secret_redacted>", cleaned)
    cleaned = _HOME_PATH_RE.sub(lambda m: f"<path_{_short_hash(m.group(0), 10)}>", cleaned)
    return cleaned


def _redact_session_id(raw_sid: str, *, redact: bool) -> str:
    sid = raw_sid.strip() if raw_sid else "default"
    if not redact:
        return sid
    return f"ses_{_short_hash(sid, 12)}"


def _resolve_repo_label(
    cwd: str,
    file_path: str,
    allow_repos: tuple[str, ...],
    *,
    redact: bool,
) -> str:
    hay = f"{cwd} {file_path}".lower()
    for repo in allow_repos:
        if repo in hay:
            return repo
    if cwd:
        base = Path(cwd.rstrip("/\\")).name or "root"
        return f"repo_{_short_hash(cwd, 8)}" if redact else base
    if file_path:
        return f"repo_{_short_hash(file_path, 8)}" if redact else "unscoped"
    return "unscoped"


def _redact_path(
    raw_path: str,
    repo_label: str,
    *,
    redact: bool,
) -> str:
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if not redact:
        return cleaned
    return f"/{repo_label}/{_short_hash(cleaned, 12)}"


def _extract_command_from_args(args: Mapping[str, Any]) -> str | None:
    for key in ("command", "cmd", "CommandLine"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_path_from_args(args: Mapping[str, Any]) -> str:
    for key in ("file_path", "path", "Path", "filepath", "file", "target", "target_file", "filename"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _normalize_tool_flags(tool_name: str) -> tuple[str, bool, bool, bool]:
    low = tool_name.strip().lower() or "unknown"
    return (
        low,
        low in _MUTATING_TOOLS,
        low in _READ_SEARCH_TOOLS,
        low in _EXEC_TOOLS,
    )


def _normalize_single_call(
    *,
    raw_sid: str,
    order_index: int,
    raw_ts: Any,
    source_format: str,
    tool_name: str,
    raw_cwd: str,
    raw_path: str,
    args: Mapping[str, Any],
    success: bool | None,
    exit_code: int | None,
    error_marker: Any,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_read_tokens: int | None,
    allow_repos: tuple[str, ...],
    redact: bool,
) -> NormalizedTraceEvent:
    ts_epoch, ts_iso = _parse_timestamp(raw_ts)
    low, is_mut, is_read, is_exec = _normalize_tool_flags(tool_name)
    repo_label = _resolve_repo_label(raw_cwd, raw_path, allow_repos, redact=redact)
    sid = _redact_session_id(raw_sid, redact=redact)
    eff_path = raw_path or _extract_path_from_args(args)
    redacted_res = _redact_path(eff_path, repo_label, redact=redact) if eff_path else ""
    raw_cmd = _extract_command_from_args(args)
    has_mech_cmd = bool(raw_cmd and _MECHANICAL_CMD_RE.match(raw_cmd))
    redacted_cmd: str | None = None
    if raw_cmd:
        redacted_cmd = _scrub_inline_pii(raw_cmd) if redact else raw_cmd
        if is_exec and has_mech_cmd:
            # Keep only leading verb/subcommand safely when redacted.
            if redact:
                toks = raw_cmd.split()
                redacted_cmd = " ".join(toks[:2]) if len(toks) >= 2 and toks[0] in ("git", "cargo") else toks[0]
    if not redacted_res and is_exec and raw_cmd:
        redacted_res = f"/{repo_label}/cmd_{_short_hash(raw_cmd, 12)}" if redact else f"cmd:{raw_cmd[:48]}"

    measured: int | None = None
    token_parts = [x for x in (input_tokens, output_tokens, cache_read_tokens) if isinstance(x, int) and x >= 0]
    if token_parts:
        measured = sum(token_parts)

    eff_success = success
    if eff_success is None and exit_code is not None:
        eff_success = exit_code == 0
    err_cat = _classify_error_marker(error_marker, eff_success, exit_code)

    interval: tuple[int, int] | None = None
    start = args.get("start_line", args.get("StartLine"))
    end = args.get("end_line", args.get("EndLine"))
    if isinstance(start, int) and not isinstance(start, bool) and isinstance(end, int) and not isinstance(end, bool) and end >= start:
        interval = (start, end + 1)

    return NormalizedTraceEvent(
        session_id=sid,
        order_index=order_index,
        ts_epoch=ts_epoch,
        ts_iso=ts_iso,
        source_format=source_format,
        tool_name=tool_name.strip() or "unknown",
        tool_lower=low,
        repo_label=repo_label,
        resource_id=redacted_res,
        has_resource=bool(redacted_res),
        is_mutating=is_mut,
        is_read_search=is_read,
        is_exec=is_exec,
        success=eff_success,
        exit_code=exit_code,
        error_category=err_cat,
        has_mechanical_cmd=has_mech_cmd,
        redacted_cmd=redacted_cmd,
        measured_tokens=measured,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        interval=interval,
    )


def _as_optional_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    return None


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


def _extract_events_from_record(
    obj: Mapping[str, Any],
    *,
    order_start: int,
    allow_repos: tuple[str, ...],
    redact: bool,
    default_sid: str,
) -> list[NormalizedTraceEvent]:
    """Auto-detect format and extract normalized tool events from one JSONL object."""
    raw_sid = str(obj.get("session_id") or obj.get("conversation_id") or default_sid)
    raw_cwd = str(obj.get("cwd") or obj.get("workspace") or "")
    raw_ts = obj.get("ts") or obj.get("timestamp") or obj.get("created_at")
    in_tok = _as_optional_int(obj.get("input_tokens"))
    out_tok = _as_optional_int(obj.get("output_tokens"))
    cache_tok = _as_optional_int(obj.get("cache_read_tokens"))
    exit_code = _as_optional_int(obj.get("exit_code"))
    # Format 1: Claude Code tool-events.jsonl (success may be bool or 0/1 int).
    raw_success = obj.get("success")
    if isinstance(raw_success, bool):
        success: bool | None = raw_success
    elif isinstance(raw_success, int) and raw_success in (0, 1):
        success = bool(raw_success)
    else:
        success = None
    err_marker = obj.get("error_marker") or obj.get("error")

    # Format 1: Claude Code tool-events.jsonl
    if isinstance(obj.get("tool"), str) and "jsonrpc" not in obj:
        raw_fp = str(obj.get("file_path") or "")
        args = _parse_json_args(obj.get("args") or obj.get("input"))
        return [
            _normalize_single_call(
                raw_sid=raw_sid,
                order_index=order_start,
                raw_ts=raw_ts,
                source_format="claude_tool_events",
                tool_name=obj["tool"],
                raw_cwd=raw_cwd,
                raw_path=raw_fp,
                args=args,
                success=success,
                exit_code=exit_code,
                error_marker=err_marker,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cache_tok,
                allow_repos=allow_repos,
                redact=redact,
            )
        ]

    # Format 2a: MCP JSON-RPC 2.0 tools/call
    if obj.get("jsonrpc") == "2.0" and obj.get("method") == "tools/call":
        params = obj.get("params")
        if isinstance(params, Mapping) and isinstance(params.get("name"), str):
            args = _parse_json_args(params.get("arguments"))
            return [
                _normalize_single_call(
                    raw_sid=raw_sid,
                    order_index=order_start,
                    raw_ts=raw_ts,
                    source_format="mcp_jsonrpc",
                    tool_name=params["name"],
                    raw_cwd=raw_cwd,
                    raw_path=str(args.get("file_path") or args.get("path") or ""),
                    args=args,
                    success=success,
                    exit_code=exit_code,
                    error_marker=err_marker,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cache_read_tokens=cache_tok,
                    allow_repos=allow_repos,
                    redact=redact,
                )
            ]
        return []

    # Format 3: Antigravity transcript.jsonl (tool_calls with optional token/exit fields)
    if isinstance(obj.get("tool_calls"), list):
        is_agy = any(
            k in obj for k in ("input_tokens", "output_tokens", "cache_read_tokens", "exit_code")
        )
        fmt = "antigravity_transcript" if is_agy else "openai_tool_calls"
        events: list[NormalizedTraceEvent] = []
        calls = obj["tool_calls"]
        for idx, call in enumerate(calls):
            if not isinstance(call, Mapping):
                continue
            fn = call.get("function")
            if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                name = fn["name"]
                args = _parse_json_args(fn.get("arguments"))
            elif isinstance(call.get("name"), str):
                name = call["name"]
                args = _parse_json_args(call.get("args") or call.get("arguments") or call.get("input"))
            elif isinstance(call.get("tool"), str):
                name = call["tool"]
                args = _parse_json_args(call.get("args") or call.get("arguments") or call.get("input"))
            else:
                continue
            call_exit = _as_optional_int(call.get("exit_code"))
            eff_exit = call_exit if call_exit is not None else exit_code
            call_raw_ok = call.get("success")
            if isinstance(call_raw_ok, bool):
                call_ok: bool | None = call_raw_ok
            elif isinstance(call_raw_ok, int) and call_raw_ok in (0, 1):
                call_ok = bool(call_raw_ok)
            else:
                call_ok = success
            call_err = call.get("error_marker") or call.get("error") or err_marker
            # Attach line-level token totals once (on first extracted call) to avoid double-counting.
            events.append(
                _normalize_single_call(
                    raw_sid=str(call.get("session_id") or raw_sid),
                    order_index=order_start + idx,
                    raw_ts=call.get("ts") or call.get("timestamp") or raw_ts,
                    source_format=fmt,
                    tool_name=name,
                    raw_cwd=str(call.get("cwd") or raw_cwd),
                    raw_path=str(call.get("file_path") or _extract_path_from_args(args)),
                    args=args,
                    success=call_ok,
                    exit_code=eff_exit,
                    error_marker=call_err,
                    input_tokens=in_tok if idx == 0 else None,
                    output_tokens=out_tok if idx == 0 else None,
                    cache_read_tokens=cache_tok if idx == 0 else None,
                    allow_repos=allow_repos,
                    redact=redact,
                )
            )
        return events

    # Format 2b: Anthropic content blocks (direct or wrapped in messages[])
    blocks: list[Mapping[str, Any]] = []
    if isinstance(obj.get("content"), list):
        blocks.extend(b for b in obj["content"] if isinstance(b, Mapping))
    elif isinstance(obj.get("messages"), list):
        for msg in obj["messages"]:
            if isinstance(msg, Mapping):
                if isinstance(msg.get("content"), list):
                    blocks.extend(b for b in msg["content"] if isinstance(b, Mapping))
                if isinstance(msg.get("tool_calls"), list):
                    sub = _extract_events_from_record(
                        {
                            "session_id": raw_sid,
                            "cwd": raw_cwd,
                            "ts": raw_ts,
                            "tool_calls": msg["tool_calls"],
                        },
                        order_start=order_start,
                        allow_repos=allow_repos,
                        redact=redact,
                        default_sid=default_sid,
                    )
                    if sub:
                        return sub

    if blocks:
        result_map: dict[str, tuple[bool | None, str | None]] = {}
        for block in blocks:
            if block.get("type") == "tool_result":
                tid = str(block.get("tool_use_id") or "")
                is_err = block.get("is_error") is True
                result_map[tid] = (not is_err, "error" if is_err else None)
        events = []
        for idx, block in enumerate(blocks):
            if block.get("type") != "tool_use" or not isinstance(block.get("name"), str):
                continue
            tid = str(block.get("id") or "")
            args = _parse_json_args(block.get("input"))
            b_ok, b_err = result_map.get(tid, (success, err_marker))
            events.append(
                _normalize_single_call(
                    raw_sid=raw_sid,
                    order_index=order_start + idx,
                    raw_ts=raw_ts,
                    source_format="anthropic_messages",
                    tool_name=block["name"],
                    raw_cwd=raw_cwd,
                    raw_path=_extract_path_from_args(args),
                    args=args,
                    success=b_ok,
                    exit_code=exit_code,
                    error_marker=b_err,
                    input_tokens=in_tok if idx == 0 else None,
                    output_tokens=out_tok if idx == 0 else None,
                    cache_read_tokens=cache_tok if idx == 0 else None,
                    allow_repos=allow_repos,
                    redact=redact,
                )
            )
        return events

    return []


def _record_matches_allow_repos(
    obj: Mapping[str, Any],
    raw_line_low: str,
    allow_repos: tuple[str, ...],
) -> bool:
    if not allow_repos:
        return True
    cwd = str(obj.get("cwd") or obj.get("workspace") or "")
    fp = str(obj.get("file_path") or "")
    if cwd or fp:
        hay = f"{cwd} {fp}".lower()
        return any(repo in hay for repo in allow_repos)
    return any(repo in raw_line_low for repo in allow_repos)


def _normalize_filter_terms(items: Sequence[str] | None) -> tuple[str, ...]:
    if not items:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        for piece in str(raw).split(","):
            term = piece.strip().lower()
            if term and term not in seen:
                seen.add(term)
                out.append(term)
    return tuple(out)


def _load_deny_file(path: str | Path | None) -> list[str]:
    if path is None:
        return []
    p = Path(path)
    lines: list[str] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lines.append(stripped)
    return lines


def _percentile(sorted_vals: Sequence[int], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = rank - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def _analyze_sessions(
    sessions: Mapping[str, list[NormalizedTraceEvent]],
    *,
    seed32: bytes,
    key_id: str,
    audit_id: str,
    sample_limit: int = 10,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run all 4 empirical detectors across privacy-filtered, sorted sessions."""
    # Detector 1: SIGTHRASH v2 shadow replay accumulators.
    escalation_counts: Counter[str] = Counter()
    detector_counts: Counter[str] = Counter()
    thrash_tool_counts: Counter[str] = Counter()
    sessions_with_alert: set[str] = set()
    sessions_with_halt: set[str] = set()
    worst_revisit = 0
    cooldown_2_candidates = 0
    recoverable_calls = 0
    recoverable_est_tokens = 0
    recoverable_measured_tokens = 0
    measured_tokens_total = 0
    estimated_tokens_total = 0
    events_with_measured_tokens = 0
    events_with_estimated_tokens = 0

    # Detector 2: KEEL-style deterministic offload accumulators.
    consec_identical_read_glob_grep = 0
    repeated_unchanged_read_in_session = 0
    consec_bash_burst_calls = 0
    explicit_mech_cmd_cycles = 0
    offload_tool_counts: Counter[str] = Counter()
    offload_est_tokens = 0
    offload_measured_tokens = 0
    offload_unique_calls = 0

    # Detector 3: Long-session MLOCK compaction-drift accumulators.
    session_lengths: list[int] = []
    ge_40 = 0
    ge_80 = 0
    ge_150 = 0
    post_gap_rereads = 0
    total_unedited_rereads = 0
    distinct_reread_files: set[str] = set()
    sessions_with_post_gap_reread: set[str] = set()
    worst_reread_gap = 0

    # Detector 4: External-oracle paired (Receipt_0, Receipt_1) harvester.
    n_total_edits_writes = 0
    n_failed_edits_total = 0
    all_pairs: list[dict[str, Any]] = []
    pair_digests: list[str] = []
    by_repo_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"paired": 0, "fail": 0, "pass": 0})
    oracle_sources: Counter[str] = Counter()

    for sid in sorted(sessions):
        events = sessions[sid]
        events.sort(key=lambda e: (e.ts_epoch is None, e.ts_epoch or 0.0, e.order_index))
        n_ev = len(events)
        session_lengths.append(n_ev)
        if n_ev >= 40:
            ge_40 += 1
        if n_ev >= 80:
            ge_80 += 1
        if n_ev >= 150:
            ge_150 += 1

        monitor = SigthrashMonitor(session_id=sid, max_stall_tokens=4000, cwd=None)
        w_t = sha256_bytes(f"init:{sid}".encode("utf-8"))
        monitor.seed_initial_workspace(override_digest=w_t)
        seen_resources: set[str] = set()

        prev_read_key: tuple[str, str] | None = None
        last_read_seen: dict[tuple[str, str], tuple[str, int]] = {}
        mech_cmd_seen: dict[tuple[str, str], int] = {}
        bash_run = 0
        pending_edit: NormalizedTraceEvent | None = None
        pending_edit_idx = -1

        for idx, ev in enumerate(events):
            call_est_tok = _estimate_call_tokens(ev.tool_lower)
            if ev.measured_tokens is not None:
                measured_tokens_total += ev.measured_tokens
                events_with_measured_tokens += 1
                eff_tok_for_monitor = ev.measured_tokens
            else:
                estimated_tokens_total += call_est_tok
                events_with_estimated_tokens += 1
                eff_tok_for_monitor = call_est_tok

            # Advance synthetic workspace digest only on successful mutating calls.
            if ev.is_mutating and ev.success is not False:
                w_t = sha256_bytes(f"{w_t}:{idx}:{ev.resource_id}".encode("utf-8"))

            # Build privacy-safe args for SigthrashMonitor (no host cwd resolution).
            mon_args: dict[str, Any] = {}
            if ev.has_resource and not (ev.is_exec and ev.redacted_cmd):
                mon_args["path"] = ev.resource_id
            elif ev.is_exec and ev.redacted_cmd:
                mon_args["command"] = ev.redacted_cmd
            if ev.interval is not None:
                mon_args["start_line"] = ev.interval[0]
                mon_args["end_line"] = max(ev.interval[0], ev.interval[1] - 1)

            # Mirror live new_inodes working-set expansion in redacted replay (cwd=None):
            # first-time observation of a resource resets stall_tokens_burned, and calls with
            # neither a resource path nor command text do not inflate STALL_BUDGET.
            is_new_resource = False
            if ev.has_resource and ev.resource_id not in seen_resources:
                seen_resources.add(ev.resource_id)
                is_new_resource = True
                monitor.stall_tokens_burned = 0
            tokens_for_stall = (
                eff_tok_for_monitor
                if (ev.has_resource or ev.redacted_cmd is not None) and not is_new_resource
                else 0
            )

            obs = monitor.observe(
                ev.tool_name,
                mon_args,
                output="",
                tokens_burned=tokens_for_stall,
                workspace_state_digest=w_t,
                cwd=None,
            )

            if obs.revisit_count > worst_revisit:
                worst_revisit = obs.revisit_count
            if obs.escalation_level is not None:
                escalation_counts[obs.escalation_level] += 1
                sessions_with_alert.add(sid)
                if obs.alert is not None:
                    detector_counts[obs.alert.detector] += 1
                if obs.escalation_level == "HALT_3":
                    sessions_with_halt.add(sid)
                if obs.escalation_level == "WARN_1" and obs.revisit_count >= 2:
                    cooldown_2_candidates += 1
                if obs.escalation_level == "HALT_3" or obs.revisit_count >= 3:
                    recoverable_calls += 1
                    thrash_tool_counts[obs.normalized.canonical_tool_class] += 1
                    if ev.measured_tokens is not None:
                        recoverable_measured_tokens += ev.measured_tokens
                    else:
                        recoverable_est_tokens += call_est_tok

            # Detector 2: KEEL-style deterministic offload.
            is_offload = False
            if ev.is_read_search and ev.has_resource:
                rk = (ev.tool_lower, ev.resource_id)
                if prev_read_key == rk:
                    consec_identical_read_glob_grep += 1
                    offload_tool_counts[f"consec_{ev.tool_lower.upper()}"] += 1
                    is_offload = True
                prev_read_key = rk
                bash_run = 0

                prev_seen = last_read_seen.get(rk)
                if prev_seen is not None and prev_seen[0] == w_t:
                    total_unedited_rereads += 1
                    distinct_reread_files.add(ev.resource_id)
                    gap = idx - prev_seen[1]
                    if gap > worst_reread_gap:
                        worst_reread_gap = gap
                    if gap >= COMPACTION_GAP_THRESHOLD:
                        post_gap_rereads += 1
                        sessions_with_post_gap_reread.add(sid)
                    if not is_offload:
                        repeated_unchanged_read_in_session += 1
                        offload_tool_counts[f"reread_{ev.tool_lower.upper()}"] += 1
                        is_offload = True
                last_read_seen[rk] = (w_t, idx)
            elif ev.is_exec:
                prev_read_key = None
                bash_run += 1
                if bash_run >= 3:
                    consec_bash_burst_calls += 1
                    offload_tool_counts["SHELL_BURST_3PLUS"] += 1
                    is_offload = True
                if ev.has_mechanical_cmd and ev.redacted_cmd:
                    mk = (ev.redacted_cmd, w_t)
                    if mk in mech_cmd_seen:
                        explicit_mech_cmd_cycles += 1
                        offload_tool_counts["MECHANICAL_CMD_REPEAT"] += 1
                        is_offload = True
                    mech_cmd_seen[mk] = idx
            else:
                prev_read_key = None
                bash_run = 0

            if is_offload:
                offload_unique_calls += 1
                if ev.measured_tokens is not None:
                    offload_measured_tokens += ev.measured_tokens
                else:
                    offload_est_tokens += call_est_tok

            # Detector 4: External-oracle successful Edit/Write -> subsequent Exec pair harvesting.
            if ev.is_mutating:
                n_total_edits_writes += 1
                if ev.success is False:
                    n_failed_edits_total += 1
                else:
                    pending_edit = ev
                    pending_edit_idx = idx
            elif ev.is_exec and pending_edit is not None and (ev.success is not None or ev.exit_code is not None or ev.error_category is not None):
                is_fail = (
                    ev.success is False
                    or (ev.exit_code is not None and ev.exit_code != 0)
                    or ev.error_category is not None
                )
                outcome = 1 if is_fail else 0
                oracle_src = (
                    "antigravity_exec_exit_code"
                    if ev.source_format == "antigravity_transcript"
                    else f"{ev.source_format}_exec_outcome"
                )
                oracle_sources[oracle_src] += 1
                repo = pending_edit.repo_label
                by_repo_counts[repo]["paired"] += 1
                if outcome == 1:
                    by_repo_counts[repo]["fail"] += 1
                else:
                    by_repo_counts[repo]["pass"] += 1

                pair_record = {
                    "session_id": sid,
                    "repo": repo,
                    "edit_tool": pending_edit.tool_lower,
                    "edit_resource": pending_edit.resource_id or f"/{repo}/unknown",
                    "edit_ts_utc": pending_edit.ts_iso,
                    "exec_ts_utc": ev.ts_iso,
                    "call_gap": idx - pending_edit_idx,
                    "oracle_source": oracle_src,
                    "external_outcome": outcome,
                    "outcome_label": f"exec_{ev.error_category}" if is_fail and ev.error_category else ("exec_fail" if is_fail else "exec_pass"),
                    "is_circular_self_label": False,
                }
                pair_digests.append(sha256_canonical(pair_record))
                all_pairs.append(pair_record)
                pending_edit = None
                pending_edit_idx = -1

    # Aggregate token accounting disclosure.
    if events_with_measured_tokens > 0 and events_with_estimated_tokens == 0:
        token_source = "measured_from_trace"
    elif events_with_measured_tokens > 0:
        token_source = "mixed_measured_and_estimated"
    else:
        token_source = "estimated_deterministic"

    # Compute session length stats.
    session_lengths.sort()
    n_sessions = len(session_lengths)
    total_kept = sum(session_lengths)

    # Aggregate paired-receipt statistics and Update 3 gate readiness.
    n_paired = len(all_pairs)
    fail_count = sum(p["external_outcome"] for p in all_pairs)
    pass_count = n_paired - fail_count
    base_rate_q = (fail_count / n_paired) if n_paired > 0 else 0.0
    bernoulli_var = base_rate_q * (1.0 - base_rate_q)
    ci95 = wilson_ci(fail_count, n_paired)
    all_pairs_merkle = merkle_root(pair_digests)

    # Sign evenly-spaced representative sample pairs via PairedReceiptLedger.
    ledger = PairedReceiptLedger(
        seed32=seed32,
        key_id=key_id,
        lease_id=f"lease-{audit_id}",
        session_id=audit_id,
    )
    if n_paired <= sample_limit:
        sample_indices = list(range(n_paired))
    else:
        step = (n_paired - 1) / float(max(sample_limit - 1, 1))
        sample_indices = sorted({round(i * step) for i in range(sample_limit)})

    for s_idx in sample_indices:
        pr = all_pairs[s_idx]
        r0 = ledger.record_receipt0(
            action_type=f"{pr['edit_tool']}_to_exec",
            payload_summary={
                "repo": pr["repo"],
                "edit_resource": pr["edit_resource"],
                "call_gap": pr["call_gap"],
                "pair_index": s_idx,
            },
            p_fail=0.5,
            lease_id=f"lease-{audit_id}",
            session_id=pr["session_id"],
            raw_secrets_excluded=True,
        )
        ledger.resolve_external_oracle(
            r0.receipt0_id,
            external_outcome=pr["external_outcome"],
            oracle_source=pr["oracle_source"],
            outcome_label=pr["outcome_label"],
            oracle_is_external=True,
            external_anchor_ref=f"pair_merkle:{all_pairs_merkle[:16]}:{s_idx}",
        )

    gate_non_circular = n_paired > 0
    gate_base_rate = n_paired > 0 and (UPDATE3_BASE_RATE_MIN <= base_rate_q <= UPDATE3_BASE_RATE_MAX)
    pilot_ready = (
        gate_non_circular
        and n_paired >= UPDATE3_PILOT_MIN_N
        and fail_count >= UPDATE3_PILOT_MIN_POSITIVES
        and gate_base_rate
    )
    public_ready = (
        gate_non_circular
        and n_paired >= UPDATE3_PUBLIC_MIN_N
        and fail_count >= UPDATE3_PUBLIC_MIN_POSITIVES
        and gate_base_rate
    )

    update3_gates = {
        "pilot_min_n": UPDATE3_PILOT_MIN_N,
        "public_min_n": UPDATE3_PUBLIC_MIN_N,
        "pilot_min_positives": UPDATE3_PILOT_MIN_POSITIVES,
        "public_min_positives": UPDATE3_PUBLIC_MIN_POSITIVES,
        "base_rate_band": [UPDATE3_BASE_RATE_MIN, UPDATE3_BASE_RATE_MAX],
        "external_non_circular_oracle": gate_non_circular,
        "pilot_n_met": n_paired >= UPDATE3_PILOT_MIN_N,
        "pilot_n_progress_pct": round(min(100.0, (n_paired / UPDATE3_PILOT_MIN_N) * 100.0), 2),
        "public_n_met": n_paired >= UPDATE3_PUBLIC_MIN_N,
        "public_n_progress_pct": round(min(100.0, (n_paired / UPDATE3_PUBLIC_MIN_N) * 100.0), 2),
        "base_rate_in_band": gate_base_rate,
        "ready_for_internal_pilot": pilot_ready,
        "ready_for_public_claim": public_ready,
    }

    offload_total = (
        consec_identical_read_glob_grep
        + repeated_unchanged_read_in_session
        + consec_bash_burst_calls
        + explicit_mech_cmd_cycles
    )
    # Each event is counted at most once in offload_unique_calls and offload_*_tokens.
    offload_share_pct = (
        round((offload_unique_calls / total_kept) * 100.0, 2) if total_kept > 0 else 0.0
    )

    detectors = {
        "sigthrash_v2": {
            "alerts_total": int(sum(escalation_counts.values())),
            "structural_loop_alerts": int(
                detector_counts.get("EXACT_BRENT", 0)
                + detector_counts.get("NON_NOVEL_REVISIT", 0)
                + detector_counts.get("OPAQUE_EXEC", 0)
                + detector_counts.get("STATE_REVERT", 0)
            ),
            "stall_budget_alerts": int(detector_counts.get("STALL_BUDGET", 0)),
            "escalation_counts": {
                "WARN_1": int(escalation_counts.get("WARN_1", 0)),
                "PIN_PROMOTE_2": int(escalation_counts.get("PIN_PROMOTE_2", 0)),
                "COOLDOWN_2_DERIVED": int(cooldown_2_candidates),
                "QUARANTINE_3": int(escalation_counts.get("QUARANTINE_3", 0)),
                "HALT_3": int(escalation_counts.get("HALT_3", 0)),
            },
            "detector_breakdown": dict(detector_counts.most_common()),
            "sessions_affected": len(sessions_with_alert),
            "sessions_affected_pct": round((len(sessions_with_alert) / n_sessions) * 100.0, 2) if n_sessions > 0 else 0.0,
            "sessions_with_halt_3": len(sessions_with_halt),
            "worst_revisit_streak": worst_revisit,
            "top_thrashing_tool_classes": [
                {"tool_class": k, "count": v} for k, v in thrash_tool_counts.most_common(10)
            ],
            "recoverable_tool_calls": recoverable_calls,
            "recoverable_calls_pct": round((recoverable_calls / total_kept) * 100.0, 2) if total_kept > 0 else 0.0,
            "token_source": token_source,
            "measured_tokens_total": measured_tokens_total,
            "measured_recoverable_tokens": recoverable_measured_tokens,
            "estimated_tokens_total": estimated_tokens_total,
            "estimated_recoverable_tokens": recoverable_est_tokens,
            "token_estimation_basis": EST_TOKENS_BY_CLASS,
            "recoverable_tokens_is_estimate": recoverable_measured_tokens == 0,
        },
        "keel_offload": {
            "total_candidate_signals": offload_total,
            "unique_candidate_calls": offload_unique_calls,
            "consecutive_identical_read_glob_grep": consec_identical_read_glob_grep,
            "repeated_unchanged_read_in_session": repeated_unchanged_read_in_session,
            "consecutive_bash_burst_calls": consec_bash_burst_calls,
            "explicit_mechanical_cmd_cycles": explicit_mech_cmd_cycles,
            "offload_share_pct": offload_share_pct,
            "top_offload_classes": [
                {"class": k, "count": v} for k, v in offload_tool_counts.most_common(10)
            ],
            "measured_offload_tokens": offload_measured_tokens,
            "estimated_offload_tokens": offload_est_tokens,
            "offload_tokens_is_estimate": offload_measured_tokens == 0,
        },
        "mlock_compaction_drift": {
            "sessions_total": n_sessions,
            "sessions_ge_40_calls": ge_40,
            "sessions_ge_80_calls": ge_80,
            "sessions_ge_150_calls": ge_150,
            "session_call_distribution": {
                "min": session_lengths[0] if session_lengths else 0,
                "median": _percentile(session_lengths, 50),
                "p90": _percentile(session_lengths, 90),
                "p95": _percentile(session_lengths, 95),
                "max": session_lengths[-1] if session_lengths else 0,
            },
            "compaction_gap_threshold_calls": COMPACTION_GAP_THRESHOLD,
            "total_unedited_rereads": total_unedited_rereads,
            "post_gap_unedited_rereads": post_gap_rereads,
            "distinct_reread_files": len(distinct_reread_files),
            "sessions_with_post_gap_reread": len(sessions_with_post_gap_reread),
            "worst_reread_gap_calls": worst_reread_gap,
        },
        "paired_receipts": {
            "schema": "metaventions.paired_receipt.v0.1",
            "pairing_policy": "most_recent_successful_edit_to_next_exec",
            "is_circular_self_label": False,
            "n_total_edits_writes": n_total_edits_writes,
            "n_failed_edits_excluded": n_failed_edits_total,
            "n_paired": n_paired,
            "n_unpaired": max(0, (n_total_edits_writes - n_failed_edits_total) - n_paired),
            "pass_count": pass_count,
            "fail_count": fail_count,
            "base_rate_q": round(base_rate_q, 6),
            "bernoulli_variance": round(bernoulli_var, 6),
            "wilson_95_ci": ci95,
            "mean_brier_uninformative_prior_0_5": 0.25 if n_paired > 0 else None,
            "oracle_sources": dict(oracle_sources.most_common()),
            "by_repo": {
                repo: dict(stats) for repo, stats in sorted(by_repo_counts.items())
            },
            "all_pairs_merkle_root": all_pairs_merkle,
            "signed_sample_count": len(sample_indices),
            "update3_gates": update3_gates,
        },
    }

    paired_summary_payload = {
        "schema": PAIRED_RECEIPTS_SUMMARY_SCHEMA_VERSION,
        "version": AUDITOR_VERSION,
        "audit_id": audit_id,
        "generated_at_utc": utc_now_iso(),
        "pqc_reserved_alg": PQC_RESERVED_ALG,
        "summary": {
            "is_circular_self_label": False,
            "pairing_policy": "most_recent_successful_edit_to_next_exec",
            "n_total_edits_writes": n_total_edits_writes,
            "n_failed_edits_excluded": n_failed_edits_total,
            "n_paired": n_paired,
            "n_unpaired": max(0, (n_total_edits_writes - n_failed_edits_total) - n_paired),
            "pass_count": pass_count,
            "fail_count": fail_count,
            "base_rate_q": round(base_rate_q, 6),
            "bernoulli_variance": round(bernoulli_var, 6),
            "wilson_95_ci": ci95,
            "oracle_sources": dict(oracle_sources.most_common()),
            "by_repo": {repo: dict(stats) for repo, stats in sorted(by_repo_counts.items())},
            "all_pairs_merkle_root": all_pairs_merkle,
        },
        "update3_gates": update3_gates,
        "sample_count": len(sample_indices),
        "sample_receipts": ledger.to_bundle_receipts(),
        "scope_and_non_leakage": {
            "proves_byte_commitment_only": True,
            "proves_factual_truth": False,
            "proves_no_data_exfiltration": False,
            "external_outcome_confirmed": n_paired > 0,
            "raw_secrets_excluded": True,
            "raw_paths_excluded": True,
            "pairing_disclosure": (
                "When raw shell command text is absent from the trace (e.g., Claude Code tool-events.jsonl), "
                "external_outcome reflects the next shell execution following an Edit/Write in the same session, "
                "not an isolated pytest-only command."
            ),
        },
    }
    return detectors, paired_summary_payload


def _sign_document(doc: Mapping[str, Any], seed32: bytes, pub_b64: str, key_id: str) -> dict[str, Any]:
    """Compute canonical content_sha256 and wrap document in Ed25519 crypto_envelope."""
    body_with_pub = {
        k: v for k, v in doc.items() if k not in ("content_sha256", "crypto_envelope", "public_key_b64")
    }
    body_with_pub["public_key_b64"] = pub_b64
    body_with_pub["content_sha256"] = sha256_canonical(body_with_pub)
    body_with_pub["crypto_envelope"] = build_crypto_envelope(body_with_pub, seed32, key_id)
    return body_with_pub


def _svg_bar_chart(rows: Sequence[tuple[str, int, str]], *, width: int = 560) -> str:
    """Render a crisp inline SVG horizontal bar chart with zero external assets."""
    if not rows:
        return '<p class="muted">No signals observed.</p>'
    max_val = max(v for _, v, _ in rows) or 1
    row_h = 30
    height = len(rows) * row_h + 12
    label_w = 210
    bar_max_w = max(80, width - label_w - 86)
    lines = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" aria-label="Detector breakdown chart">'
    ]
    for i, (label, val, color) in enumerate(rows):
        y = 8 + i * row_h
        bw = max(2, int((val / max_val) * bar_max_w)) if val > 0 else 0
        esc_label = html.escape(str(label))
        lines.append(
            f'<text x="0" y="{y + 15}" fill="#CBD5E1" font-size="12" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{esc_label}</text>'
        )
        lines.append(
            f'<rect x="{label_w}" y="{y + 3}" width="{bar_max_w}" height="15" rx="4" fill="#181C2E" />'
        )
        if bw > 0:
            lines.append(
                f'<rect x="{label_w}" y="{y + 3}" width="{bw}" height="15" rx="4" fill="{html.escape(color)}" />'
            )
        lines.append(
            f'<text x="{label_w + bar_max_w + 10}" y="{y + 15}" fill="#F8FAFC" font-size="12" font-weight="600" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{val:,}</text>'
        )
    lines.append("</svg>")
    return "\n".join(lines)


def render_audit_html(report: Mapping[str, Any]) -> str:
    """Render a self-contained single-file Black Amethyst Executive Audit HTML report."""
    ts_sum = report.get("trace_summary", {})
    priv = report.get("privacy_posture", {})
    det = report.get("detectors", {})
    st = det.get("sigthrash_v2", {})
    keel = det.get("keel_offload", {})
    drift = det.get("mlock_compaction_drift", {})
    pr = det.get("paired_receipts", {})
    gates = pr.get("update3_gates", {})
    scope = report.get("scope_and_non_leakage", {})
    env = report.get("crypto_envelope", {})

    esc = st.get("escalation_counts", {})
    dist = drift.get("session_call_distribution", {})
    ci95 = pr.get("wilson_95_ci", {})
    date_range = ts_sum.get("date_range_utc", {})

    repo_rows = "".join(
        f"<tr><td>{html.escape(str(repo))}</td><td class='num'>{cnt:,}</td></tr>"
        for repo, cnt in sorted(ts_sum.get("repo_counts", {}).items(), key=lambda kv: -kv[1])
    )
    tool_rows = "".join(
        f"<tr><td>{html.escape(str(t.get('tool', '')))}</td><td class='num'>{int(t.get('count', 0)):,}</td></tr>"
        for t in ts_sum.get("top_tools", [])[:8]
    )
    thrash_rows = "".join(
        f"<tr><td>{html.escape(str(t.get('tool_class', '')))}</td><td class='num'>{int(t.get('count', 0)):,}</td></tr>"
        for t in st.get("top_thrashing_tool_classes", [])[:6]
    ) or "<tr><td colspan='2' class='muted'>None triggered</td></tr>"

    paired_repo_rows = "".join(
        f"<tr><td>{html.escape(str(repo))}</td><td class='num'>{int(vals.get('paired', 0)):,}</td>"
        f"<td class='num'>{int(vals.get('pass', 0)):,}</td><td class='num'>{int(vals.get('fail', 0)):,}</td>"
        f"<td class='num'>{(vals.get('fail', 0) / max(vals.get('paired', 1), 1) * 100):.2f}%</td></tr>"
        for repo, vals in sorted(pr.get("by_repo", {}).items(), key=lambda kv: -kv[1].get("paired", 0))
    ) or "<tr><td colspan='5' class='muted'>No Edit/Write to exec pairs observed</td></tr>"

    st_chart = _svg_bar_chart(
        [
            ("WARN_1 (advisory)", int(esc.get("WARN_1", 0)), "#22D3EE"),
            ("PIN_PROMOTE_2", int(esc.get("PIN_PROMOTE_2", 0)), "#38BDF8"),
            ("COOLDOWN_2 (derived)", int(esc.get("COOLDOWN_2_DERIVED", 0)), "#818CF8"),
            ("QUARANTINE_3", int(esc.get("QUARANTINE_3", 0)), "#A855F7"),
            ("HALT_3 (loop halt)", int(esc.get("HALT_3", 0)), "#8B5CF6"),
        ]
    )
    keel_chart = _svg_bar_chart(
        [
            ("Consec identical read/glob/grep", int(keel.get("consecutive_identical_read_glob_grep", 0)), "#22D3EE"),
            ("Unchanged session re-reads", int(keel.get("repeated_unchanged_read_in_session", 0)), "#8B5CF6"),
            ("Shell burst (3+ consec)", int(keel.get("consecutive_bash_burst_calls", 0)), "#6366F1"),
            ("Explicit mech cmd repeats", int(keel.get("explicit_mechanical_cmd_cycles", 0)), "#A78BFA"),
        ]
    )
    drift_chart = _svg_bar_chart(
        [
            ("Sessions >= 40 calls", int(drift.get("sessions_ge_40_calls", 0)), "#22D3EE"),
            ("Sessions >= 80 calls", int(drift.get("sessions_ge_80_calls", 0)), "#818CF8"),
            ("Sessions >= 150 calls", int(drift.get("sessions_ge_150_calls", 0)), "#8B5CF6"),
            ("Post-gap re-read sessions", int(drift.get("sessions_with_post_gap_reread", 0)), "#A855F7"),
        ]
    )

    audit_id = html.escape(str(report.get("audit_id", "")))
    sha = html.escape(str(report.get("content_sha256", "")))
    gen_at = html.escape(str(report.get("generated_at_utc", "")))
    key_id = html.escape(str(env.get("key_id", "")))
    pqc_alg = html.escape(str(env.get("pqc_reserved_alg", PQC_RESERVED_ALG)))
    token_label = (
        f"{int(st.get('measured_recoverable_tokens', 0)):,} measured"
        if st.get("measured_recoverable_tokens", 0) > 0
        else f"{int(st.get('estimated_recoverable_tokens', 0)):,} est."
    )
    offload_tok_label = (
        f"{int(keel.get('measured_offload_tokens', 0)):,} measured"
        if keel.get("measured_offload_tokens", 0) > 0
        else f"{int(keel.get('estimated_offload_tokens', 0)):,} est."
    )
    pilot_pct = float(gates.get("pilot_n_progress_pct", 0.0))
    public_pct = float(gates.get("public_n_progress_pct", 0.0))
    pilot_badge = "PASS" if gates.get("ready_for_internal_pilot") else "PENDING"
    public_badge = "PASS" if gates.get("ready_for_public_claim") else "PENDING"
    pilot_cls = "badge-ok" if gates.get("ready_for_internal_pilot") else "badge-warn"
    public_cls = "badge-ok" if gates.get("ready_for_public_claim") else "badge-warn"
    band_ok = "IN BAND" if gates.get("base_rate_in_band") else "OUT OF BAND"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Metaventions AI | Runtime Boundary Audit Report ({audit_id})</title>
<style>
  :root {{
    --bg: #05070D;
    --surface: #0D1120;
    --surface-2: #12172B;
    --border: rgba(139, 92, 246, 0.28);
    --text: #F1F5F9;
    --muted: #94A3B8;
    --amethyst: #8B5CF6;
    --cyan: #22D3EE;
    --ok: #34D399;
    --warn: #FBBF24;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: radial-gradient(circle at 12% 0%, rgba(139,92,246,0.16), transparent 42%),
                radial-gradient(circle at 90% 10%, rgba(34,211,238,0.10), transparent 38%),
                var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    line-height: 1.5;
    padding: 32px 20px 56px;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; }}
  header {{
    border: 1px solid var(--border);
    background: linear-gradient(135deg, rgba(13,17,32,0.96), rgba(18,23,43,0.92));
    border-radius: 16px;
    padding: 28px;
    margin-bottom: 24px;
  }}
  .eyebrow {{
    font-size: 12px;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--cyan);
    font-weight: 600;
  }}
  h1 {{ margin: 8px 0 10px; font-size: 28px; letter-spacing: -0.02em; }}
  h2 {{ margin: 0 0 12px; font-size: 18px; color: #E2E8F0; border-bottom: 1px solid rgba(148,163,184,0.18); padding-bottom: 8px; }}
  h3 {{ margin: 16px 0 8px; font-size: 14px; color: var(--cyan); text-transform: uppercase; letter-spacing: 0.08em; }}
  .meta {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); margin-top: 12px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .pill {{
    display: inline-block;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
  }}
  .badge-ok {{ background: rgba(52,211,153,0.15); color: var(--ok); border: 1px solid rgba(52,211,153,0.45); }}
  .badge-warn {{ background: rgba(251,191,36,0.15); color: var(--warn); border: 1px solid rgba(251,191,36,0.45); }}
  .badge-amethyst {{ background: rgba(139,92,246,0.18); color: #C4B5FD; border: 1px solid rgba(139,92,246,0.45); }}
  .grid-kpi {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 14px; margin-bottom: 24px; }}
  .kpi {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
  }}
  .kpi .label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }}
  .kpi .value {{ font-size: 26px; font-weight: 700; margin-top: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #FFFFFF; }}
  .kpi .sub {{ font-size: 11px; color: var(--cyan); margin-top: 2px; }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 22px;
    margin-bottom: 20px;
  }}
  .two-col {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 20px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid rgba(148,163,184,0.12); text-align: left; }}
  th {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }}
  td.num, th.num {{ text-align: right; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .chart-svg {{ width: 100%; height: auto; margin: 6px 0; }}
  .progress {{ height: 10px; background: #1A2036; border-radius: 999px; overflow: hidden; margin: 6px 0 4px; }}
  .progress > span {{ display: block; height: 100%; background: linear-gradient(90deg, var(--amethyst), var(--cyan)); }}
  .code {{
    background: #080B14;
    border: 1px solid rgba(34,211,238,0.25);
    border-radius: 8px;
    padding: 12px 14px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px;
    color: #E2E8F0;
    overflow-x: auto;
    word-break: break-all;
  }}
  .muted {{ color: var(--muted); font-size: 12px; }}
  ul {{ margin: 8px 0; padding-left: 20px; }}
  li {{ margin-bottom: 4px; font-size: 13px; color: #CBD5E1; }}
  footer {{ text-align: center; font-size: 12px; color: var(--muted); margin-top: 28px; }}
  @media print {{
    body {{ background: #FFFFFF; color: #0F172A; padding: 12px; }}
    header, .kpi, .card {{ background: #FFFFFF; border: 1px solid #CBD5E1; break-inside: avoid; }}
    h1, h2, .kpi .value, td, th, li {{ color: #0F172A; }}
    .eyebrow, .kpi .sub, h3 {{ color: #4C1D95; }}
    .muted {{ color: #475569; }}
    .code {{ background: #F8FAFC; color: #0F172A; border: 1px solid #CBD5E1; }}
    svg text {{ fill: #0F172A; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="eyebrow">Metaventions AI | BoundaryCore mlock-lease v{html.escape(str(report.get("version", AUDITOR_VERSION)))} | Shadow Trace Audit</div>
    <h1>Executive Runtime Reliability &amp; Token-Drift Audit</h1>
    <p class="muted" style="margin:0;">Read-only empirical analysis over privacy-filtered agent execution traces. Signed offline with Ed25519 + RFC 8785 JCS. Zero external CDN dependencies.</p>
    <div class="meta">
      <span>AUDIT: {audit_id}</span>
      <span>UTC: {gen_at}</span>
      <span>KEY: {key_id}</span>
      <span>PQC SLOT: {pqc_alg} (reserved)</span>
      <span class="pill badge-amethyst">Ed25519 Signed</span>
    </div>
    <div class="code" style="margin-top:12px;">content_sha256: {sha}</div>
  </header>

  <section class="grid-kpi">
    <div class="kpi">
      <div class="label">Events Scanned</div>
      <div class="value">{int(ts_sum.get("total_lines_scanned", 0)):,}</div>
      <div class="sub">{int(ts_sum.get("denied_dropped", 0)):,} denied dropped</div>
    </div>
    <div class="kpi">
      <div class="label">Events Kept</div>
      <div class="value">{int(ts_sum.get("events_kept", 0)):,}</div>
      <div class="sub">{int(ts_sum.get("sessions_audited", 0)):,} sessions audited</div>
    </div>
    <div class="kpi">
      <div class="label">SIGTHRASH v2 Alerts</div>
      <div class="value">{int(st.get("alerts_total", 0)):,}</div>
      <div class="sub">{int(esc.get("HALT_3", 0)):,} HALT_3 loops | {int(st.get("sessions_affected", 0)):,} sessions</div>
    </div>
    <div class="kpi">
      <div class="label">Recoverable Calls</div>
      <div class="value">{int(st.get("recoverable_tool_calls", 0)):,}</div>
      <div class="sub">{token_label}</div>
    </div>
    <div class="kpi">
      <div class="label">KEEL Offload Signals</div>
      <div class="value">{int(keel.get("total_candidate_signals", 0)):,}</div>
      <div class="sub">{offload_tok_label}</div>
    </div>
    <div class="kpi">
      <div class="label">Paired Oracle N</div>
      <div class="value">{int(pr.get("n_paired", 0)):,}</div>
      <div class="sub">q = {float(pr.get("base_rate_q", 0.0)):.4f} fail rate</div>
    </div>
  </section>

  <section class="card">
    <h2>1. Privacy, Isolation &amp; Trace Scope</h2>
    <div class="two-col">
      <div>
        <ul>
          <li><strong>Redaction mode:</strong> {"ON (hashed session IDs &amp; repo-relative path hashes; zero raw host paths or emails emitted)" if priv.get("redacted") else "OFF"}</li>
          <li><strong>Allowed repos filter:</strong> {html.escape(", ".join(priv.get("allow_repos", [])) or "all")}</li>
          <li><strong>Deny policy:</strong> {int(priv.get("deny_keywords_count", 0))} terms dropped before parsing (policy SHA-256: <code>{html.escape(str(priv.get("deny_policy_sha256", ""))[:16])}</code>; terms not echoed)</li>
          <li><strong>Secret prefix filter:</strong> {"enabled" if priv.get("secret_prefix_filter") else "disabled"}</li>
          <li><strong>Trace window (UTC):</strong> {html.escape(str(date_range.get("first") or "n/a"))} to {html.escape(str(date_range.get("last") or "n/a"))}</li>
          <li><strong>Input formats:</strong> {html.escape(json.dumps(ts_sum.get("input_formats", {})))}</li>
        </ul>
      </div>
      <div>
        <h3>Events by Repository</h3>
        <table>
          <thead><tr><th>Repo</th><th class="num">Events</th></tr></thead>
          <tbody>{repo_rows}</tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="card">
    <h2>2. Detector 1: SIGTHRASH v2 Shadow Replay</h2>
    <div class="two-col">
      <div>
        {st_chart}
        <p class="muted">Structural loops: <strong>{int(st.get("structural_loop_alerts", 0)):,}</strong> | Stall-budget alerts: <strong>{int(st.get("stall_budget_alerts", 0)):,}</strong> | Worst revisit streak: <strong>{int(st.get("worst_revisit_streak", 0))}</strong> | Sessions affected: <strong>{int(st.get("sessions_affected", 0)):,} ({float(st.get("sessions_affected_pct", 0.0)):.2f}%)</strong> | Token source: <code>{html.escape(str(st.get("token_source", "")))}</code></p>
      </div>
      <div>
        <h3>Top Thrashing Tool Classes</h3>
        <table>
          <thead><tr><th>Tool Class</th><th class="num">HALT/Revisit 3+</th></tr></thead>
          <tbody>{thrash_rows}</tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="card">
    <h2>3. Detector 2: KEEL-Style Deterministic Offload Analyzer</h2>
    <div class="two-col">
      <div>
        {keel_chart}
        <p class="muted">Consecutive identical read/glob/grep: <strong>{int(keel.get("consecutive_identical_read_glob_grep", 0)):,}</strong> | Shell bursts (3+ consecutive): <strong>{int(keel.get("consecutive_bash_burst_calls", 0)):,}</strong> | Offload token total: <strong>{offload_tok_label}</strong></p>
      </div>
      <div>
        <h3>Top Observed Tools (Kept Corpus)</h3>
        <table>
          <thead><tr><th>Tool</th><th class="num">Calls</th></tr></thead>
          <tbody>{tool_rows}</tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="card">
    <h2>4. Detector 3: Long-Session MLOCK Compaction-Drift Exposure</h2>
    <div class="two-col">
      <div>{drift_chart}</div>
      <div>
        <table>
          <thead><tr><th>Metric</th><th class="num">Value</th></tr></thead>
          <tbody>
            <tr><td>Sessions audited</td><td class="num">{int(drift.get("sessions_total", 0)):,}</td></tr>
            <tr><td>Median / p90 / p95 / max calls</td><td class="num">{dist.get("median", 0)} / {dist.get("p90", 0)} / {dist.get("p95", 0)} / {dist.get("max", 0)}</td></tr>
            <tr><td>Total unedited file re-reads</td><td class="num">{int(drift.get("total_unedited_rereads", 0)):,}</td></tr>
            <tr><td>Post-gap (&gt;= {int(drift.get("compaction_gap_threshold_calls", 10))} calls) re-reads</td><td class="num">{int(drift.get("post_gap_unedited_rereads", 0)):,}</td></tr>
            <tr><td>Distinct re-read files</td><td class="num">{int(drift.get("distinct_reread_files", 0)):,}</td></tr>
            <tr><td>Worst gap between identical reads</td><td class="num">{int(drift.get("worst_reread_gap_calls", 0)):,} calls</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <section class="card">
    <h2>5. Detector 4: External-Oracle Paired Receipts &amp; Update 3 Gates</h2>
    <div class="two-col">
      <div>
        <table>
          <thead><tr><th>Metric</th><th class="num">Value</th></tr></thead>
          <tbody>
            <tr><td>Total Edit / Write calls</td><td class="num">{int(pr.get("n_total_edits_writes", 0)):,}</td></tr>
            <tr><td>Paired (Receipt_0, Receipt_1) N</td><td class="num">{int(pr.get("n_paired", 0)):,}</td></tr>
            <tr><td>Pass / Fail outcomes</td><td class="num">{int(pr.get("pass_count", 0)):,} / {int(pr.get("fail_count", 0)):,}</td></tr>
            <tr><td>Fail base rate q</td><td class="num">{float(pr.get("base_rate_q", 0.0)):.6f}</td></tr>
            <tr><td>Wilson 95% CI</td><td class="num">[{float(ci95.get("lower", 0.0)):.6f}, {float(ci95.get("upper", 0.0)):.6f}]</td></tr>
            <tr><td>is_circular_self_label</td><td class="num">false</td></tr>
            <tr><td>All-pairs Merkle root</td><td class="num"><code>{html.escape(str(pr.get("all_pairs_merkle_root", ""))[:16])}...</code></td></tr>
          </tbody>
        </table>
      </div>
      <div>
        <h3>Update 3 Gate Readiness</h3>
        <div>Internal Pilot (N &gt;= {int(gates.get("pilot_min_n", 500))}): <span class="pill {pilot_cls}">{pilot_badge}</span> ({pilot_pct:.1f}%)</div>
        <div class="progress"><span style="width:{pilot_pct:.1f}%"></span></div>
        <div style="margin-top:10px;">Public Claim (N &gt;= {int(gates.get("public_min_n", 1000))}): <span class="pill {public_cls}">{public_badge}</span> ({public_pct:.1f}%)</div>
        <div class="progress"><span style="width:{public_pct:.1f}%"></span></div>
        <p class="muted" style="margin-top:10px;">Base-rate band [0.05, 0.95]: <strong>{band_ok}</strong>. Gate status reflects raw empirical observations without threshold adjustment.</p>
      </div>
    </div>
    <h3>Paired Outcomes by Repository</h3>
    <table>
      <thead><tr><th>Repo</th><th class="num">Paired N</th><th class="num">Pass</th><th class="num">Fail</th><th class="num">Fail Rate</th></tr></thead>
      <tbody>{paired_repo_rows}</tbody>
    </table>
  </section>

  <section class="card">
    <h2>6. Epistemic Scope, Non-Leakage &amp; Offline Verification</h2>
    <ul>
      <li><code>proves_byte_commitment_only</code>: <strong>{str(scope.get("proves_byte_commitment_only", True)).lower()}</strong></li>
      <li><code>proves_factual_truth</code>: <strong>{str(scope.get("proves_factual_truth", False)).lower()}</strong></li>
      <li><code>proves_no_data_exfiltration</code>: <strong>{str(scope.get("proves_no_data_exfiltration", False)).lower()}</strong></li>
      <li><strong>Token accounting:</strong> {html.escape(str(scope.get("token_accounting_disclosure", "")))}</li>
      <li><strong>Pairing disclosure:</strong> {html.escape(str(scope.get("pairing_disclosure", "")))}</li>
    </ul>
    <h3>Verify Offline (Zero Dependencies)</h3>
    <div class="code">mlock verify live_audit_report.json</div>
  </section>

  <footer>Metaventions AI | BoundaryCore mlock-lease v{html.escape(str(report.get("version", AUDITOR_VERSION)))} | Pure Python 3.10+ stdlib | Print or export as PDF via browser print dialog.</footer>
</div>
</body>
</html>
"""


def run_audit(
    inputs: Sequence[str | Path],
    *,
    allow_repos: Sequence[str] | None = None,
    deny_keywords: Sequence[str] | None = None,
    deny_file: str | Path | None = None,
    redact: bool = True,
    seed32: bytes | None = None,
    key_id: str = "mlock-audit-ed25519",
    sample_limit: int = 10,
    out_json: str | Path | None = None,
    out_html: str | Path | None = None,
    out_pairs: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Run privacy-filtered read-only audit across JSONL trace files."""
    if not inputs:
        raise ValueError("At least one input JSONL path is required")

    norm_allow = _normalize_filter_terms(allow_repos)
    env_deny = os.environ.get("MLOCK_DENY_KEYWORDS", "")
    extra_deny: list[str] = []
    if deny_keywords:
        extra_deny.extend(deny_keywords)
    if env_deny:
        extra_deny.append(env_deny)
    extra_deny.extend(_load_deny_file(deny_file))
    combined_deny = _normalize_filter_terms((*DEFAULT_DENY_KEYWORDS, *extra_deny))
    deny_policy_sha = sha256_canonical(list(combined_deny))

    if seed32 is None:
        seed32, pub32 = generate_ed25519_keypair()
    else:
        pub32 = ed25519_public_from_seed(seed32)
    pub_b64 = b64_encode(pub32)

    total_lines = 0
    denied_dropped = 0
    secret_dropped = 0
    not_allowed_dropped = 0
    malformed_dropped = 0
    no_event_lines = 0
    events_kept = 0
    repo_counts: Counter[str] = Counter()
    tool_counts: Counter[str] = Counter()
    format_counts: Counter[str] = Counter()
    sessions: dict[str, list[NormalizedTraceEvent]] = defaultdict(list)
    first_ts: tuple[float, str] | None = None
    last_ts: tuple[float, str] | None = None
    order_seq = 0

    for raw_input in inputs:
        path = Path(raw_input)
        default_sid = f"file_{_short_hash(path.name, 8)}"
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                total_lines += 1
                low = stripped.lower()
                if any(term in low for term in combined_deny):
                    denied_dropped += 1
                    continue
                if _SECRET_TOKEN_RE.search(stripped):
                    secret_dropped += 1
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    malformed_dropped += 1
                    continue
                if not isinstance(obj, Mapping):
                    malformed_dropped += 1
                    continue
                if not _record_matches_allow_repos(obj, low, norm_allow):
                    not_allowed_dropped += 1
                    continue
                extracted = _extract_events_from_record(
                    obj,
                    order_start=order_seq,
                    allow_repos=norm_allow,
                    redact=redact,
                    default_sid=default_sid,
                )
                if not extracted:
                    no_event_lines += 1
                    continue
                order_seq += len(extracted)
                for ev in extracted:
                    events_kept += 1
                    sessions[ev.session_id].append(ev)
                    repo_counts[ev.repo_label] += 1
                    tool_counts[ev.tool_name] += 1
                    format_counts[ev.source_format] += 1
                    if ev.ts_epoch is not None and ev.ts_iso is not None:
                        if first_ts is None or ev.ts_epoch < first_ts[0]:
                            first_ts = (ev.ts_epoch, ev.ts_iso)
                        if last_ts is None or ev.ts_epoch > last_ts[0]:
                            last_ts = (ev.ts_epoch, ev.ts_iso)

    audit_id = f"audit-{_short_hash(f'{total_lines}:{events_kept}:{deny_policy_sha}', 12)}"
    detectors, paired_summary_raw = _analyze_sessions(
        sessions,
        seed32=seed32,
        key_id=key_id,
        audit_id=audit_id,
        sample_limit=sample_limit,
    )

    st = detectors["sigthrash_v2"]
    report_raw: dict[str, Any] = {
        "schema": AUDIT_REPORT_SCHEMA_VERSION,
        "version": AUDITOR_VERSION,
        "audit_id": audit_id,
        "generated_at_utc": utc_now_iso(),
        "pqc_reserved_alg": PQC_RESERVED_ALG,
        "privacy_posture": {
            "redacted": bool(redact),
            "allow_repos": list(norm_allow),
            "deny_keywords_count": len(combined_deny),
            "deny_policy_sha256": deny_policy_sha,
            "secret_prefix_filter": True,
            "secret_lines_dropped": secret_dropped,
            "raw_deny_terms_echoed": False,
            "raw_host_paths_emitted": not redact,
        },
        "trace_summary": {
            "files_count": len(inputs),
            "input_formats": dict(format_counts.most_common()),
            "total_lines_scanned": total_lines,
            "denied_dropped": denied_dropped + secret_dropped,
            "not_allowed_dropped": not_allowed_dropped,
            "malformed_dropped": malformed_dropped,
            "no_event_lines": no_event_lines,
            "events_kept": events_kept,
            "sessions_audited": len(sessions),
            "repo_counts": dict(repo_counts.most_common()),
            "top_tools": [{"tool": k, "count": v} for k, v in tool_counts.most_common(15)],
            "date_range_utc": {
                "first": first_ts[1] if first_ts is not None else None,
                "last": last_ts[1] if last_ts is not None else None,
            },
        },
        "detectors": detectors,
        "scope_and_non_leakage": {
            "proves_byte_commitment_only": True,
            "proves_factual_truth": False,
            "proves_no_data_exfiltration": False,
            "external_outcome_confirmed": detectors["paired_receipts"]["n_paired"] > 0,
            "raw_secrets_excluded": True,
            "raw_paths_excluded": bool(redact),
            "token_accounting_disclosure": (
                f"token_source={st['token_source']}. Measured tokens come strictly from trace fields "
                "(input_tokens, output_tokens, cache_read_tokens). When absent, deterministic per-class "
                "call-to-token estimates are reported separately and flagged with *_is_estimate=true."
            ),
            "pairing_disclosure": (
                "Edit/Write -> next Exec pairs use external execution outcomes (success/exit_code/error_marker) "
                "with is_circular_self_label=false. When raw Bash command text is unavailable, outcome reflects "
                "the subsequent shell execution in the same session rather than an isolated pytest-only run."
            ),
        },
    }

    signed_report = _sign_document(report_raw, seed32, pub_b64, key_id)
    signed_pairs = _sign_document(paired_summary_raw, seed32, pub_b64, key_id)
    html_text = render_audit_html(signed_report)

    if out_json is not None:
        p_json = Path(out_json)
        p_json.parent.mkdir(parents=True, exist_ok=True)
        p_json.write_text(json.dumps(signed_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if out_html is not None:
        p_html = Path(out_html)
        p_html.parent.mkdir(parents=True, exist_ok=True)
        p_html.write_text(html_text, encoding="utf-8")
    if out_pairs is not None:
        p_pairs = Path(out_pairs)
        p_pairs.parent.mkdir(parents=True, exist_ok=True)
        p_pairs.write_text(json.dumps(signed_pairs, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return signed_report, signed_pairs, html_text
