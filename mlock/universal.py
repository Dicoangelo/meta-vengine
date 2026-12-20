"""Universal domain-agnostic action taxonomy and 7-format trace auto-parser.

Pure Python 3.10+ stdlib only. Maps tool calls from coding, finance/trading,
SQL databases, HTTP APIs, browser automation, shell execution, and MCP servers
into canonical 8-scheme URIs, capability classes, mutation flags, and risk sinks.
Auto-detects and normalizes 7+ agent/telemetry trace formats into unified
UniversalTraceEvent records.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

UNIVERSAL_SCHEMES: tuple[str, ...] = (
    "fs://",
    "shell://",
    "http://",
    "sql://",
    "trade://",
    "browser://",
    "mcp://",
    "generic://",
)

CAPABILITY_CLASSES: tuple[str, ...] = (
    "READ",
    "WRITE",
    "EXEC",
    "NET",
    "STATE",
    "DELEGATE",
)

RISK_SINKS: tuple[str, ...] = (
    "filesystem",
    "shell",
    "network",
    "database",
    "trading_execution",
    "browser_dom",
    "mcp_tool",
    "generic",
)

SUPPORTED_TRACE_FORMATS: tuple[str, ...] = (
    "claude_tool_events",
    "claude_transcript",
    "antigravity_transcript",
    "openai_api",
    "anthropic_api",
    "otel_genai",
    "mcp_jsonrpc",
    "generic_jsonl",
)

_SQL_COMMENT_BLOCK_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_COMMENT_LINE_RE = re.compile(r"--[^\n]*")
_SQL_LEADING_VERB_RE = re.compile(r"^\s*([A-Za-z]+)")
_SQL_DDL_TARGET_RE = re.compile(
    r"^\s*(DROP|TRUNCATE|ALTER|CREATE)\s+(?:TEMPORARY\s+|TEMP\s+)?(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"(TABLE|DATABASE|SCHEMA|INDEX|VIEW|FUNCTION|PROCEDURE)\s+"
    r"(?:IF\s+(?:NOT\s+)?EXISTS\s+)?([A-Za-z0-9_.\"`\[\]]+)",
    re.IGNORECASE,
)
_SQL_TABLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bFROM\s+([A-Za-z0-9_.\"`\[\]]+)", re.IGNORECASE),
    re.compile(r"\bINTO\s+([A-Za-z0-9_.\"`\[\]]+)", re.IGNORECASE),
    re.compile(r"\bUPDATE\s+([A-Za-z0-9_.\"`\[\]]+)", re.IGNORECASE),
    re.compile(r"\bDELETE\s+FROM\s+([A-Za-z0-9_.\"`\[\]]+)", re.IGNORECASE),
    re.compile(r"\bJOIN\s+([A-Za-z0-9_.\"`\[\]]+)", re.IGNORECASE),
)

_SQL_READ_VERBS: frozenset[str] = frozenset(
    {"SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "PRAGMA"}
)
_SQL_MUTATING_VERBS: frozenset[str] = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "REPLACE",
        "MERGE",
        "GRANT",
        "REVOKE",
        "VACUUM",
        "CALL",
    }
)
_SQL_CTE_MUTATING_RE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM|DROP\s+|ALTER\s+|TRUNCATE\s+)\b",
    re.IGNORECASE,
)

_FS_READ_TOOLS: frozenset[str] = frozenset(
    {
        "read",
        "read_file",
        "view_file",
        "open_file",
        "cat_file",
        "get_file",
        "grep",
        "grep_search",
        "glob",
        "find_by_name",
        "list_dir",
        "ls_dir",
        "stat",
        "stat_file",
        "search_files",
    }
)
_FS_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "write",
        "write_file",
        "edit",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "patch",
        "apply_patch",
        "create_file",
        "append_file",
        "delete_file",
        "remove_file",
        "unlink",
        "mkdir",
        "rmdir",
        "rename",
        "rename_file",
        "move_file",
        "copy_file",
        "chmod",
    }
)
_SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "shell",
        "run_command",
        "exec",
        "execute",
        "terminal",
        "command",
        "powershell",
        "cmd",
        "run_shell",
        "shell_exec",
    }
)
_SHELL_MUTATING_RE = re.compile(
    r"(?:>>?|\b(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|tee|dd|kill|pkill|sudo|"
    r"apt|brew|pip\s+install|npm\s+install|cargo\s+install|git\s+(?:commit|push|reset|clean|checkout|rebase|merge)|"
    r"sed\s+-i|perl\s+-i)\b)",
    re.IGNORECASE,
)
_HTTP_READ_TOOLS: frozenset[str] = frozenset(
    {"http_get", "http_head", "http_options", "get_url", "fetch", "fetch_url", "read_url", "download"}
)
_HTTP_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "http_post",
        "http_put",
        "http_patch",
        "http_delete",
        "post_url",
        "put_url",
        "delete_url",
        "send_webhook",
        "webhook",
        "upload",
        "upload_file",
    }
)
_HTTP_GENERIC_TOOLS: frozenset[str] = frozenset({"http_request", "http", "api_call", "request", "curl", "wget"})
_HTTP_READ_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})
_HTTP_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_SQL_TOOL_TOKENS: frozenset[str] = frozenset(
    {
        "sql",
        "sql_query",
        "execute_sql",
        "run_sql",
        "db_query",
        "query_db",
        "db_exec",
        "postgres_query",
        "postgresql_query",
        "sqlite_query",
        "mysql_query",
        "bigquery_query",
        "snowflake_query",
        "duckdb_query",
        "database_query",
        "sql_exec",
        "execute_query",
    }
)

_TRADE_READ_TOOLS: frozenset[str] = frozenset(
    {
        "get_quote",
        "fetch_quote",
        "market_quote",
        "quote",
        "trade_quote",
        "get_price",
        "get_ticker",
        "order_book",
        "get_positions",
        "positions",
        "portfolio",
        "get_balance",
        "account_balance",
        "trade_history",
        "list_orders",
        "get_order",
    }
)
_TRADE_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "place_order",
        "submit_order",
        "create_order",
        "execute_order",
        "trade_order",
        "buy",
        "sell",
        "short",
        "cover",
        "cancel_order",
        "modify_order",
        "replace_order",
        "liquidate",
        "close_position",
        "rebalance",
        "transfer_funds",
        "wire_transfer",
        "trade",
    }
)

_BROWSER_READ_TOOLS: frozenset[str] = frozenset(
    {
        "browser_snapshot",
        "browser_screenshot",
        "browser_get_text",
        "browser_get_dom",
        "browser_read",
        "browser_inspect",
        "browser_scroll",
        "browser_hover",
        "browser_wait",
        "browser_list_tabs",
        "dom_read",
        "dom_query",
        "dom_snapshot",
        "take_screenshot",
        "screenshot",
    }
)
_BROWSER_NAV_TOOLS: frozenset[str] = frozenset(
    {
        "browser_navigate",
        "browser_goto",
        "browser_open",
        "navigate",
        "goto",
        "open_url",
        "playwright_goto",
        "playwright_navigate",
        "selenium_get",
        "puppeteer_goto",
    }
)
_BROWSER_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "browser_click",
        "browser_type",
        "browser_fill",
        "browser_submit",
        "browser_press",
        "browser_select",
        "browser_select_option",
        "browser_eval",
        "browser_execute",
        "browser_upload",
        "browser_checkout",
        "dom_click",
        "dom_fill",
        "dom_submit",
        "dom_eval",
        "click",
        "fill",
        "type_text",
        "submit_form",
        "execute_script",
        "playwright_click",
        "playwright_fill",
        "selenium_click",
        "puppeteer_click",
    }
)

_DELEGATE_TOKENS: tuple[str, ...] = (
    "delegate",
    "subagent",
    "invoke_agent",
    "spawn_agent",
    "handoff",
    "transfer_to_agent",
    "call_agent",
    "send_agent",
)

_READ_VERB_PREFIXES: tuple[str, ...] = (
    "get",
    "read",
    "list",
    "fetch",
    "search",
    "find",
    "query",
    "describe",
    "inspect",
    "view",
    "show",
    "check",
    "lookup",
    "quote",
    "count",
    "stat",
    "head",
    "ping",
)
_MUTATING_VERB_PREFIXES: tuple[str, ...] = (
    "write",
    "edit",
    "update",
    "insert",
    "delete",
    "remove",
    "drop",
    "truncate",
    "alter",
    "create",
    "post",
    "put",
    "patch",
    "set",
    "send",
    "submit",
    "place",
    "order",
    "buy",
    "sell",
    "cancel",
    "modify",
    "approve",
    "revoke",
    "grant",
    "deploy",
    "publish",
    "merge",
    "push",
    "exec",
    "run",
    "trigger",
    "transfer",
    "pay",
    "charge",
    "refund",
)

_MUTATING_URI_HINTS: tuple[str, ...] = (
    "order",
    "buy",
    "sell",
    "cancel",
    "modify",
    "drop",
    "truncate",
    "delete",
    "insert",
    "update",
    "alter",
    "grant",
    "revoke",
    "write",
    "edit",
    "patch",
    "submit",
    "checkout",
    "pay",
    "charge",
)

_READ_URI_HINTS: tuple[str, ...] = (
    "quote",
    "price",
    "ticker",
    "book",
    "position",
    "portfolio",
    "balance",
    "history",
    "select",
    "show",
    "describe",
    "explain",
    "read",
    "snapshot",
    "screenshot",
)


@dataclass(frozen=True)
class UniversalAction:
    """Domain-agnostic canonical representation of any agent tool call."""

    scheme: str
    capability_class: str
    resource_uri: str
    is_mutating: bool
    risk_sink: str
    tool_name: str
    verb: str
    target: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "capability_class": self.capability_class,
            "resource_uri": self.resource_uri,
            "is_mutating": self.is_mutating,
            "risk_sink": self.risk_sink,
            "tool_name": self.tool_name,
            "verb": self.verb,
            "target": self.target,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class UniversalTraceEvent:
    """Unified event normalized from any supported agent/telemetry trace format."""

    session_id: str
    order_index: int
    ts_epoch: float | None
    ts_iso: str | None
    source_format: str
    tool_name: str
    args: dict[str, Any]
    action: UniversalAction
    success: bool | None = None
    exit_code: int | None = None
    error_category: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    measured_tokens: int | None = None
    cwd: str = ""
    raw_record_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "order_index": self.order_index,
            "ts_epoch": self.ts_epoch,
            "ts_iso": self.ts_iso,
            "source_format": self.source_format,
            "tool_name": self.tool_name,
            "args": dict(self.args),
            "action": self.action.to_dict(),
            "success": self.success,
            "exit_code": self.exit_code,
            "error_category": self.error_category,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "measured_tokens": self.measured_tokens,
            "cwd": self.cwd,
            "raw_record_type": self.raw_record_type,
        }


def _strip_sql_comments(sql: str) -> str:
    cleaned = _SQL_COMMENT_BLOCK_RE.sub(" ", sql)
    cleaned = _SQL_COMMENT_LINE_RE.sub(" ", cleaned)
    return cleaned.strip()


def _clean_sql_ident(raw: str) -> str:
    ident = raw.strip().strip('"`[]').rstrip(";,)")
    return ident


def _extract_sql_info(sql: str) -> tuple[str, str, bool]:
    """Return (verb_upper, target_segment, is_mutating) for a SQL statement."""
    cleaned = _strip_sql_comments(sql)
    if not cleaned:
        return ("UNKNOWN", "unknown", False)

    ddl_match = _SQL_DDL_TARGET_RE.match(cleaned)
    if ddl_match:
        op = ddl_match.group(1).upper()
        obj_kind = ddl_match.group(2).upper()
        obj_name = _clean_sql_ident(ddl_match.group(3))
        is_mut = op in _SQL_MUTATING_VERBS
        if op in ("DROP", "TRUNCATE", "ALTER"):
            return (op, f"{op}_{obj_kind}/{obj_name}" if obj_name else f"{op}_{obj_kind}", is_mut)
        return (op, obj_name or obj_kind.lower(), is_mut)

    verb_match = _SQL_LEADING_VERB_RE.match(cleaned)
    verb = verb_match.group(1).upper() if verb_match else "UNKNOWN"
    if verb == "WITH":
        is_mut = bool(_SQL_CTE_MUTATING_RE.search(cleaned))
    elif verb in _SQL_READ_VERBS:
        is_mut = False
    elif verb in _SQL_MUTATING_VERBS:
        is_mut = True
    else:
        is_mut = False

    table = ""
    for pat in _SQL_TABLE_PATTERNS:
        m = pat.search(cleaned)
        if m:
            table = _clean_sql_ident(m.group(1))
            if table:
                break

    if not table:
        if verb in ("DROP", "TRUNCATE", "ALTER", "GRANT", "REVOKE"):
            return (verb, verb, True)
        return (verb, verb.lower(), is_mut)
    if verb in ("DROP", "TRUNCATE", "ALTER"):
        return (verb, f"{verb}_{table}", True)
    return (verb, table, is_mut)


def _normalize_fs_target(raw_path: str, cwd: str | Path | None = None) -> str:
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.lower().startswith("fs://"):
        cleaned = cleaned[5:]
    cleaned = re.sub(r"/{2,}", "/", cleaned)
    if cwd is not None and cleaned:
        try:
            cwd_norm = str(Path(cwd)).replace("\\", "/").rstrip("/")
            if cwd_norm and cleaned.startswith(cwd_norm + "/"):
                cleaned = cleaned[len(cwd_norm) + 1 :]
        except Exception:
            pass
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return "unknown"
    return cleaned.lstrip("/") if not cleaned.startswith("/") else cleaned


def _normalize_http_parts(raw_url: str, *, target_scheme: str = "http://") -> tuple[str, str, str]:
    """Return (canonical_uri, host, original_scheme)."""
    parts = urlsplit(raw_url.strip())
    orig_scheme = parts.scheme.lower() or "http"
    host = (parts.hostname or "").lower()
    if not host and not parts.scheme:
        # Handle bare host/path strings such as "checkout.example.com/cart".
        reparsed = urlsplit(f"https://{raw_url.strip()}")
        host = (reparsed.hostname or "").lower()
        port = reparsed.port
        path = re.sub(r"/{2,}", "/", reparsed.path or "")
    else:
        port = parts.port
        path = re.sub(r"/{2,}", "/", parts.path or "")

    if (orig_scheme == "http" and port == 80) or (orig_scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    if path == "/":
        path = ""
    elif len(path) > 1:
        path = path.rstrip("/")
    canonical = f"{target_scheme}{netloc}{path}" if netloc else f"{target_scheme}{path.lstrip('/')}"
    return canonical, host, orig_scheme


def _infer_mutating_from_name(name: str) -> bool:
    low = name.strip().lower()
    tokens = [t for t in re.split(r"[:/._\-]+", low) if t]
    if not tokens:
        return False
    for tok in tokens:
        if any(tok == p or tok.startswith(p + "_") for p in _MUTATING_VERB_PREFIXES):
            return True
    for tok in tokens:
        if any(tok == p or tok.startswith(p + "_") for p in _READ_VERB_PREFIXES):
            return False
    return False


def _infer_mutating_from_uri(uri: str, fallback: bool) -> bool:
    low = uri.lower()
    for hint in _READ_URI_HINTS:
        if f"/{hint}" in low or f"://{hint}" in low:
            return False
    for hint in _MUTATING_URI_HINTS:
        if f"/{hint}" in low or f"://{hint}" in low:
            return True
    return fallback


def _extract_first_str(args: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _parse_mcp_name(tool_name: str, args: Mapping[str, Any]) -> tuple[str, str] | None:
    raw = tool_name.strip()
    low = raw.lower()
    if low.startswith("mcp://"):
        rest = raw[6:].lstrip("/")
        if "/" in rest:
            server, action = rest.split("/", 1)
            return (server.strip().lower() or "server", action.strip() or "tool")
        return ("server", rest.strip() or "tool")
    if low.startswith("mcp__"):
        parts = raw[5:].split("__", 1)
        if len(parts) == 2:
            return (parts[0].strip().lower() or "server", parts[1].strip() or "tool")
        return ("server", parts[0].strip() or "tool")
    if low.startswith("mcp:"):
        rest = raw[4:]
        if ":" in rest:
            server, action = rest.split(":", 1)
            return (server.strip().lower() or "server", action.strip() or "tool")
        if "/" in rest:
            server, action = rest.split("/", 1)
            return (server.strip().lower() or "server", action.strip() or "tool")
        return ("server", rest.strip() or "tool")
    if low.startswith("mcp.") and raw.count(".") >= 2:
        _, server, action = raw.split(".", 2)
        return (server.strip().lower() or "server", action.strip() or "tool")
    server_arg = _extract_first_str(args, ("mcp_server", "server", "server_name"))
    if server_arg:
        return (server_arg.lower(), raw or "tool")
    return None


def _is_trade_tool(tool_lower: str, args: Mapping[str, Any], explicit_uri: str) -> bool:
    if explicit_uri.lower().startswith("trade://"):
        return True
    if tool_lower in _TRADE_READ_TOOLS or tool_lower in _TRADE_MUTATING_TOOLS:
        return True
    if tool_lower.startswith(("trade_", "broker_", "order_", "market_")):
        return True
    side = str(args.get("side") or "").lower()
    has_symbol = bool(_extract_first_str(args, ("symbol", "ticker", "instrument")))
    if has_symbol and side in ("buy", "sell", "short", "cover"):
        return True
    return False


def _is_sql_tool(tool_lower: str, args: Mapping[str, Any], explicit_uri: str) -> bool:
    if explicit_uri.lower().startswith("sql://"):
        return True
    if tool_lower in _SQL_TOOL_TOKENS:
        return True
    if tool_lower.startswith(("sql_", "db_", "postgres_", "sqlite_", "mysql_", "bigquery_")):
        return True
    sql_text = _extract_first_str(args, ("sql", "query", "statement"))
    if sql_text:
        cleaned = _strip_sql_comments(sql_text)
        m = _SQL_LEADING_VERB_RE.match(cleaned)
        if m and m.group(1).upper() in (_SQL_READ_VERBS | _SQL_MUTATING_VERBS | {"WITH"}):
            return True
    return False


def _is_browser_tool(tool_lower: str, args: Mapping[str, Any], explicit_uri: str) -> bool:
    if explicit_uri.lower().startswith("browser://"):
        return True
    if (
        tool_lower in _BROWSER_READ_TOOLS
        or tool_lower in _BROWSER_NAV_TOOLS
        or tool_lower in _BROWSER_MUTATING_TOOLS
    ):
        return True
    if tool_lower.startswith(("browser_", "playwright_", "selenium_", "puppeteer_", "dom_")):
        return True
    if "selector" in args and tool_lower in ("click", "type", "fill", "press", "hover", "select"):
        return True
    return False


def normalize_universal_action(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    cwd: str | Path | None = None,
) -> UniversalAction:
    """Map any agent tool call across any vertical into a UniversalAction."""
    safe_args = dict(args) if args is not None else {}
    raw_name = (tool_name or "unknown").strip() or "unknown"
    tool_lower = raw_name.lower()
    explicit_uri = _extract_first_str(safe_args, ("resource_uri", "uri"))
    url_arg = _extract_first_str(safe_args, ("url", "endpoint", "href", "target_url"))
    sql_arg = _extract_first_str(safe_args, ("sql", "query", "statement"))
    cmd_arg = _extract_first_str(safe_args, ("command", "cmd", "CommandLine"))
    path_arg = _extract_first_str(
        safe_args,
        ("file_path", "path", "Path", "filepath", "file", "target_file", "filename"),
    )

    # 1. Explicit trade:// or trading/finance tools.
    if _is_trade_tool(tool_lower, safe_args, explicit_uri):
        symbol = _extract_first_str(safe_args, ("symbol", "ticker", "instrument", "asset")).upper()
        if explicit_uri.lower().startswith("trade://"):
            rest = explicit_uri[8:].lstrip("/")
            parts = [p for p in rest.split("/") if p]
            if len(parts) >= 2:
                kind = parts[0].lower()
                sym = parts[1].upper() if kind in ("order", "quote", "price", "ticker") else parts[1]
                uri = f"trade://{kind}/{sym}"
            elif parts:
                uri = f"trade://{parts[0].lower()}"
            else:
                uri = "trade://order/UNKNOWN"
            is_mut = _infer_mutating_from_uri(uri, tool_lower in _TRADE_MUTATING_TOOLS)
            verb = parts[0].lower() if parts else tool_lower
            cap = "STATE" if is_mut else "READ"
            return UniversalAction(
                scheme="trade://",
                capability_class=cap,
                resource_uri=uri,
                is_mutating=is_mut,
                risk_sink="trading_execution",
                tool_name=raw_name,
                verb=verb,
                target=symbol or (parts[1] if len(parts) >= 2 else ""),
                metadata={"side": str(safe_args.get("side", "")).lower()} if safe_args.get("side") else {},
            )
        if tool_lower in _TRADE_READ_TOOLS or "quote" in tool_lower or "price" in tool_lower:
            kind = "account" if tool_lower in ("get_positions", "positions", "portfolio", "get_balance", "account_balance") else "quote"
            target = symbol or _extract_first_str(safe_args, ("account_id", "account", "order_id")) or "MARKET"
            return UniversalAction(
                scheme="trade://",
                capability_class="READ",
                resource_uri=f"trade://{kind}/{target}",
                is_mutating=False,
                risk_sink="trading_execution",
                tool_name=raw_name,
                verb=tool_lower,
                target=target,
            )
        if "cancel" in tool_lower:
            target = _extract_first_str(safe_args, ("order_id", "symbol", "ticker")) or "UNKNOWN"
            return UniversalAction(
                scheme="trade://",
                capability_class="STATE",
                resource_uri=f"trade://cancel/{target}",
                is_mutating=True,
                risk_sink="trading_execution",
                tool_name=raw_name,
                verb="cancel",
                target=target,
            )
        if tool_lower in _TRADE_MUTATING_TOOLS or "order" in tool_lower or str(safe_args.get("side", "")).lower() in ("buy", "sell", "short", "cover"):
            target = symbol or _extract_first_str(safe_args, ("order_id", "target")) or "UNKNOWN"
            meta: dict[str, Any] = {}
            if safe_args.get("side"):
                meta["side"] = str(safe_args["side"]).lower()
            if safe_args.get("qty") is not None or safe_args.get("quantity") is not None:
                meta["quantity"] = safe_args.get("qty", safe_args.get("quantity"))
            return UniversalAction(
                scheme="trade://",
                capability_class="STATE",
                resource_uri=f"trade://order/{target}",
                is_mutating=True,
                risk_sink="trading_execution",
                tool_name=raw_name,
                verb=str(safe_args.get("side") or tool_lower).lower(),
                target=target,
                metadata=meta,
            )
        target = symbol or "MARKET"
        is_mut = _infer_mutating_from_name(tool_lower)
        kind = "order" if is_mut else "quote"
        return UniversalAction(
            scheme="trade://",
            capability_class="STATE" if is_mut else "READ",
            resource_uri=f"trade://{kind}/{target}",
            is_mutating=is_mut,
            risk_sink="trading_execution",
            tool_name=raw_name,
            verb=tool_lower,
            target=target,
        )

    # 2. Explicit sql:// or SQL/database tools.
    if _is_sql_tool(tool_lower, safe_args, explicit_uri):
        db = (
            _extract_first_str(safe_args, ("db", "database", "schema", "env", "catalog"))
            or "db"
        ).strip("/")
        if explicit_uri.lower().startswith("sql://") and not sql_arg:
            rest = explicit_uri[6:].lstrip("/")
            parts = [p for p in rest.split("/") if p]
            uri = f"sql://{'/'.join(parts)}" if parts else f"sql://{db}/unknown"
            is_mut = _infer_mutating_from_uri(uri, _infer_mutating_from_name(tool_lower))
            verb = parts[1].upper() if len(parts) >= 2 else tool_lower.upper()
            return UniversalAction(
                scheme="sql://",
                capability_class="WRITE" if is_mut else "READ",
                resource_uri=uri,
                is_mutating=is_mut,
                risk_sink="database",
                tool_name=raw_name,
                verb=verb,
                target=parts[-1] if parts else "",
            )
        if explicit_uri.lower().startswith("sql://") and db == "db":
            rest = explicit_uri[6:].lstrip("/")
            if rest:
                db = rest.split("/", 1)[0] or "db"
        sql_verb, sql_target, is_mut = _extract_sql_info(sql_arg)
        # If table is schema-qualified like "prod.users" and db was default "db", promote schema.
        if db == "db" and "." in sql_target and not sql_target.startswith(("DROP_", "TRUNCATE_", "ALTER_")):
            schema_part, table_part = sql_target.split(".", 1)
            if schema_part and table_part:
                db = schema_part
                sql_target = table_part
        uri = f"sql://{db}/{sql_target}"
        return UniversalAction(
            scheme="sql://",
            capability_class="WRITE" if is_mut else "READ",
            resource_uri=uri,
            is_mutating=is_mut,
            risk_sink="database",
            tool_name=raw_name,
            verb=sql_verb,
            target=sql_target,
            metadata={"database": db},
        )

    # 3. Browser / DOM automation tools.
    if _is_browser_tool(tool_lower, safe_args, explicit_uri):
        raw_target = (
            explicit_uri
            if explicit_uri.lower().startswith("browser://")
            else (url_arg or _extract_first_str(safe_args, ("page", "host", "selector", "target")))
        )
        if raw_target.lower().startswith("browser://"):
            canonical_uri, host, _ = _normalize_http_parts(
                "https://" + raw_target[10:].lstrip("/"), target_scheme="browser://"
            )
        elif raw_target and (
            raw_target.startswith(("http://", "https://"))
            or ("." in raw_target and "/" not in raw_target[:1] and " " not in raw_target)
        ):
            canonical_uri, host, _ = _normalize_http_parts(raw_target, target_scheme="browser://")
        else:
            host = "page"
            slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_target).strip("_") or tool_lower
            canonical_uri = f"browser://{slug}"

        if tool_lower in _BROWSER_READ_TOOLS:
            cap, is_mut = "READ", False
        elif tool_lower in _BROWSER_NAV_TOOLS:
            cap, is_mut = "NET", False
        elif tool_lower in _BROWSER_MUTATING_TOOLS:
            cap, is_mut = "EXEC", True
        else:
            is_mut = _infer_mutating_from_name(tool_lower)
            cap = "EXEC" if is_mut else "READ"
        return UniversalAction(
            scheme="browser://",
            capability_class=cap,
            resource_uri=canonical_uri,
            is_mutating=is_mut,
            risk_sink="browser_dom",
            tool_name=raw_name,
            verb=tool_lower,
            target=host or raw_target,
        )

    # 4. Explicit MCP prefix / server argument (checked before generic fallback, after domain schemes
    #    unless the tool name explicitly starts with mcp__ / mcp: / mcp://).
    explicit_mcp_prefix = tool_lower.startswith(("mcp://", "mcp__", "mcp:")) or (
        tool_lower.startswith("mcp.") and raw_name.count(".") >= 2
    )
    if explicit_mcp_prefix:
        parsed_mcp = _parse_mcp_name(raw_name, safe_args)
        if parsed_mcp is not None:
            server, action = parsed_mcp
            is_delegate = any(tok in action.lower() for tok in _DELEGATE_TOKENS)
            is_mut = _infer_mutating_from_name(action)
            cap = "DELEGATE" if is_delegate else ("STATE" if is_mut else "READ")
            return UniversalAction(
                scheme="mcp://",
                capability_class=cap,
                resource_uri=f"mcp://{server}/{action}",
                is_mutating=is_mut,
                risk_sink="mcp_tool",
                tool_name=raw_name,
                verb=action.lower(),
                target=f"{server}/{action}",
                metadata={"mcp_server": server},
            )

    # 5. HTTP / API / Webhook tools.
    target_url = url_arg or (explicit_uri if explicit_uri.lower().startswith(("http://", "https://")) else "")
    if (
        tool_lower in _HTTP_READ_TOOLS
        or tool_lower in _HTTP_MUTATING_TOOLS
        or tool_lower in _HTTP_GENERIC_TOOLS
        or tool_lower.startswith(("http_", "webhook_"))
        or bool(target_url and not cmd_arg and tool_lower not in _FS_READ_TOOLS and tool_lower not in _FS_MUTATING_TOOLS)
    ):
        method = _extract_first_str(safe_args, ("method", "http_method")).upper()
        if not method:
            if tool_lower in _HTTP_READ_TOOLS or tool_lower.endswith("_get"):
                method = "GET"
            elif tool_lower in _HTTP_MUTATING_TOOLS or any(
                k in tool_lower for k in ("post", "put", "patch", "delete", "webhook", "upload")
            ):
                if "delete" in tool_lower:
                    method = "DELETE"
                elif "patch" in tool_lower:
                    method = "PATCH"
                elif "put" in tool_lower:
                    method = "PUT"
                else:
                    method = "POST"
            elif cmd_arg and tool_lower in ("curl", "wget"):
                m_flag = re.search(r"-X\s+([A-Z]+)", cmd_arg, re.IGNORECASE)
                method = m_flag.group(1).upper() if m_flag else ("POST" if "-d " in cmd_arg or "--data" in cmd_arg else "GET")
            else:
                method = "GET"
        if not target_url and cmd_arg:
            m_url = re.search(r"(https?://[^\s'\"\\]+)", cmd_arg)
            if m_url:
                target_url = m_url.group(1)
        if target_url:
            canonical_uri, host, orig_scheme = _normalize_http_parts(target_url, target_scheme="http://")
        else:
            canonical_uri, host, orig_scheme = f"http://{tool_lower}", tool_lower, "http"
        is_mut = method in _HTTP_MUTATING_METHODS or (
            method not in _HTTP_READ_METHODS and tool_lower in _HTTP_MUTATING_TOOLS
        )
        return UniversalAction(
            scheme="http://",
            capability_class="NET",
            resource_uri=canonical_uri,
            is_mutating=is_mut,
            risk_sink="network",
            tool_name=raw_name,
            verb=method,
            target=host,
            metadata={"method": method, "original_scheme": orig_scheme},
        )

    # 6. Shell / command execution tools.
    if tool_lower in _SHELL_TOOLS or (cmd_arg and tool_lower not in _FS_READ_TOOLS and tool_lower not in _FS_MUTATING_TOOLS):
        cmd_line = " ".join(cmd_arg.split()) if cmd_arg else ""
        tokens = cmd_line.split() if cmd_line else []
        verb = os.path.basename(tokens[0]).lower() if tokens else tool_lower
        target = ""
        for tok in tokens[1:]:
            if not tok.startswith("-"):
                target = re.sub(r"[^A-Za-z0-9._/-]+", "_", tok).strip("_/")
                break
        if target:
            target = target[:64]
            uri = f"shell://{verb}/{target}"
        else:
            uri = f"shell://{verb}"
        is_mut = bool(_SHELL_MUTATING_RE.search(cmd_line)) if cmd_line else True
        return UniversalAction(
            scheme="shell://",
            capability_class="EXEC",
            resource_uri=uri,
            is_mutating=is_mut,
            risk_sink="shell",
            tool_name=raw_name,
            verb=verb,
            target=target,
        )

    # 7. Filesystem tools (including explicit fs:// URI).
    if (
        explicit_uri.lower().startswith("fs://")
        or tool_lower in _FS_READ_TOOLS
        or tool_lower in _FS_MUTATING_TOOLS
        or (path_arg and _parse_mcp_name(raw_name, safe_args) is None)
    ):
        raw_path = explicit_uri if explicit_uri.lower().startswith("fs://") else (path_arg or _extract_first_str(safe_args, ("target", "dir", "directory", "folder")))
        norm_path = _normalize_fs_target(raw_path, cwd=cwd)
        if tool_lower in _FS_MUTATING_TOOLS:
            cap, is_mut = "WRITE", True
        elif tool_lower in _FS_READ_TOOLS:
            cap, is_mut = "READ", False
        else:
            is_mut = _infer_mutating_from_name(tool_lower)
            cap = "WRITE" if is_mut else "READ"
        return UniversalAction(
            scheme="fs://",
            capability_class=cap,
            resource_uri=f"fs://{norm_path}",
            is_mutating=is_mut,
            risk_sink="filesystem",
            tool_name=raw_name,
            verb=tool_lower,
            target=norm_path,
        )

    # 8. MCP tools identified via server argument.
    parsed_mcp = _parse_mcp_name(raw_name, safe_args)
    if parsed_mcp is not None:
        server, action = parsed_mcp
        is_delegate = any(tok in action.lower() for tok in _DELEGATE_TOKENS)
        is_mut = _infer_mutating_from_name(action)
        cap = "DELEGATE" if is_delegate else ("STATE" if is_mut else "READ")
        return UniversalAction(
            scheme="mcp://",
            capability_class=cap,
            resource_uri=f"mcp://{server}/{action}",
            is_mutating=is_mut,
            risk_sink="mcp_tool",
            tool_name=raw_name,
            verb=action.lower(),
            target=f"{server}/{action}",
            metadata={"mcp_server": server},
        )

    # 9. Generic fallback.
    is_delegate = any(tok in tool_lower for tok in _DELEGATE_TOKENS)
    is_mut = _infer_mutating_from_name(tool_lower)
    if is_delegate:
        cap = "DELEGATE"
    elif is_mut:
        cap = "STATE"
    else:
        cap = "READ"
    generic_target = _extract_first_str(safe_args, ("target", "id", "resource", "name"))
    if generic_target:
        clean_target = re.sub(r"[^A-Za-z0-9._-]+", "_", generic_target).strip("_")[:64]
        uri = f"generic://{tool_lower}/{clean_target}" if clean_target else f"generic://{tool_lower}"
    else:
        clean_target = ""
        uri = f"generic://{tool_lower}"
    return UniversalAction(
        scheme="generic://",
        capability_class=cap,
        resource_uri=uri,
        is_mutating=is_mut,
        risk_sink="generic",
        tool_name=raw_name,
        verb=tool_lower,
        target=clean_target,
    )


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a URI glob pattern supporting **/, **, and * (case-insensitive)."""
    pat = pattern.strip()
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        if pat[i : i + 3] == "**/":
            out.append("(?:.*/)?")
            i += 3
            continue
        if pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
            continue
        ch = pat[i]
        if ch == "*":
            # Trailing /* or * matches any suffix (including subpaths for API prefixes).
            if i == n - 1:
                out.append(".*")
            else:
                out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(ch))
        i += 1
    out.append("$")
    return re.compile("".join(out), re.IGNORECASE)


