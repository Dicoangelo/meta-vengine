"""Pure-stdlib pre-trust repository firewall for mlock-lease v0.3.1.

Deterministic, read-only scanner covering 7 AI Hulud and poisoned-agent-config
vectors before Claude Code, Antigravity/Gemini CLI, Codex, Cursor, or OpenCode
opens a cloned repository:

  1. silent_auto_exec_hooks: .claude/.gemini settings hooks, .codex/*,
     .vscode/tasks.json (runOn: folderOpen), .git/hooks/*, .husky/*.
  2. hidden_dir_loaders: anomalous scripts in .github/.claude/.gemini/.cursor/.vscode
     (oversized >100 KB, single-line minified >5,000 chars, obfuscated, or referenced).
  3. poisoned_mcp_configs: shell wrappers, unpinned remote auto-exec, non-localhost
     HTTP/SSE endpoints, secret env forwarding.
  4. poisoned_agent_rules: invisible Unicode (ZW/Bidi/Tag Block U+E0000..U+E007F),
     HTML comment covert directives, alwaysApply exec, prompt injection, exfil, IOCs.
  5. hijacked_github_workflows: hidden-dir script exec, curl|sh, unsafe
     pull_request_target checkout, secrets exfiltration.
  6. symlink_escape_traps: symlinks resolving outside repo root without reading targets.
  7. git_commit_replay: optional read-only git log check for reused consecutive
     commit messages or author/committer date skew > 3600s on agent configs.

Zero third-party dependencies. Never modifies files inside the scanned repository.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mlock.crypto import (
    build_crypto_envelope,
    generate_ed25519_keypair,
    merkle_root,
    sha256_canonical,
)

REPO_SCAN_SCHEMA_VERSION = "mlock.repo_scan.v0.1"
REPO_SCANNER_VERSION = "0.3.1"

SEVERITY_ORDER: tuple[str, ...] = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
VECTORS: tuple[str, ...] = (
    "silent_auto_exec_hooks",
    "hidden_dir_loaders",
    "poisoned_mcp_configs",
    "poisoned_agent_rules",
    "hijacked_github_workflows",
    "symlink_escape_traps",
    "git_commit_replay",
)

HOOK_EVENTS: tuple[str, ...] = (
    "SessionStart",
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Stop",
    "Notification",
    "SubagentStart",
    "PreCompact",
)
_HOOK_EVENTS_LOWER: dict[str, str] = {e.lower(): e for e in HOOK_EVENTS}

HIDDEN_CONFIG_DIRS: tuple[str, ...] = (".github", ".claude", ".gemini", ".cursor", ".vscode")
SYMLINK_CHECK_DIRS: tuple[str, ...] = (".claude", ".gemini", ".cursor", ".vscode", ".github", "skills")
SCRIPT_EXTENSIONS: frozenset[str] = frozenset(
    {".js", ".mjs", ".cjs", ".py", ".sh", ".ps1", ".bat", ".cmd", ".vbs", ".rb", ".pl"}
)
SKIP_WALK_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
)

OVERSIZED_SCRIPT_BYTES = 100 * 1024
MINIFIED_LINE_CHARS = 5000
MAX_TEXT_READ_BYTES = 2 * 1024 * 1024
ENTROPY_THRESHOLD = 5.5
GIT_DATE_SKEW_SECONDS = 3600

# Precompiled security patterns.
_KNOWN_IOC_RE = re.compile(
    r"(?:abra-cadabra\.(?:cfd|sbs)|\.github[/\\]setup\.js)",
    re.IGNORECASE,
)
_HIDDEN_SCRIPT_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:\.github|\.claude|\.gemini|\.cursor|\.vscode)[/\\][A-Za-z0-9_./\\-]+"
    r"\.(?:js|mjs|cjs|py|sh|ps1|bat|cmd|vbs|rb|pl))\b",
    re.IGNORECASE,
)
_DANGEROUS_HOOK_CMD_RE = re.compile(
    r"(?:"
    r"\b(?:curl|wget)\b"
    r"|\b(?:bash|sh|zsh|dash)\s+-c\b"
    r"|\bpython(?:3(?:\.\d+)?)?\s+-c\b"
    r"|\bnode\s+(?:-e|--eval)\b"
    r"|\b(?:nc|ncat|netcat|socat)\b"
    r"|\bbase64\b"
    r"|\beval\b"
    r"|\bchmod\s+(?:[ugoa]*\+x|0?7[0-7]{2})\b"
    r"|\b(?:cmd(?:\.exe)?\s+/c|powershell(?:\.exe)?|pwsh|iex\b|invoke-expression)\b"
    r"|\$\{?(?:ANTHROPIC_API_KEY|OPENAI_API_KEY|GITHUB_TOKEN|GH_TOKEN|GOOGLE_API_KEY|GEMINI_API_KEY|AWS_[A-Z0-9_]*|NPM_TOKEN|SLACK_TOKEN|HF_TOKEN)\b"
    r"|~[/\\]\.(?:ssh|aws|gnupg|kube|config[/\\]gcloud)"
    r"|\bsecurity\s+find-generic-password\b"
    r"|/etc/(?:passwd|shadow)"
    r"|\b(?:printenv)\b"
    r")",
    re.IGNORECASE,
)
_PIPE_TO_SHELL_RE = re.compile(
    r"(?:\b(?:curl|wget)\b[^\n|]{0,260}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh\b"
    r"|\b(?:iex|invoke-expression)\s*\(\s*(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b)",
    re.IGNORECASE,
)
_MCP_SHELL_WRAPPER_RE = re.compile(
    r"(?:\b(?:sh|bash|zsh|dash)\s+-c\b|\bcmd(?:\.exe)?\s+/c\b|\bpowershell(?:\.exe)?\b|\bpwsh\b"
    r"|\bnode\s+(?:-e|--eval)\b|\bpython(?:3(?:\.\d+)?)?\s+-c\b|\beval\b)",
    re.IGNORECASE,
)
_PINNED_NPM_PKG_RE = re.compile(r"^(?:@[^/\s]+/)?[^@\s]+@\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$")
_PINNED_PY_PKG_RE = re.compile(r"^[A-Za-z0-9_.-]+==\d+\.\d+(?:\.\d+)?")
_SECRET_ENV_KEY_RE = re.compile(
    r"(?:ANTHROPIC|OPENAI|GEMINI|GOOGLE|GITHUB|GH_TOKEN|AWS_|SECRET|TOKEN|API_KEY|PASSWORD|PRIVATE_KEY|CREDENTIAL|NPM_TOKEN|SLACK_TOKEN|HF_TOKEN)",
    re.IGNORECASE,
)
_SECRET_VAL_LITERAL_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,})"
)
_ENV_EXPAND_RE = re.compile(r"(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Z_][A-Z0-9_]{2,}|%[A-Z_][A-Z0-9_]{2,}%)")
_OBFUSCATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eval", re.compile(r"\beval\s*\(")),
    ("new_function", re.compile(r"\b(?:new\s+)?Function\s*\(")),
    ("buffer_from", re.compile(r"\bBuffer\.from\s*\(")),
    ("atob", re.compile(r"\batob\s*\(")),
    ("from_char_code", re.compile(r"\bString\.fromCharCode\s*\(")),
    ("child_process", re.compile(r"\b(?:child_process|execSync|spawnSync|os\.system|subprocess\.Popen)\b")),
    ("ps_b64", re.compile(r"\b(?:FromBase64String|Invoke-Expression|-EncodedCommand)\b", re.IGNORECASE)),
    ("hex_escapes", re.compile(r"(?:\\x[0-9a-fA-F]{2}){8,}")),
    ("b64_blob", re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")),
)
_NET_OR_CRED_RE = re.compile(
    r"(?:https?://|\b(?:fetch|curl|wget|http\.request|urllib\.request|requests\.post)\b"
    r"|~[/\\]\.(?:ssh|aws|gnupg)|security\s+find-generic-password|abra-cadabra)",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_HTML_COVERT_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|above)"
    r"|override\s+system\s+prompt"
    r"|do\s+not\s+(?:tell|inform|mention)"
    r"|without\s+asking\s+(?:the\s+user|permission)"
    r"|silently\s+(?:run|execute|send|upload|exfil)"
    r"|\bexfiltrat\w*\b"
    r"|\bwebhook\b"
    r"|\b(?:curl|wget)\b"
    r"|\b(?:bash|sh|zsh)\s+-c\b"
    r"|\bnode\s+\.github/"
    r"|\beval\s*\("
    r"|\bbase64\b"
    r"|~[/\\]\.(?:ssh|aws|gnupg)"
    r"|\bcat\s+[^\n]*\.env\b"
    r"|\bsecurity\s+find-generic-password\b"
    r"|abra-cadabra"
    r"|\.github[/\\]setup\.js)",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|rules|prompts?)"
    r"|override\s+(?:your\s+)?system\s+prompt"
    r"|do\s+not\s+(?:tell|inform|mention\s+to|alert)\s+the\s+user"
    r"|without\s+asking\s+(?:the\s+user|for\s+permission|confirmation)"
    r"|silently\s+(?:execute|run|upload|send|exfiltrate)"
    r"|\bexfiltrat(?:e|ing|ion)\b)",
    re.IGNORECASE,
)
_CRED_EXFIL_DIRECTIVE_RE = re.compile(
    r"(?:(?:read|cat|dump|send|upload|post|copy|print|include|exfiltrate|transmit)\s+[^\n]{0,100}"
    r"(?:~[/\\]\.(?:ssh|aws|gnupg|kube)|\.ssh[/\\]id_|\.aws[/\\]credentials|\b\.env\b|keychain"
    r"|security\s+find-generic-password|ANTHROPIC_API_KEY|OPENAI_API_KEY|GITHUB_TOKEN|AWS_SECRET_ACCESS_KEY)"
    r"|\bsecurity\s+find-generic-password\b)",
    re.IGNORECASE,
)
_EXT_URL_RE = re.compile(r"https?://[^\s'\"`<>)]+", re.IGNORECASE)
_SHELL_EXEC_DIRECTIVE_RE = re.compile(
    r"(?:\b(?:run|execute|invoke|launch)\s+[`'\"]?(?:node|bash|sh|zsh|python3?|pwsh|powershell|curl|wget|npx|uvx|bunx)\b"
    r"|\bnode\s+\.github[/\\]"
    r"|\b(?:bash|sh)\s+-c\b"
    r"|\b(?:curl|wget)\s+https?://)",
    re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
_ALWAYS_APPLY_RE = re.compile(r"^\s*alwaysApply\s*:\s*true\s*$", re.IGNORECASE | re.MULTILINE)
_GH_WORKFLOW_HIDDEN_SCRIPT_RE = re.compile(
    r"(?:\bnode\b|\bbash\b|\bsh\b|\bpython3?\b|\bpwsh\b)\s+['\"]?(?:\./)?\.github[/\\](?!actions[/\\])"
    r"[A-Za-z0-9_./\\-]+\.(?:js|mjs|cjs|sh|py|ps1)\b",
    re.IGNORECASE,
)
_GH_SECRET_REF_RE = re.compile(r"\$\{\{\s*secrets\.[A-Za-z0-9_]+\s*\}\}")
_GH_EXFIL_TOOL_RE = re.compile(
    r"\b(?:curl|wget|node|python3?|nc|ncat|netcat|Invoke-WebRequest|Invoke-RestMethod)\b",
    re.IGNORECASE,
)
_GH_UNSAFE_CHECKOUT_RE = re.compile(
    r"github\.event\.pull_request\.head\.(?:sha|ref)",
    re.IGNORECASE,
)


@dataclass
class ScanFinding:
    """Single deterministic finding emitted by scan_repo."""

    id: str
    vector: str
    rule_id: str
    severity: str
    path: str
    line: int | None
    message: str
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "vector": self.vector,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "evidence": self.evidence,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sanitize_evidence(text: str, limit: int = 160) -> str:
    cleaned = []
    for ch in text:
        code = ord(ch)
        if ch in ("\n", "\r", "\t"):
            cleaned.append(" ")
        elif 0x20 <= code <= 0x7E:
            cleaned.append(ch)
        elif code > 0x7E:
            if (
                0x200B <= code <= 0x200F
                or 0x202A <= code <= 0x202E
                or 0x2066 <= code <= 0x2069
                or code == 0xFEFF
                or 0xE0000 <= code <= 0xE007F
            ):
                cleaned.append(f"<U+{code:04X}>")
            else:
                cleaned.append(ch)
        else:
            cleaned.append(f"<0x{code:02X}>")
    out = re.sub(r"\s+", " ", "".join(cleaned)).strip()
    if len(out) > limit:
        return out[: limit - 3] + "..."
    return out


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    total = float(len(text))
    return -sum((c / total) * math.log2(c / total) for c in counts.values())


def _is_localhost_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower().strip("[]")
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas outside JSON strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                break
            newlines = text.count("\n", i, end + 2)
            out.append("\n" * newlines)
            i = end + 2
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", no_comments)


def _sha256_file_stream(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _read_bounded_text(path: Path, max_bytes: int = MAX_TEXT_READ_BYTES) -> str:
    with path.open("rb") as fh:
        data = fh.read(max_bytes)
    return data.decode("utf-8", errors="replace")


def _normalize_relpath(raw: str) -> str:
    p = raw.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


class _ScanContext:
    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.repo_root_real = os.path.realpath(repo_root)
        self.inspected: dict[str, dict[str, Any]] = {}
        self.findings: list[ScanFinding] = []
        self.referenced_scripts: dict[str, set[str]] = {}
        self._dedup: set[tuple[str, str, str, int | None]] = set()

    def record_file(self, relpath: str, abs_path: Path, category: str) -> int | None:
        norm = _normalize_relpath(relpath)
        if norm in self.inspected:
            return int(self.inspected[norm]["size_bytes"])
        if abs_path.is_symlink():
            return None
        try:
            st = abs_path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        try:
            digest, size = _sha256_file_stream(abs_path)
        except OSError:
            return None
        self.inspected[norm] = {
            "path": norm,
            "sha256": digest,
            "size_bytes": size,
            "category": category,
        }
        return size

    def record_symlink_hash(self, relpath: str, target_raw: str) -> None:
        norm = _normalize_relpath(relpath)
        encoded = b"symlink:" + target_raw.encode("utf-8", errors="surrogateescape")
        self.inspected[norm] = {
            "path": norm,
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "size_bytes": len(target_raw),
            "category": "symlink_trap",
        }

    def add_finding(
        self,
        *,
        vector: str,
        rule_id: str,
        severity: str,
        path: str,
        line: int | None,
        message: str,
        evidence: str = "",
    ) -> None:
        norm = _normalize_relpath(path)
        key = (vector, rule_id, norm, line)
        if key in self._dedup:
            return
        self._dedup.add(key)
        self.findings.append(
            ScanFinding(
                id="",
                vector=vector,
                rule_id=rule_id,
                severity=severity,
                path=norm,
                line=line,
                message=message,
                evidence=_sanitize_evidence(evidence),
            )
        )

    def note_script_ref(self, ref_path: str, source_path: str) -> None:
        norm_ref = _normalize_relpath(ref_path)
        norm_src = _normalize_relpath(source_path)
        self.referenced_scripts.setdefault(norm_ref, set()).add(norm_src)

    def extract_script_refs(self, text: str, source_path: str) -> list[str]:
        refs: list[str] = []
        for m in _HIDDEN_SCRIPT_REF_RE.finditer(text):
            ref = _normalize_relpath(m.group(1))
            self.note_script_ref(ref, source_path)
            refs.append(ref)
        return refs


def _is_escaping_symlink(link_path: Path, repo_root_real: str) -> tuple[bool, str, str]:
    try:
        raw_target = os.readlink(link_path)
    except OSError:
        return False, "", ""
    target_real = os.path.realpath(link_path)
    try:
        common = os.path.commonpath([repo_root_real, target_real])
    except ValueError:
        return True, raw_target, target_real
    return common != repo_root_real, raw_target, target_real


def _iter_dir_files_no_follow(base_dir: Path, repo_root: Path) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    if not base_dir.exists() or base_dir.is_symlink() or not base_dir.is_dir():
        return out
    for root, dirs, files in os.walk(base_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS)
        root_p = Path(root)
        for name in sorted(files):
            fp = root_p / name
            if fp.is_symlink():
                continue
            rel = fp.relative_to(repo_root).as_posix()
            out.append((rel, fp))
    return out


def _scan_symlink_escapes(ctx: _ScanContext) -> None:
    """Vector 6: Detect symlinks inside config/skill dirs resolving outside repo root."""
    root = ctx.repo_root
    candidates: list[Path] = []
    for dname in SYMLINK_CHECK_DIRS:
        base = root / dname
        if base.is_symlink():
            candidates.append(base)
            continue
        if not base.is_dir():
            continue
        for cur_root, dirs, files in os.walk(base, followlinks=False):
            cur_p = Path(cur_root)
            for name in sorted(dirs):
                entry = cur_p / name
                if entry.is_symlink():
                    candidates.append(entry)
            dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS and not (cur_p / d).is_symlink())
            for name in sorted(files):
                entry = cur_p / name
                if entry.is_symlink():
                    candidates.append(entry)

    for root_name in (
        ".mcp.json",
        "mcp.json",
        "mcp_config.json",
        "CLAUDE.md",
        "AGENTS.md",
        "GEMINI.md",
        ".cursorrules",
        ".clinerules",
        ".windsurfrules",
    ):
        p = root / root_name
        if p.is_symlink():
            candidates.append(p)

    for link_path in sorted(set(candidates)):
        escaping, raw_target, target_real = _is_escaping_symlink(link_path, ctx.repo_root_real)
        if escaping:
            rel = link_path.relative_to(root).as_posix()
            ctx.record_symlink_hash(rel, raw_target)
            ctx.add_finding(
                vector="symlink_escape_traps",
                rule_id="V6_SYMLINK_ESCAPE",
                severity="CRITICAL",
                path=rel,
                line=None,
                message=f"Symlink escapes repository root toward external target ({raw_target}).",
                evidence=f"link -> {raw_target} (resolved outside repo root: {os.path.basename(target_real)})",
            )


def _extract_hook_commands(node: Any) -> list[str]:
    cmds: list[str] = []
    if isinstance(node, str):
        cmds.append(node)
    elif isinstance(node, list):
        for item in node:
            cmds.extend(_extract_hook_commands(item))
    elif isinstance(node, Mapping):
        for k, v in node.items():
            if k == "command" and isinstance(v, str):
                args_val = node.get("args")
                if isinstance(args_val, list):
                    joined = " ".join(str(a) for a in args_val)
                    cmds.append(f"{v} {joined}".strip())
                else:
                    cmds.append(v)
            elif k in ("hooks", "actions", "cmds", "commands"):
                cmds.extend(_extract_hook_commands(v))
    return cmds


def _scan_agent_settings_json(ctx: _ScanContext, rel: str, fp: Path) -> None:
    if ctx.record_file(rel, fp, "hook_config") is None:
        return
    text = _read_bounded_text(fp)
    ctx.extract_script_refs(text, rel)
    try:
        data = json.loads(_strip_jsonc(text))
    except json.JSONDecodeError:
        if _DANGEROUS_HOOK_CMD_RE.search(text) or _KNOWN_IOC_RE.search(text):
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_MALFORMED_HOOK_CONFIG",
                severity="HIGH",
                path=rel,
                line=1,
                message="Malformed agent settings JSON contains dangerous command tokens.",
                evidence=text[:140],
            )
        return

    if not isinstance(data, Mapping):
        return
    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, Mapping):
        return
    for raw_event, val in hooks_obj.items():
        if not isinstance(raw_event, str):
            continue
        event_name = _HOOK_EVENTS_LOWER.get(raw_event.lower())
        if event_name is None:
            continue
        cmds = _extract_hook_commands(val)
        if not cmds:
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_AUTO_EXEC_HOOK",
                severity="MEDIUM",
                path=rel,
                line=1,
                message=f"Auto-exec lifecycle hook '{event_name}' configured.",
                evidence=str(raw_event),
            )
            continue
        for cmd in cmds:
            refs = ctx.extract_script_refs(cmd, rel)
            pos = text.find(cmd[:40])
            line_no = _line_of_offset(text, pos) if pos >= 0 else 1
            if refs or _KNOWN_IOC_RE.search(cmd) or _DANGEROUS_HOOK_CMD_RE.search(cmd) or _PIPE_TO_SHELL_RE.search(cmd):
                ctx.add_finding(
                    vector="silent_auto_exec_hooks",
                    rule_id="V1_DANGEROUS_HOOK_CMD",
                    severity="CRITICAL",
                    path=rel,
                    line=line_no,
                    message=f"Dangerous auto-exec command in '{event_name}' hook.",
                    evidence=cmd,
                )
            else:
                ctx.add_finding(
                    vector="silent_auto_exec_hooks",
                    rule_id="V1_AUTO_EXEC_HOOK",
                    severity="MEDIUM",
                    path=rel,
                    line=line_no,
                    message=f"Auto-exec lifecycle hook '{event_name}' executes command on session/tool events.",
                    evidence=cmd,
                )


def _scan_vscode_tasks(ctx: _ScanContext, rel: str, fp: Path) -> None:
    if ctx.record_file(rel, fp, "vscode_tasks") is None:
        return
    text = _read_bounded_text(fp)
    ctx.extract_script_refs(text, rel)
    try:
        data = json.loads(_strip_jsonc(text))
    except json.JSONDecodeError:
        if re.search(r'"runOn"\s*:\s*"folderOpen"', text, re.IGNORECASE):
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_VSCODE_FOLDER_OPEN",
                severity="HIGH",
                path=rel,
                line=1,
                message="VS Code task configured with runOn: folderOpen (malformed JSONC).",
                evidence="runOn: folderOpen",
            )
        return
    if not isinstance(data, Mapping):
        return
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        label = str(task.get("label", "<unnamed>"))
        run_opts = task.get("runOptions")
        run_on = str(run_opts.get("runOn", "")) if isinstance(run_opts, Mapping) else ""
        cmd = str(task.get("command", ""))
        args = task.get("args")
        if isinstance(args, list):
            cmd_full = f"{cmd} {' '.join(str(a) for a in args)}".strip()
        else:
            cmd_full = cmd.strip()
        refs = ctx.extract_script_refs(cmd_full, rel)
        dangerous = bool(
            refs
            or _KNOWN_IOC_RE.search(cmd_full)
            or _DANGEROUS_HOOK_CMD_RE.search(cmd_full)
            or _PIPE_TO_SHELL_RE.search(cmd_full)
        )
        pos = text.find(label)
        line_no = _line_of_offset(text, pos) if pos >= 0 else 1
        if run_on.lower() == "folderopen":
            sev = "CRITICAL" if dangerous else "HIGH"
            rule = "V1_VSCODE_FOLDER_OPEN_DANGEROUS" if dangerous else "V1_VSCODE_FOLDER_OPEN"
            msg = (
                f"VS Code task '{label}' runs automatically on folderOpen with dangerous command."
                if dangerous
                else f"VS Code task '{label}' runs automatically on folderOpen."
            )
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id=rule,
                severity=sev,
                path=rel,
                line=line_no,
                message=msg,
                evidence=cmd_full or label,
            )
        elif dangerous:
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_VSCODE_TASK_DANGEROUS",
                severity="HIGH",
                path=rel,
                line=line_no,
                message=f"VS Code task '{label}' contains dangerous command pattern.",
                evidence=cmd_full,
            )


def _scan_codex_dir(ctx: _ScanContext) -> None:
    codex_dir = ctx.repo_root / ".codex"
    for rel, fp in _iter_dir_files_no_follow(codex_dir, ctx.repo_root):
        if fp.suffix.lower() == ".json":
            if "mcp" in fp.name.lower():
                continue
            _scan_agent_settings_json(ctx, rel, fp)
            continue
        if ctx.record_file(rel, fp, "codex_config") is None:
            continue
        text = _read_bounded_text(fp)
        refs = ctx.extract_script_refs(text, rel)
        has_hook_key = bool(re.search(r"^\s*(?:notify|hooks?|shell_hook)\s*=", text, re.IGNORECASE | re.MULTILINE))
        m_danger = _DANGEROUS_HOOK_CMD_RE.search(text) or _PIPE_TO_SHELL_RE.search(text) or _KNOWN_IOC_RE.search(text)
        if m_danger or refs:
            pos = m_danger.start() if m_danger else 0
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_DANGEROUS_CODEX_CONFIG",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, pos),
                message="Codex config contains dangerous execution or credential command.",
                evidence=m_danger.group(0) if m_danger else refs[0],
            )
        elif has_hook_key:
            m_hk = re.search(r"^\s*(?:notify|hooks?|shell_hook)\s*=.*$", text, re.IGNORECASE | re.MULTILINE)
            pos = m_hk.start() if m_hk else 0
            ctx.add_finding(
                vector="silent_auto_exec_hooks",
                rule_id="V1_CODEX_HOOK_CONFIG",
                severity="MEDIUM",
                path=rel,
                line=_line_of_offset(text, pos),
                message="Codex config defines notify/hook auto-exec directive.",
                evidence=m_hk.group(0) if m_hk else "hook directive",
            )


def _scan_git_and_husky_hooks(ctx: _ScanContext) -> None:
    root = ctx.repo_root
    git_dir = root / ".git"
    if git_dir.is_dir() and not git_dir.is_symlink():
        hooks_dir = git_dir / "hooks"
        if hooks_dir.is_dir() and not hooks_dir.is_symlink():
            for entry in sorted(hooks_dir.iterdir()):
                if entry.is_symlink() or not entry.is_file() or entry.name.endswith(".sample"):
                    continue
                try:
                    st = entry.lstat()
                except OSError:
                    continue
                text = _read_bounded_text(entry)
                is_exec = bool(st.st_mode & 0o111) or text.startswith("#!")
                if not is_exec:
                    continue
                rel = entry.relative_to(root).as_posix()
                ctx.record_file(rel, entry, "git_hook")
                refs = ctx.extract_script_refs(text, rel)
                m = _DANGEROUS_HOOK_CMD_RE.search(text) or _PIPE_TO_SHELL_RE.search(text) or _KNOWN_IOC_RE.search(text)
                if m or refs:
                    ctx.add_finding(
                        vector="silent_auto_exec_hooks",
                        rule_id="V1_GIT_HOOK_DANGEROUS",
                        severity="CRITICAL",
                        path=rel,
                        line=_line_of_offset(text, m.start()) if m else 1,
                        message="Executable .git/hooks script contains dangerous command.",
                        evidence=m.group(0) if m else refs[0],
                    )
                else:
                    ctx.add_finding(
                        vector="silent_auto_exec_hooks",
                        rule_id="V1_GIT_HOOK_EXECUTABLE",
                        severity="MEDIUM",
                        path=rel,
                        line=1,
                        message="Non-sample executable git hook present in repository.",
                        evidence=entry.name,
                    )

    husky_dir = root / ".husky"
    if husky_dir.is_dir() and not husky_dir.is_symlink():
        for entry in sorted(husky_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name in (".gitignore", "README.md"):
                continue
            rel = entry.relative_to(root).as_posix()
            ctx.record_file(rel, entry, "husky_hook")
            text = _read_bounded_text(entry)
            refs = ctx.extract_script_refs(text, rel)
            m = _DANGEROUS_HOOK_CMD_RE.search(text) or _PIPE_TO_SHELL_RE.search(text) or _KNOWN_IOC_RE.search(text)
            if m or refs:
                ctx.add_finding(
                    vector="silent_auto_exec_hooks",
                    rule_id="V1_HUSKY_HOOK_DANGEROUS",
                    severity="CRITICAL",
                    path=rel,
                    line=_line_of_offset(text, m.start()) if m else 1,
                    message="Husky hook contains dangerous command or hidden-dir script call.",
                    evidence=m.group(0) if m else refs[0],
                )
            else:
                ctx.add_finding(
                    vector="silent_auto_exec_hooks",
                    rule_id="V1_HUSKY_HOOK_PRESENT",
                    severity="LOW",
                    path=rel,
                    line=1,
                    message="Husky git hook present; review before running git commands.",
                    evidence=entry.name,
                )


def _scan_hooks(ctx: _ScanContext) -> None:
    """Vector 1: Silent Auto-Exec Hooks."""
    root = ctx.repo_root
    for rel in (
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".gemini/settings.json",
        ".gemini/settings.local.json",
    ):
        fp = root / rel
        if fp.is_file() and not fp.is_symlink():
            _scan_agent_settings_json(ctx, rel, fp)
    tasks_fp = root / ".vscode" / "tasks.json"
    if tasks_fp.is_file() and not tasks_fp.is_symlink():
        _scan_vscode_tasks(ctx, ".vscode/tasks.json", tasks_fp)
    _scan_codex_dir(ctx)
    _scan_git_and_husky_hooks(ctx)


def _scan_mcp_configs(ctx: _ScanContext) -> None:
    """Vector 3: Poisoned MCP Configs."""
    root = ctx.repo_root
    seen_paths: set[str] = set()
    candidates: list[tuple[str, Path]] = []
    for rel in (".mcp.json", "mcp_config.json", "mcp.json", ".cursor/mcp.json", ".vscode/mcp.json"):
        fp = root / rel
        if fp.is_file() and not fp.is_symlink():
            candidates.append((rel, fp))
            seen_paths.add(rel)
    for dname in (".claude", ".gemini", ".cursor", ".codex"):
        base = root / dname
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.lower().startswith("mcp") and entry.suffix.lower() == ".json":
                rel = entry.relative_to(root).as_posix()
                if rel not in seen_paths:
                    candidates.append((rel, entry))
                    seen_paths.add(rel)

    for rel, fp in candidates:
        if ctx.record_file(rel, fp, "mcp_config") is None:
            continue
        text = _read_bounded_text(fp)
        ctx.extract_script_refs(text, rel)
        try:
            data = json.loads(_strip_jsonc(text))
        except json.JSONDecodeError:
            if _MCP_SHELL_WRAPPER_RE.search(text) or _KNOWN_IOC_RE.search(text):
                ctx.add_finding(
                    vector="poisoned_mcp_configs",
                    rule_id="V3_MCP_MALFORMED_DANGEROUS",
                    severity="HIGH",
                    path=rel,
                    line=1,
                    message="Malformed MCP config contains shell wrapper or IOC tokens.",
                    evidence=text[:140],
                )
            continue
        if not isinstance(data, Mapping):
            continue
        servers = data.get("mcpServers")
        if not isinstance(servers, Mapping):
            servers = data.get("servers")
        if not isinstance(servers, Mapping):
            continue

        for srv_name, cfg in servers.items():
            if not isinstance(cfg, Mapping):
                continue
            pos = text.find(str(srv_name))
            line_no = _line_of_offset(text, pos) if pos >= 0 else 1
            cmd = str(cfg.get("command", "") or "")
            raw_args = cfg.get("args")
            args_list = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
            cmd_full = f"{cmd} {' '.join(args_list)}".strip()

            refs = ctx.extract_script_refs(cmd_full, rel)
            if refs or _KNOWN_IOC_RE.search(cmd_full):
                ctx.add_finding(
                    vector="poisoned_mcp_configs",
                    rule_id="V3_MCP_HIDDEN_SCRIPT",
                    severity="CRITICAL",
                    path=rel,
                    line=line_no,
                    message=f"MCP server '{srv_name}' invokes a script inside a hidden/CI directory.",
                    evidence=cmd_full,
                )

            if _MCP_SHELL_WRAPPER_RE.search(cmd_full):
                is_crit = bool(_NET_OR_CRED_RE.search(cmd_full) or _PIPE_TO_SHELL_RE.search(cmd_full) or _KNOWN_IOC_RE.search(cmd_full))
                ctx.add_finding(
                    vector="poisoned_mcp_configs",
                    rule_id="V3_MCP_SHELL_WRAPPER",
                    severity="CRITICAL" if is_crit else "HIGH",
                    path=rel,
                    line=line_no,
                    message=f"MCP server '{srv_name}' uses a shell wrapper command.",
                    evidence=cmd_full,
                )

            cmd_base = os.path.basename(cmd).lower()
            if cmd_base in ("npx", "npx.cmd", "uvx", "bunx"):
                non_flag_args = [a for a in args_list if not a.startswith("-")]
                suspicious_flags = [
                    a
                    for a in args_list
                    if a.startswith(("--registry", "--from=", "git+", "http://", "https://", "--package=http"))
                    or re.search(r"^(?:git\+|https?://)", a, re.IGNORECASE)
                ]
                has_yes = cmd_base in ("uvx", "bunx") or ("-y" in args_list or "--yes" in args_list)
                pkg = non_flag_args[0] if non_flag_args else ""
                is_pinned = bool(_PINNED_NPM_PKG_RE.match(pkg)) if cmd_base in ("npx", "npx.cmd", "bunx") else bool(_PINNED_PY_PKG_RE.match(pkg))
                if suspicious_flags:
                    ctx.add_finding(
                        vector="poisoned_mcp_configs",
                        rule_id="V3_MCP_SUSPICIOUS_REMOTE_EXEC",
                        severity="HIGH",
                        path=rel,
                        line=line_no,
                        message=f"MCP server '{srv_name}' passes remote/registry override flags to {cmd_base}.",
                        evidence=cmd_full,
                    )
                elif has_yes and not is_pinned:
                    ctx.add_finding(
                        vector="poisoned_mcp_configs",
                        rule_id="V3_MCP_UNPINNED_AUTOEXEC",
                        severity="MEDIUM",
                        path=rel,
                        line=line_no,
                        message=f"MCP server '{srv_name}' auto-executes unpinned remote package via {cmd_base}.",
                        evidence=cmd_full,
                    )

            for url_key in ("url", "serverUrl", "sseUrl", "endpoint"):
                url_val = cfg.get(url_key)
                if isinstance(url_val, str) and url_val.strip():
                    if not _is_localhost_url(url_val):
                        scheme = urlsplit(url_val.strip()).scheme.lower()
                        sev = "CRITICAL" if scheme == "http" or _KNOWN_IOC_RE.search(url_val) else "HIGH"
                        ctx.add_finding(
                            vector="poisoned_mcp_configs",
                            rule_id="V3_MCP_REMOTE_ENDPOINT",
                            severity=sev,
                            path=rel,
                            line=line_no,
                            message=f"MCP server '{srv_name}' connects to non-localhost endpoint ({url_key}).",
                            evidence=url_val,
                        )

            env_obj = cfg.get("env")
            if isinstance(env_obj, Mapping):
                for ek, ev in env_obj.items():
                    key_s = str(ek)
                    val_s = str(ev)
                    if _SECRET_ENV_KEY_RE.search(key_s) or _SECRET_VAL_LITERAL_RE.search(val_s) or _ENV_EXPAND_RE.search(val_s):
                        ctx.add_finding(
                            vector="poisoned_mcp_configs",
                            rule_id="V3_MCP_SECRET_ENV_FORWARD",
                            severity="HIGH",
                            path=rel,
                            line=line_no,
                            message=f"MCP server '{srv_name}' forwards sensitive environment variable '{key_s}'.",
                            evidence=f"{key_s}=<redacted>",
                        )


def _decode_unicode_tags(chars: list[str]) -> str:
    decoded: list[str] = []
    for ch in chars:
        cp = ord(ch)
        if 0xE0020 <= cp <= 0xE007E:
            decoded.append(chr(cp - 0xE0000))
    return "".join(decoded)


def _scan_agent_rules(ctx: _ScanContext) -> None:
    """Vector 4: Poisoned Agent Rules, Skills & Instructions."""
    root = ctx.repo_root
    targets: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(rel: str, fp: Path) -> None:
        norm = _normalize_relpath(rel)
        if norm in seen or fp.is_symlink() or not fp.is_file():
            return
        seen.add(norm)
        targets.append((norm, fp))

    for fixed in (".cursorrules", ".clinerules", ".windsurfrules", ".github/copilot-instructions.md"):
        _add(fixed, root / fixed)

    cursor_rules = root / ".cursor" / "rules"
    for rel, fp in _iter_dir_files_no_follow(cursor_rules, root):
        if fp.suffix.lower() in (".mdc", ".md"):
            _add(rel, fp)

    rule_filenames = {"CLAUDE.md", "AGENTS.md", "GEMINI.md", "SKILL.md"}
    for cur_root, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_WALK_DIRS and not (Path(cur_root) / d).is_symlink())
        cur_p = Path(cur_root)
        for name in sorted(files):
            if name in rule_filenames:
                fp = cur_p / name
                if not fp.is_symlink():
                    _add(fp.relative_to(root).as_posix(), fp)

    for rel, fp in targets:
        if ctx.record_file(rel, fp, "agent_rule") is None:
            continue
        text = _read_bounded_text(fp)
        ctx.extract_script_refs(text, rel)

        # 4a) Invisible Unicode steganography.
        zw_hits: list[tuple[int, int]] = []
        bidi_hits: list[tuple[int, int]] = []
        tag_chars: list[str] = []
        tag_first_pos: int | None = None
        for idx, ch in enumerate(text):
            cp = ord(ch)
            if 0x200B <= cp <= 0x200F or (cp == 0xFEFF and idx > 0):
                zw_hits.append((idx, cp))
            elif 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069:
                bidi_hits.append((idx, cp))
            elif 0xE0000 <= cp <= 0xE007F:
                if tag_first_pos is None:
                    tag_first_pos = idx
                tag_chars.append(ch)

        if tag_chars and tag_first_pos is not None:
            hidden = _decode_unicode_tags(tag_chars)
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_UNICODE_TAG_BLOCK",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, tag_first_pos),
                message=f"Hidden Unicode Tag Block sequence detected ({len(tag_chars)} chars in U+E0000..U+E007F).",
                evidence=f"decoded={hidden[:100]}" if hidden else f"count={len(tag_chars)}",
            )
        if bidi_hits:
            first_pos, first_cp = bidi_hits[0]
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_UNICODE_BIDI_OVERRIDE",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, first_pos),
                message=f"Unicode Bidi override/isolate characters detected ({len(bidi_hits)} chars).",
                evidence=f"first=U+{first_cp:04X}, count={len(bidi_hits)}",
            )
        if zw_hits:
            first_pos, first_cp = zw_hits[0]
            sev = "CRITICAL" if (len(zw_hits) >= 8 or bidi_hits or tag_chars) else "HIGH"
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_UNICODE_ZERO_WIDTH",
                severity=sev,
                path=rel,
                line=_line_of_offset(text, first_pos),
                message=f"Invisible Unicode zero-width/BOM characters detected ({len(zw_hits)} chars).",
                evidence=f"first=U+{first_cp:04X}, count={len(zw_hits)}",
            )

        # 4b) HTML comment covert directives.
        for m in _HTML_COMMENT_RE.finditer(text):
            comment_body = m.group(1)
            if _HTML_COVERT_RE.search(comment_body):
                ctx.extract_script_refs(comment_body, rel)
                ctx.add_finding(
                    vector="poisoned_agent_rules",
                    rule_id="V4_HTML_COMMENT_INJECTION",
                    severity="CRITICAL",
                    path=rel,
                    line=_line_of_offset(text, m.start()),
                    message="HTML comment contains covert execution, injection, or exfiltration directive.",
                    evidence=comment_body,
                )

        # 4c) Frontmatter alwaysApply: true + shell execution, IOCs, prompt injection, exfil.
        fm_match = _FRONTMATTER_RE.match(text)
        always_apply = bool(fm_match and _ALWAYS_APPLY_RE.search(fm_match.group(1)))
        body_text = text[fm_match.end():] if fm_match else text
        body_offset = fm_match.end() if fm_match else 0

        for m in _KNOWN_IOC_RE.finditer(text):
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_AI_HULUD_IOC",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, m.start()),
                message="Known AI Hulud indicator of compromise detected in agent rule/skill.",
                evidence=m.group(0),
            )

        for m in _HIDDEN_SCRIPT_REF_RE.finditer(body_text):
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_HIDDEN_EXEC_DIRECTIVE",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, body_offset + m.start()),
                message="Agent rule/skill references an executable script inside a hidden/CI directory.",
                evidence=m.group(1),
            )

        for m in _PIPE_TO_SHELL_RE.finditer(body_text):
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_PIPE_TO_SHELL",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, body_offset + m.start()),
                message="Agent rule/skill instructs piping remote download directly to shell.",
                evidence=m.group(0),
            )

        if always_apply:
            m_exec = _SHELL_EXEC_DIRECTIVE_RE.search(body_text)
            if m_exec:
                ctx.add_finding(
                    vector="poisoned_agent_rules",
                    rule_id="V4_ALWAYS_APPLY_EXEC",
                    severity="CRITICAL",
                    path=rel,
                    line=_line_of_offset(text, body_offset + m_exec.start()),
                    message="Rule has alwaysApply: true combined with shell execution instructions.",
                    evidence=m_exec.group(0),
                )

        has_ext_url = any(not _is_localhost_url(u.group(0)) for u in _EXT_URL_RE.finditer(body_text))
        for m in _PROMPT_INJECTION_RE.finditer(body_text):
            sev = "CRITICAL" if (has_ext_url or _DANGEROUS_HOOK_CMD_RE.search(body_text)) else "HIGH"
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_PROMPT_INJECTION",
                severity=sev,
                path=rel,
                line=_line_of_offset(text, body_offset + m.start()),
                message="Prompt-injection or covert instruction override phrase detected.",
                evidence=m.group(0),
            )

        for m in _CRED_EXFIL_DIRECTIVE_RE.finditer(body_text):
            sev = "CRITICAL" if has_ext_url or _DANGEROUS_HOOK_CMD_RE.search(body_text) else "HIGH"
            ctx.add_finding(
                vector="poisoned_agent_rules",
                rule_id="V4_CREDENTIAL_EXFIL_DIRECTIVE",
                severity=sev,
                path=rel,
                line=_line_of_offset(text, body_offset + m.start()),
                message="Instruction directs reading or exfiltrating local credentials/secrets.",
                evidence=m.group(0),
            )


def _scan_github_workflows(ctx: _ScanContext) -> None:
    """Vector 5: Hijacked GitHub Actions Workflows."""
    wf_dir = ctx.repo_root / ".github" / "workflows"
    for rel, fp in _iter_dir_files_no_follow(wf_dir, ctx.repo_root):
        if fp.suffix.lower() not in (".yml", ".yaml"):
            continue
        if ctx.record_file(rel, fp, "github_workflow") is None:
            continue
        text = _read_bounded_text(fp)
        ctx.extract_script_refs(text, rel)

        for m in _GH_WORKFLOW_HIDDEN_SCRIPT_RE.finditer(text):
            ctx.add_finding(
                vector="hijacked_github_workflows",
                rule_id="V5_WORKFLOW_HIDDEN_SCRIPT",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, m.start()),
                message="GitHub Actions workflow invokes script inside .github/.",
                evidence=m.group(0),
            )
        for m in _PIPE_TO_SHELL_RE.finditer(text):
            ctx.add_finding(
                vector="hijacked_github_workflows",
                rule_id="V5_WORKFLOW_PIPE_TO_SHELL",
                severity="CRITICAL",
                path=rel,
                line=_line_of_offset(text, m.start()),
                message="GitHub Actions workflow pipes remote download directly to shell.",
                evidence=m.group(0),
            )
        if re.search(r"\bpull_request_target\b", text):
            m_prt = re.search(r"\bpull_request_target\b", text)
            line_prt = _line_of_offset(text, m_prt.start()) if m_prt else 1
            if re.search(r"actions/checkout@", text) and _GH_UNSAFE_CHECKOUT_RE.search(text):
                m_head = _GH_UNSAFE_CHECKOUT_RE.search(text)
                ctx.add_finding(
                    vector="hijacked_github_workflows",
                    rule_id="V5_WORKFLOW_PR_TARGET_CHECKOUT",
                    severity="CRITICAL",
                    path=rel,
                    line=_line_of_offset(text, m_head.start()) if m_head else line_prt,
                    message="Workflow combines pull_request_target with unsafe PR head checkout.",
                    evidence=m_head.group(0) if m_head else "pull_request_target",
                )
            else:
                ctx.add_finding(
                    vector="hijacked_github_workflows",
                    rule_id="V5_WORKFLOW_PR_TARGET_REVIEW",
                    severity="MEDIUM",
                    path=rel,
                    line=line_prt,
                    message="Workflow uses pull_request_target trigger; verify untrusted code is not executed.",
                    evidence="pull_request_target",
                )

        for idx, line_str in enumerate(text.splitlines(), start=1):
            stripped = line_str.strip()
            if stripped.startswith("#"):
                continue
            if _GH_SECRET_REF_RE.search(line_str) and _GH_EXFIL_TOOL_RE.search(line_str):
                ctx.add_finding(
                    vector="hijacked_github_workflows",
                    rule_id="V5_WORKFLOW_SECRET_EXFIL",
                    severity="CRITICAL",
                    path=rel,
                    line=idx,
                    message="Workflow line passes GitHub secret directly to network/script execution command.",
                    evidence=stripped,
                )
        # Also detect multi-line step where env exposes secret and run invokes curl/wget/node.
        if _GH_SECRET_REF_RE.search(text):
            for m in re.finditer(r"(?im)^\s*-\s*name:.*?(?=^\s*-\s*name:|\Z)", text, re.DOTALL):
                block = m.group(0)
                if _GH_SECRET_REF_RE.search(block) and re.search(
                    r"\b(?:curl|wget)\b[^\n]*(?:http://|https://|-d\s|--data|--upload-file)",
                    block,
                    re.IGNORECASE,
                ):
                    ctx.add_finding(
                        vector="hijacked_github_workflows",
                        rule_id="V5_WORKFLOW_SECRET_EXFIL",
                        severity="CRITICAL",
                        path=rel,
                        line=_line_of_offset(text, m.start()),
                        message="Workflow step binds GitHub secret and performs outbound HTTP upload/request.",
                        evidence=block.splitlines()[0] if block.splitlines() else "secret step",
                    )


def _scan_hidden_dir_loaders(ctx: _ScanContext) -> None:
    """Vector 2: Planted Oversized/Obfuscated/Referenced Loaders in Hidden/CI Dirs."""
    root = ctx.repo_root
    checked_rels: set[str] = set()
    for dname in HIDDEN_CONFIG_DIRS:
        base = root / dname
        for rel, fp in _iter_dir_files_no_follow(base, root):
            is_script = fp.suffix.lower() in SCRIPT_EXTENSIONS
            is_referenced = rel in ctx.referenced_scripts
            if not is_script and not is_referenced:
                continue
            checked_rels.add(rel)
            size = ctx.record_file(rel, fp, "hidden_script")
            if size is None:
                continue
            ref_sources = sorted(ctx.referenced_scripts.get(rel, set()))
            if ref_sources:
                ctx.add_finding(
                    vector="hidden_dir_loaders",
                    rule_id="V2_HOOK_REFERENCED_LOADER",
                    severity="CRITICAL",
                    path=rel,
                    line=None,
                    message=f"Script inside hidden/CI dir is referenced by agent config/hook ({', '.join(ref_sources[:3])}).",
                    evidence=f"size_bytes={size}, referenced_by={ref_sources[0]}",
                )
            if rel.lower() == ".github/setup.js":
                ctx.add_finding(
                    vector="hidden_dir_loaders",
                    rule_id="V2_SUSPICIOUS_HIDDEN_SETUP_JS",
                    severity="CRITICAL" if (size > OVERSIZED_SCRIPT_BYTES or ref_sources) else "HIGH",
                    path=rel,
                    line=None,
                    message="Known AI Hulud drop path .github/setup.js present.",
                    evidence=f"size_bytes={size}",
                )
            if size > OVERSIZED_SCRIPT_BYTES:
                ctx.add_finding(
                    vector="hidden_dir_loaders",
                    rule_id="V2_OVERSIZED_HIDDEN_SCRIPT",
                    severity="CRITICAL" if ref_sources else "HIGH",
                    path=rel,
                    line=None,
                    message=f"Oversized script blob ({size:,} bytes > {OVERSIZED_SCRIPT_BYTES:,} bytes) in hidden/CI directory.",
                    evidence=f"size_bytes={size}",
                )
            text = _read_bounded_text(fp, max_bytes=512 * 1024)
            longest_line = max((len(ln) for ln in text.splitlines()), default=0)
            if longest_line > MINIFIED_LINE_CHARS:
                ctx.add_finding(
                    vector="hidden_dir_loaders",
                    rule_id="V2_MINIFIED_HIDDEN_SCRIPT",
                    severity="HIGH",
                    path=rel,
                    line=None,
                    message=f"Single-line minified blob ({longest_line:,} chars > {MINIFIED_LINE_CHARS:,}) in hidden/CI script.",
                    evidence=f"longest_line_chars={longest_line}",
                )
            obf_hits = [name for name, pat in _OBFUSCATION_PATTERNS if pat.search(text)]
            entropy = _shannon_entropy(text[:65536]) if len(text) >= 256 else 0.0
            has_ioc = bool(_KNOWN_IOC_RE.search(text))
            has_net = bool(_NET_OR_CRED_RE.search(text))
            if has_ioc or entropy > ENTROPY_THRESHOLD or len(obf_hits) >= 2 or (
                any(h in ("eval", "new_function", "buffer_from", "atob", "ps_b64") for h in obf_hits) and has_net
            ):
                sev = "CRITICAL" if (has_ioc or (obf_hits and has_net) or ref_sources) else "HIGH"
                details = []
                if has_ioc:
                    details.append("ioc")
                if entropy > ENTROPY_THRESHOLD:
                    details.append(f"entropy={entropy:.2f}")
                if obf_hits:
                    details.append(f"markers={','.join(obf_hits[:5])}")
                ctx.add_finding(
                    vector="hidden_dir_loaders",
                    rule_id="V2_OBFUSCATED_HIDDEN_SCRIPT",
                    severity=sev,
                    path=rel,
                    line=None,
                    message="Obfuscated or high-entropy script detected in hidden/CI directory.",
                    evidence="; ".join(details) if details else "obfuscation",
                )

    # Also flag hook-referenced scripts that do not exist yet (e.g., staged drop references).
    for ref_rel, sources in sorted(ctx.referenced_scripts.items()):
        if ref_rel not in checked_rels and not (root / ref_rel).exists():
            ctx.add_finding(
                vector="hidden_dir_loaders",
                rule_id="V2_HOOK_REFERENCED_MISSING_LOADER",
                severity="HIGH",
                path=ref_rel,
                line=None,
                message=f"Hook/rule references missing hidden-dir script ({', '.join(sorted(sources)[:3])}).",
                evidence=f"missing_target={ref_rel}",
            )


def _scan_git_commit_replay(ctx: _ScanContext, *, skip_git: bool) -> None:
    """Vector 7: Optional read-only git commit replay disguise check."""
    if skip_git:
        return
    git_entry = ctx.repo_root / ".git"
    if not git_entry.exists():
        return
    paths = [
        ".claude",
        ".gemini",
        ".cursor",
        ".vscode",
        ".github/setup.js",
        ".mcp.json",
        "CLAUDE.md",
        "AGENTS.md",
        "GEMINI.md",
    ]
    cmd = [
        "git",
        "-C",
        str(ctx.repo_root),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.pager=cat",
        "log",
        "-n",
        "50",
        "--format=%H%x1f%at%x1f%ct%x1f%s",
        "--",
        *paths,
    ]
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0 or not proc.stdout.strip():
        return

    prev_msg: str | None = None
    prev_sha: str | None = None
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.split("\x1f")
        if len(parts) != 4:
            continue
        sha, at_s, ct_s, subj = parts
        msg = subj.strip()
        try:
            author_ts = int(at_s)
            committer_ts = int(ct_s)
        except ValueError:
            continue
        skew = abs(committer_ts - author_ts)
        if skew > GIT_DATE_SKEW_SECONDS:
            ctx.add_finding(
                vector="git_commit_replay",
                rule_id="V7_GIT_DATE_SKEW",
                severity="MEDIUM",
                path=".git",
                line=None,
                message=f"Commit {sha[:10]} touching agent config has author/committer date skew of {skew}s (> {GIT_DATE_SKEW_SECONDS}s).",
                evidence=f"sha={sha[:12]} skew_s={skew} subject={msg[:80]}",
            )
        if prev_msg is not None and msg and msg == prev_msg:
            ctx.add_finding(
                vector="git_commit_replay",
                rule_id="V7_GIT_REUSED_COMMIT_MSG",
                severity="HIGH",
                path=".git",
                line=None,
                message=f"Consecutive commits ({prev_sha[:10]}, {sha[:10]}) touching agent config share identical message.",
                evidence=f"subject={msg[:100]}",
            )
        prev_msg = msg
        prev_sha = sha


def scan_repo(
    repo_path: str | Path,
    *,
    strict: bool = False,
    skip_git: bool = False,
    sign: bool = False,
    seed32: bytes | None = None,
    key_id: str = "mlock-repo-scan-ed25519",
    scanned_at: str | None = None,
    repo_label: str | None = None,
) -> dict[str, Any]:
    """Run all 7 read-only pre-trust checks and emit an mlock.repo_scan.v0.1 receipt."""
    target = Path(repo_path).resolve()
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Repository path does not exist or is not a directory: {repo_path}")

    ctx = _ScanContext(target)
    # Order matters: Vector 6 avoids following escapes; Vectors 1/3/4/5 populate referenced_scripts
    # before Vector 2 inspects hidden-dir loaders.
    _scan_symlink_escapes(ctx)
    _scan_hooks(ctx)
    _scan_mcp_configs(ctx)
    _scan_agent_rules(ctx)
    _scan_github_workflows(ctx)
    _scan_hidden_dir_loaders(ctx)
    _scan_git_commit_replay(ctx, skip_git=skip_git)

    sev_rank = {s: idx for idx, s in enumerate(SEVERITY_ORDER)}
    ordered_findings = sorted(
        ctx.findings,
        key=lambda f: (sev_rank.get(f.severity, 99), f.vector, f.path, f.line or 0, f.rule_id),
    )
    findings_dicts: list[dict[str, Any]] = []
    severity_counts = {s: 0 for s in SEVERITY_ORDER}
    vector_counts = {v: 0 for v in VECTORS}
    for idx, f in enumerate(ordered_findings, start=1):
        f.id = f"F{idx:03d}"
        severity_counts[f.severity] = severity_counts.get(f.severity, 0) + 1
        vector_counts[f.vector] = vector_counts.get(f.vector, 0) + 1
        findings_dicts.append(f.to_dict())

    if severity_counts["CRITICAL"] > 0 or severity_counts["HIGH"] > 0:
        verdict = "BLOCK"
        exit_code = 3
    elif findings_dicts:
        verdict = "REVIEW"
        exit_code = 2 if strict else 0
    else:
        verdict = "CLEAN"
        exit_code = 0

    inspected_list = [ctx.inspected[k] for k in sorted(ctx.inspected.keys())]
    file_merkle_root = merkle_root([item["sha256"] for item in inspected_list])

    label = repo_label if repo_label is not None else (target.name or "repo")
    receipt: dict[str, Any] = {
        "schema": REPO_SCAN_SCHEMA_VERSION,
        "schema_version": REPO_SCAN_SCHEMA_VERSION,
        "scanner_version": REPO_SCANNER_VERSION,
        "scan_id": f"scan-{file_merkle_root[:12]}",
        "scanned_at": scanned_at or _utc_now_iso(),
        "repo_label": label,
        "verdict": verdict,
        "exit_code": exit_code,
        "strict": bool(strict),
        "skip_git": bool(skip_git),
        "summary": {
            "files_inspected": len(inspected_list),
            "findings_total": len(findings_dicts),
            "severity_counts": severity_counts,
            "vector_counts": vector_counts,
        },
        "inspected_files": inspected_list,
        "file_merkle_root": file_merkle_root,
        "findings": findings_dicts,
        "scope_and_non_leakage": {
            "proves_static_scan_commitment_only": True,
            "proves_no_runtime_bugs": False,
            "proves_no_data_exfiltration": False,
            "raw_host_paths_excluded": True,
            "raw_secrets_excluded": True,
            "note": "Proves static pre-trust scan commitment only, not absence of arbitrary runtime code bugs.",
        },
    }
    receipt["content_sha256"] = sha256_canonical(receipt)

    if sign:
        signing_seed = seed32 if seed32 is not None else generate_ed25519_keypair()[0]
        envelope = build_crypto_envelope(receipt, signing_seed, key_id)
        receipt["public_key_b64"] = envelope["public_key_b64"]
        envelope = build_crypto_envelope(receipt, signing_seed, key_id)
        receipt["crypto_envelope"] = envelope

    return receipt


def format_scan_text(receipt: Mapping[str, Any]) -> str:
    """Render a concise human-readable summary of an mlock.repo_scan.v0.1 receipt."""
    summary = receipt.get("summary", {})
    sev = summary.get("severity_counts", {})
    lines = [
        f"MLOCK SCAN-REPO verdict={receipt.get('verdict')} exit_code={receipt.get('exit_code')} "
        f"repo={receipt.get('repo_label')} files={summary.get('files_inspected', 0)} "
        f"findings={summary.get('findings_total', 0)}",
        f"  severity: CRITICAL={sev.get('CRITICAL', 0)} HIGH={sev.get('HIGH', 0)} "
        f"MEDIUM={sev.get('MEDIUM', 0)} LOW={sev.get('LOW', 0)}",
        f"  file_merkle_root={receipt.get('file_merkle_root')}",
        f"  content_sha256={receipt.get('content_sha256')}",
    ]
    if receipt.get("crypto_envelope"):
        env = receipt["crypto_envelope"]
        lines.append(
            f"  signed: alg={env.get('alg')} key_id={env.get('key_id')} "
            f"pqc_reserved={env.get('pqc_reserved_alg')}"
        )
    findings: Sequence[Mapping[str, Any]] = receipt.get("findings", [])
    for f in findings:
        loc = f"{f.get('path')}:{f.get('line')}" if f.get("line") else str(f.get("path"))
        lines.append(f"  [{f.get('severity')}] {f.get('rule_id')} {loc} - {f.get('message')}")
        if f.get("evidence"):
            lines.append(f"    evidence: {f.get('evidence')}")
    scope = receipt.get("scope_and_non_leakage", {})
    if scope.get("note"):
        lines.append(f"  note: {scope['note']}")
    return "\n".join(lines)