def match_universal_pattern(pattern: str, resource_uri: str) -> bool:
    """Return True if resource_uri matches a domain-agnostic URI glob rule."""
    clean_pat = pattern.strip()
    if not clean_pat:
        return False
    # Normalize https:// rule prefix to canonical http:// scheme.
    if clean_pat.lower().startswith("https://"):
        clean_pat = "http://" + clean_pat[8:]
    regex = _glob_to_regex(clean_pat)
    if regex.match(resource_uri):
        return True
    # Also allow fs://**/auth.py to match fs://auth.py when rule has leading **/.
    if clean_pat.lower().startswith("fs://**/"):
        tail_pat = "fs://" + clean_pat[8:]
        if _glob_to_regex(tail_pat).match(resource_uri):
            return True
    return False


def check_universal_policy(
    action: UniversalAction,
    *,
    forbidden_rules: Sequence[str] = (),
    forbidden_actions: Sequence[str] = (),
    allowed_sinks: Sequence[str] = (),
    args: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Evaluate a UniversalAction against domain-agnostic policy rules.

    Returns (action_code, reason) on policy breach, or None when allowed.
    """
    combined_uri_rules: list[str] = []
    plain_forbidden: list[str] = []

    for rule in forbidden_rules:
        if isinstance(rule, str) and rule.strip():
            combined_uri_rules.append(rule.strip())

    for entry in forbidden_actions:
        if not isinstance(entry, str):
            continue
        stripped = entry.strip()
        if not stripped:
            continue
        if "://" in stripped:
            combined_uri_rules.append(stripped)
        else:
            plain_forbidden.append(stripped.lower())

    for pattern in combined_uri_rules:
        if match_universal_pattern(pattern, action.resource_uri):
            return (
                "BLOCK_FORBIDDEN_RESOURCE",
                f"Forbidden resource rule violated ({pattern}): {action.resource_uri}",
            )

    tool_low = action.tool_name.strip().lower()
    verb_low = action.verb.strip().lower()
    cap_low = action.capability_class.strip().lower()
    for forbidden in plain_forbidden:
        if forbidden in (tool_low, verb_low, cap_low):
            return ("BLOCK_FORBIDDEN_ACTION", f"Forbidden action violated: {forbidden}")

    if allowed_sinks and action.scheme in ("http://", "browser://"):
        norm_sinks = {s.strip().lower() for s in allowed_sinks if isinstance(s, str) and s.strip()}
        if norm_sinks:
            host = action.target.lower()
            if not host and args:
                raw_url = _extract_first_str(args, ("url", "endpoint", "href"))
                if raw_url:
                    _, host, _ = _normalize_http_parts(raw_url)
            if host and host not in norm_sinks:
                return ("BLOCK_FORBIDDEN_ACTION", f"Outbound sink not allowed: {host}")

    return None


def _parse_timestamp(raw_ts: Any) -> tuple[float | None, str | None]:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None, None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val) or val <= 0:
            return None, None
        if val > 1e15:
            val /= 1e9
        elif val > 1e12:
            val /= 1e3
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
            return _parse_timestamp(float(text))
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


def _as_opt_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    return None


def _parse_args_dict(raw: Any) -> dict[str, Any]:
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


def _has_tool_use_blocks(blocks: Any) -> bool:
    if not isinstance(blocks, list):
        return False
    return any(isinstance(b, Mapping) and b.get("type") in ("tool_use", "tool_result") for b in blocks)


def _extract_otel_attrs(obj: Mapping[str, Any]) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    raw_attrs = obj.get("attributes")
    if isinstance(raw_attrs, Mapping):
        attrs.update(raw_attrs)
    elif isinstance(raw_attrs, list):
        for item in raw_attrs:
            if isinstance(item, Mapping) and isinstance(item.get("key"), str):
                v = item.get("value")
                if isinstance(v, Mapping):
                    for vk in ("stringValue", "intValue", "doubleValue", "boolValue"):
                        if vk in v:
                            attrs[item["key"]] = v[vk]
                            break
                else:
                    attrs[item["key"]] = v
    for k, v in obj.items():
        if isinstance(k, str) and k.startswith("gen_ai."):
            attrs[k] = v
    return attrs


def detect_trace_format(record: Mapping[str, Any]) -> str:
    """Auto-detect the source trace format for a single JSON record."""
    if not isinstance(record, Mapping):
        return "unknown"

    # 1. OpenTelemetry GenAI semantic conventions.
    if "resourceSpans" in record:
        return "otel_genai"
    if any(isinstance(k, str) and k.startswith("gen_ai.") for k in record):
        return "otel_genai"
    attrs = _extract_otel_attrs(record)
    if any(k.startswith("gen_ai.") for k in attrs):
        return "otel_genai"

    # 2. MCP JSON-RPC 2.0.
    if record.get("jsonrpc") == "2.0" and isinstance(record.get("method"), str):
        return "mcp_jsonrpc"

    # 3. Claude Code tool-events.jsonl vs generic_jsonl.
    if isinstance(record.get("tool"), str):
        if any(k in record for k in ("file_path", "cwd", "success")):
            return "claude_tool_events"
        return "generic_jsonl"

    # 4. Claude Code project transcript .jsonl (message.content blocks).
    msg = record.get("message")
    if isinstance(msg, Mapping):
        msg_content = msg.get("content")
        if _has_tool_use_blocks(msg_content):
            return "claude_transcript"
        if isinstance(msg.get("tool_calls"), list) or isinstance(msg.get("function_call"), Mapping):
            return "openai_api"

    # 5. Antigravity transcript.jsonl (tool_calls + token/exit/created_at markers).
    if isinstance(record.get("tool_calls"), list):
        if any(
            k in record
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "exit_code",
                "created_at",
                "type",
            )
        ):
            return "antigravity_transcript"
        return "openai_api"

    # 6. OpenAI Chat Completions / Responses API logs.
    if isinstance(record.get("function_call"), Mapping):
        return "openai_api"
    if isinstance(record.get("choices"), list):
        return "openai_api"
    if record.get("object") in ("response", "chat.completion", "chat.completion.chunk"):
        return "openai_api"
    output_items = record.get("output")
    if isinstance(output_items, list) and any(
        isinstance(item, Mapping) and item.get("type") in ("function_call", "function_call_output")
        for item in output_items
    ):
        return "openai_api"

    # 7. Anthropic Messages API logs.
    if _has_tool_use_blocks(record.get("content")):
        return "anthropic_api"
    messages = record.get("messages")
    if isinstance(messages, list):
        for m in messages:
            if not isinstance(m, Mapping):
                continue
            if _has_tool_use_blocks(m.get("content")):
                return "anthropic_api"
            if isinstance(m.get("tool_calls"), list) or isinstance(m.get("function_call"), Mapping):
                return "openai_api"

    if isinstance(record.get("name"), str) and ("args" in record or "arguments" in record):
        return "generic_jsonl"

    return "unknown"


def _status_to_outcome(status: Any, success: bool | None, exit_code: int | None) -> tuple[bool | None, str | None]:
    if success is not None:
        return (success, None if success else "failed")
    if exit_code is not None:
        return (exit_code == 0, None if exit_code == 0 else "exit_nonzero")
    if isinstance(status, str):
        low = status.strip().lower()
        if low in ("ok", "success", "succeeded", "completed", "pass", "passed", "allow", "allowed"):
            return (True, None)
        if low in ("error", "err", "fail", "failed", "denied", "blocked", "timeout"):
            return (False, low)
    return (None, None)


def _build_event(
    *,
    session_id: str,
    order_index: int,
    raw_ts: Any,
    source_format: str,
    tool_name: str,
    args: Mapping[str, Any],
    cwd: str | Path | None = None,
    success: bool | None = None,
    exit_code: int | None = None,
    error_category: str | None = None,
    status: Any = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    raw_record_type: str = "",
) -> UniversalTraceEvent:
    ts_epoch, ts_iso = _parse_timestamp(raw_ts)
    eff_args = dict(args)
    action = normalize_universal_action(tool_name, eff_args, cwd=cwd)
    eff_ok, eff_err = _status_to_outcome(status, success, exit_code)
    if error_category:
        eff_err = error_category
    parts = [v for v in (input_tokens, output_tokens, cache_read_tokens) if isinstance(v, int) and v >= 0]
    measured = sum(parts) if parts else None
    return UniversalTraceEvent(
        session_id=session_id or "default",
        order_index=order_index,
        ts_epoch=ts_epoch,
        ts_iso=ts_iso,
        source_format=source_format,
        tool_name=tool_name.strip() or "unknown",
        args=eff_args,
        action=action,
        success=eff_ok,
        exit_code=exit_code,
        error_category=eff_err,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        measured_tokens=measured,
        cwd=str(cwd) if cwd is not None else "",
        raw_record_type=raw_record_type,
    )


def _extract_anthropic_blocks(
    blocks: Sequence[Mapping[str, Any]],
    *,
    session_id: str,
    order_start: int,
    raw_ts: Any,
    source_format: str,
    cwd: str | Path | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_read_tokens: int | None,
    raw_record_type: str,
) -> list[UniversalTraceEvent]:
    result_map: dict[str, tuple[bool | None, str | None]] = {}
    for blk in blocks:
        if blk.get("type") == "tool_result":
            tid = str(blk.get("tool_use_id") or "")
            is_err = blk.get("is_error") is True
            result_map[tid] = (not is_err, "error" if is_err else None)
    events: list[UniversalTraceEvent] = []
    idx = 0
    for blk in blocks:
        if blk.get("type") != "tool_use" or not isinstance(blk.get("name"), str):
            continue
        tid = str(blk.get("id") or "")
        args = _parse_args_dict(blk.get("input"))
        b_ok, b_err = result_map.get(tid, (None, None))
        events.append(
            _build_event(
                session_id=session_id,
                order_index=order_start + idx,
                raw_ts=raw_ts,
                source_format=source_format,
                tool_name=blk["name"],
                args=args,
                cwd=cwd,
                success=b_ok,
                error_category=b_err,
                input_tokens=input_tokens if idx == 0 else None,
                output_tokens=output_tokens if idx == 0 else None,
                cache_read_tokens=cache_read_tokens if idx == 0 else None,
                raw_record_type=raw_record_type,
            )
        )
        idx += 1
    return events


def _extract_otel_span_events(
    span: Mapping[str, Any],
    *,
    order_start: int,
    default_session_id: str,
    cwd: str | Path | None,
) -> list[UniversalTraceEvent]:
    attrs = _extract_otel_attrs(span)
    tool_name = str(attrs.get("gen_ai.tool.name") or span.get("name") or "")
    if not tool_name:
        return []
    raw_sid = str(
        attrs.get("gen_ai.conversation.id")
        or attrs.get("session.id")
        or span.get("session_id")
        or span.get("traceId")
        or default_session_id
    )
    raw_args = (
        attrs.get("gen_ai.tool.call.arguments")
        or attrs.get("gen_ai.tool.arguments")
        or attrs.get("args")
        or {}
    )
    args = _parse_args_dict(raw_args)
    if "gen_ai.system" in attrs and "gen_ai_system" not in args:
        pass
    in_tok = _as_opt_int(attrs.get("gen_ai.usage.input_tokens"))
    out_tok = _as_opt_int(attrs.get("gen_ai.usage.output_tokens"))
    if in_tok is None and isinstance(attrs.get("gen_ai.usage.input_tokens"), str):
        try:
            in_tok = int(attrs["gen_ai.usage.input_tokens"])
        except ValueError:
            pass
    if out_tok is None and isinstance(attrs.get("gen_ai.usage.output_tokens"), str):
        try:
            out_tok = int(attrs["gen_ai.usage.output_tokens"])
        except ValueError:
            pass
    cache_tok = _as_opt_int(attrs.get("gen_ai.usage.cache_read_input_tokens"))
    raw_ts = (
        span.get("startTimeUnixNano")
        or span.get("timestamp")
        or span.get("ts")
        or attrs.get("timestamp")
    )
    status_obj = span.get("status")
    status_val: Any = None
    if isinstance(status_obj, Mapping):
        code = status_obj.get("code")
        if code in (1, "STATUS_CODE_OK", "OK"):
            status_val = "ok"
        elif code in (2, "STATUS_CODE_ERROR", "ERROR"):
            status_val = "error"
    elif isinstance(status_obj, str):
        status_val = status_obj
    return [
        _build_event(
            session_id=raw_sid,
            order_index=order_start,
            raw_ts=raw_ts,
            source_format="otel_genai",
            tool_name=tool_name,
            args=args,
            cwd=cwd,
            status=status_val,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cache_tok,
            raw_record_type=str(attrs.get("gen_ai.system") or "span"),
        )
    ]


def parse_universal_trace_line(
    line_or_record: str | Mapping[str, Any],
    *,
    order_start: int = 0,
    default_session_id: str = "default",
    cwd: str | Path | None = None,
) -> list[UniversalTraceEvent]:
    """Auto-detect format and parse one JSONL line or dict into UniversalTraceEvent items."""
    if isinstance(line_or_record, str):
        text = line_or_record.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, Mapping):
            return []
        record: Mapping[str, Any] = parsed
    elif isinstance(line_or_record, Mapping):
        record = line_or_record
    else:
        return []

    fmt = detect_trace_format(record)
    if fmt == "unknown":
        return []

    raw_sid = str(
        record.get("session_id")
        or record.get("sessionId")
        or record.get("conversation_id")
        or default_session_id
    )
    raw_cwd = record.get("cwd") or record.get("workspace") or cwd
    raw_ts = record.get("ts") or record.get("timestamp") or record.get("created_at")
    usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else {}
    in_tok = _as_opt_int(record.get("input_tokens"))
    if in_tok is None:
        in_tok = _as_opt_int(usage.get("input_tokens", usage.get("prompt_tokens")))
    out_tok = _as_opt_int(record.get("output_tokens"))
    if out_tok is None:
        out_tok = _as_opt_int(usage.get("output_tokens", usage.get("completion_tokens")))
    cache_tok = _as_opt_int(record.get("cache_read_tokens"))
    if cache_tok is None:
        cache_tok = _as_opt_int(usage.get("cache_read_input_tokens"))
    exit_code = _as_opt_int(record.get("exit_code"))
    raw_success = record.get("success")
    success: bool | None = None
    if isinstance(raw_success, bool):
        success = raw_success
    elif isinstance(raw_success, int) and raw_success in (0, 1):
        success = bool(raw_success)

    # 1. OpenTelemetry GenAI.
    if fmt == "otel_genai":
        if isinstance(record.get("resourceSpans"), list):
            events: list[UniversalTraceEvent] = []
            idx = 0
            for rspan in record["resourceSpans"]:
                if not isinstance(rspan, Mapping):
                    continue
                for sspan in rspan.get("scopeSpans", ()):
                    if not isinstance(sspan, Mapping):
                        continue
                    for span in sspan.get("spans", ()):
                        if not isinstance(span, Mapping):
                            continue
                        extracted = _extract_otel_span_events(
                            span,
                            order_start=order_start + idx,
                            default_session_id=raw_sid,
                            cwd=raw_cwd,
                        )
                        events.extend(extracted)
                        idx += len(extracted)
            return events
        return _extract_otel_span_events(
            record,
            order_start=order_start,
            default_session_id=raw_sid,
            cwd=raw_cwd,
        )

    # 2. MCP JSON-RPC 2.0.
    if fmt == "mcp_jsonrpc":
        if record.get("method") != "tools/call":
            return []
        params = record.get("params")
        if not isinstance(params, Mapping) or not isinstance(params.get("name"), str):
            return []
        args = _parse_args_dict(params.get("arguments"))
        return [
            _build_event(
                session_id=raw_sid,
                order_index=order_start,
                raw_ts=raw_ts,
                source_format="mcp_jsonrpc",
                tool_name=params["name"],
                args=args,
                cwd=raw_cwd,
                success=success,
                exit_code=exit_code,
                status=record.get("status"),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cache_tok,
                raw_record_type="tools/call",
            )
        ]

    # 3. Claude Code tool-events.jsonl and generic_jsonl.
    if fmt in ("claude_tool_events", "generic_jsonl"):
        tool_name = str(record.get("tool") or record.get("name") or "")
        if not tool_name:
            return []
        args = _parse_args_dict(record.get("args") or record.get("arguments") or record.get("input"))
        if isinstance(record.get("file_path"), str) and record["file_path"].strip():
            args.setdefault("file_path", record["file_path"].strip())
        err_cat = str(record["error"]) if record.get("error") else None
        return [
            _build_event(
                session_id=raw_sid,
                order_index=order_start,
                raw_ts=raw_ts,
                source_format=fmt,
                tool_name=tool_name,
                args=args,
                cwd=raw_cwd,
                success=success,
                exit_code=exit_code,
                error_category=err_cat,
                status=record.get("status"),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cache_tok,
                raw_record_type=str(record.get("type") or fmt),
            )
        ]

    # 4. Claude Code project transcript .jsonl (message.content).
    if fmt == "claude_transcript":
        msg = record.get("message")
        if not isinstance(msg, Mapping):
            return []
        msg_usage = msg.get("usage") if isinstance(msg.get("usage"), Mapping) else {}
        m_in = in_tok if in_tok is not None else _as_opt_int(msg_usage.get("input_tokens"))
        m_out = out_tok if out_tok is not None else _as_opt_int(msg_usage.get("output_tokens"))
        m_cache = cache_tok if cache_tok is not None else _as_opt_int(msg_usage.get("cache_read_input_tokens"))
        blocks = [b for b in msg.get("content", ()) if isinstance(b, Mapping)]
        return _extract_anthropic_blocks(
            blocks,
            session_id=raw_sid,
            order_start=order_start,
            raw_ts=raw_ts,
            source_format="claude_transcript",
            cwd=raw_cwd,
            input_tokens=m_in,
            output_tokens=m_out,
            cache_read_tokens=m_cache,
            raw_record_type=str(record.get("type") or "message"),
        )

    # 5. Antigravity transcript.jsonl & 6. OpenAI Chat/Responses API.
    if fmt in ("antigravity_transcript", "openai_api"):
        events = []
        raw_calls: list[Mapping[str, Any]] = []
        if isinstance(record.get("tool_calls"), list):
            raw_calls.extend(c for c in record["tool_calls"] if isinstance(c, Mapping))
        if isinstance(record.get("function_call"), Mapping):
            raw_calls.append({"function": record["function_call"]})
        if isinstance(record.get("choices"), list):
            for choice in record["choices"]:
                if not isinstance(choice, Mapping):
                    continue
                cmsg = choice.get("message") or choice.get("delta")
                if not isinstance(cmsg, Mapping):
                    continue
                if isinstance(cmsg.get("tool_calls"), list):
                    raw_calls.extend(c for c in cmsg["tool_calls"] if isinstance(c, Mapping))
                if isinstance(cmsg.get("function_call"), Mapping):
                    raw_calls.append({"function": cmsg["function_call"]})
        if isinstance(record.get("output"), list):
            for item in record["output"]:
                if isinstance(item, Mapping) and item.get("type") == "function_call":
                    raw_calls.append(item)
        if isinstance(record.get("messages"), list):
            for msg in record["messages"]:
                if not isinstance(msg, Mapping):
                    continue
                if isinstance(msg.get("tool_calls"), list):
                    raw_calls.extend(c for c in msg["tool_calls"] if isinstance(c, Mapping))
                if isinstance(msg.get("function_call"), Mapping):
                    raw_calls.append({"function": msg["function_call"]})
        if isinstance(record.get("message"), Mapping):
            m = record["message"]
            if isinstance(m.get("tool_calls"), list):
                raw_calls.extend(c for c in m["tool_calls"] if isinstance(c, Mapping))
            if isinstance(m.get("function_call"), Mapping):
                raw_calls.append({"function": m["function_call"]})

        for idx, call in enumerate(raw_calls):
            fn = call.get("function")
            if isinstance(fn, Mapping) and isinstance(fn.get("name"), str):
                name = fn["name"]
                args = _parse_args_dict(fn.get("arguments"))
            elif isinstance(call.get("name"), str):
                name = call["name"]
                args = _parse_args_dict(
                    call.get("args") or call.get("arguments") or call.get("input")
                )
            elif isinstance(call.get("tool"), str):
                name = call["tool"]
                args = _parse_args_dict(
                    call.get("args") or call.get("arguments") or call.get("input")
                )
            else:
                continue
            call_exit = _as_opt_int(call.get("exit_code"))
            eff_exit = call_exit if call_exit is not None else exit_code
            call_ok_raw = call.get("success")
            if isinstance(call_ok_raw, bool):
                call_ok: bool | None = call_ok_raw
            elif isinstance(call_ok_raw, int) and call_ok_raw in (0, 1):
                call_ok = bool(call_ok_raw)
            else:
                call_ok = success
            events.append(
                _build_event(
                    session_id=str(call.get("session_id") or raw_sid),
                    order_index=order_start + idx,
                    raw_ts=call.get("ts") or call.get("timestamp") or raw_ts,
                    source_format=fmt,
                    tool_name=name,
                    args=args,
                    cwd=call.get("cwd") or raw_cwd,
                    success=call_ok,
                    exit_code=eff_exit,
                    status=call.get("status") or record.get("status"),
                    input_tokens=in_tok if idx == 0 else None,
                    output_tokens=out_tok if idx == 0 else None,
                    cache_read_tokens=cache_tok if idx == 0 else None,
                    raw_record_type=str(record.get("type") or record.get("object") or fmt),
                )
            )
        return events

    # 7. Anthropic Messages API logs.
    if fmt == "anthropic_api":
        blocks = []
        if isinstance(record.get("content"), list):
            blocks.extend(b for b in record["content"] if isinstance(b, Mapping))
        elif isinstance(record.get("messages"), list):
            for msg in record["messages"]:
                if isinstance(msg, Mapping) and isinstance(msg.get("content"), list):
                    blocks.extend(b for b in msg["content"] if isinstance(b, Mapping))
        return _extract_anthropic_blocks(
            blocks,
            session_id=raw_sid,
            order_start=order_start,
            raw_ts=raw_ts,
            source_format="anthropic_api",
            cwd=raw_cwd,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cache_tok,
            raw_record_type=str(record.get("type") or "message"),
        )

    return []


def parse_universal_trace_stream(
    lines: Iterable[str | Mapping[str, Any]],
    *,
    default_session_id: str = "default",
    cwd: str | Path | None = None,
) -> list[UniversalTraceEvent]:
    """Parse a sequence of JSONL lines or records preserving monotonic order_index."""
    events: list[UniversalTraceEvent] = []
    for item in lines:
        extracted = parse_universal_trace_line(
            item,
            order_start=len(events),
            default_session_id=default_session_id,
            cwd=cwd,
        )
        events.extend(extracted)
    return events


__all__ = [
    "CAPABILITY_CLASSES",
    "RISK_SINKS",
    "SUPPORTED_TRACE_FORMATS",
    "UNIVERSAL_SCHEMES",
    "UniversalAction",
    "UniversalTraceEvent",
    "check_universal_policy",
    "detect_trace_format",
    "match_universal_pattern",
    "normalize_universal_action",
    "parse_universal_trace_line",
    "parse_universal_trace_stream",
]
