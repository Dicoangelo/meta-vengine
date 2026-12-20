"""Hardened SIGTHRASH v2 cycle detector and 4-stage external normalizer.

Pure Python 3.10+ stdlib only. Defeats Round 2 adversarial evasion vectors:
whitespace/flag jitter, JSON/flag reordering, symlink/hardlink/glob aliasing,
A -> B -> A write-revert cycles, sliding-window slice re-reads, and
timestamp/UUID/ANSI/comment output salting.
"""

from __future__ import annotations

import ast
import glob
import hashlib
import io
import os
import re
import shlex
import tokenize
import uuid
from collections import OrderedDict, deque
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from mlock.crypto import canonicalize_jcs, merkle_root, sha256_bytes, sha256_canonical
from mlock.spec import SigthrashAlert, format_inode_ref, utc_now_iso

ALLOWLISTED_SHELL_VERBS: frozenset[str] = frozenset(
    {
        "cat",
        "sed",
        "head",
        "tail",
        "grep",
        "rg",
        "ls",
        "find",
        "git",
        "pytest",
        "npm",
        "cargo",
    }
)

OPAQUE_WRAPPERS: frozenset[str] = frozenset({"eval", "exec", "source"})
OPAQUE_INTERPRETER_FLAGS: dict[str, frozenset[str]] = {
    "bash": frozenset({"-c"}),
    "sh": frozenset({"-c"}),
    "zsh": frozenset({"-c"}),
    "dash": frozenset({"-c"}),
    "ksh": frozenset({"-c"}),
    "python": frozenset({"-c"}),
    "python3": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval"}),
    "perl": frozenset({"-e", "-E"}),
    "ruby": frozenset({"-e"}),
}

_SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|`]|\$\()")
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07)")
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_PTR_RE = re.compile(r"\b0x[0-9a-fA-F]{4,}\b")
_LINE_PREFIX_RE = re.compile(r"(?m)^\s*\d+(?:\t|:\s?)")
_GENERIC_COMMENT_RE = re.compile(r"(?m)(?:^|\s)(?:#|//).*$")
_GLOB_CHARS_RE = re.compile(r"[*?\[]")
_SED_RANGE_RE = re.compile(r"^(\d+),(\d+)p$")
_SED_SINGLE_RE = re.compile(r"^(\d+)p$")
_SHORT_NUM_FLAG_RE = re.compile(r"^-([nABCmL])(\d+)$")
_ALPHA_CLUSTER_RE = re.compile(r"^-([a-zA-Z]{2,})$")
_DASH_NUM_RE = re.compile(r"^-(\d+)$")

_FLAG_ALIASES: dict[str, str] = {
    "--line-number": "-n",
    "--number": "-n",
    "--recursive": "-r",
    "--dereference-recursive": "-r",
    "--ignore-case": "-i",
    "--with-filename": "-H",
    "--no-filename": "-h",
    "--files-with-matches": "-l",
    "--invert-match": "-v",
    "--extended-regexp": "-E",
    "--fixed-strings": "-F",
    "--lines": "-n",
    "--quiet": "-q",
    "--silent": "-q",
    "--verbose": "-v",
    "--long": "-l",
    "--all": "-a",
}

_STRIPPED_EXACT_FLAGS: frozenset[str] = frozenset(
    {
        "--color",
        "--colour",
        "--no-color",
        "--no-colour",
        "--no-pager",
        "--no-heading",
        "--heading",
        "--pretty",
        "--line-buffered",
        "--column",
        "--no-column",
        "--byte-offset",
        "-H",
        "-h",
    }
)

_STRIPPED_PREFIX_FLAGS: tuple[str, ...] = (
    "--color=",
    "--colour=",
    "--pager=",
    "--tb=",
)

_FLAGS_WITH_VALUE: frozenset[str] = frozenset(
    {"-n", "-A", "-B", "-C", "-m", "-L", "-e", "-f", "-t", "-g", "--glob", "--max-count"}
)

_SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".venv", "venv"}
)

_URL_PATH_KEYS: tuple[str, ...] = ("url", "uri", "href", "endpoint")
_FILE_PATH_KEYS: tuple[str, ...] = (
    "path",
    "file",
    "file_path",
    "filepath",
    "target",
    "target_file",
    "filename",
    "paths",
    "files",
)


def _strip_python_comments(text: str) -> str:
    """Strip Python AST comments via tokenize when text is valid Python syntax."""
    try:
        ast.parse(text)
    except SyntaxError:
        return _GENERIC_COMMENT_RE.sub("", text)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError):
        return _GENERIC_COMMENT_RE.sub("", text)
    filtered = [tok for tok in tokens if tok.type != tokenize.COMMENT]
    rebuilt_lines: dict[int, list[str]] = {}
    for tok in filtered:
        if tok.type in (tokenize.ENCODING, tokenize.ENDMARKER, tokenize.NL, tokenize.NEWLINE):
            continue
        if tok.type in (tokenize.INDENT, tokenize.DEDENT):
            continue
        line_no = tok.start[0]
        piece = tok.string.strip()
        if piece:
            rebuilt_lines.setdefault(line_no, []).append(piece)
    return "\n".join(" ".join(rebuilt_lines[k]) for k in sorted(rebuilt_lines))


def normalize_text_for_hash(text: str, *, is_python: bool = False) -> str:
    """Normalize text for comment-stripped workspace content hashing."""
    stripped = _strip_python_comments(text) if is_python else _GENERIC_COMMENT_RE.sub("", text)
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    return "\n".join(lines)


def normalize_output_for_simhash(text: str) -> str:
    """Strip ANSI codes, timestamps, UUIDs, hex pointers, line prefixes, and comments."""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _ISO_TS_RE.sub("", cleaned)
    cleaned = _UUID_RE.sub("", cleaned)
    cleaned = _HEX_PTR_RE.sub("", cleaned)
    cleaned = _LINE_PREFIX_RE.sub("", cleaned)
    cleaned = _strip_python_comments(cleaned)
    tokens = re.findall(r"[A-Za-z0-9_./:-]+", cleaned.lower())
    return " ".join(tokens)


def simhash_64(text: str, *, shingle_size: int = 5) -> int:
    """Compute a deterministic 64-bit SimHash over normalized token 5-shingles."""
    norm = normalize_output_for_simhash(text)
    tokens = norm.split()
    if not tokens:
        return 0
    if len(tokens) < shingle_size:
        shingles = {" ".join(tokens)}
    else:
        shingles = {
            " ".join(tokens[i : i + shingle_size])
            for i in range(len(tokens) - shingle_size + 1)
        }
    weights = [0] * 64
    for shingle in sorted(shingles):
        digest = hashlib.blake2b(shingle.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest, "big")
        for bit in range(64):
            if (val >> bit) & 1:
                weights[bit] += 1
            else:
                weights[bit] -= 1
    out = 0
    for bit, w in enumerate(weights):
        if w > 0:
            out |= 1 << bit
    return out


def hamming_distance_64(left: int, right: int) -> int:
    """Return bit Hamming distance between two 64-bit SimHash values."""
    return ((left ^ right) & 0xFFFFFFFFFFFFFFFF).bit_count()


def simhash_band_16(value: int) -> int:
    """Return top 16-bit band of a 64-bit SimHash for exact cycle keys."""
    return (value >> 48) & 0xFFFF


def canonicalize_url(raw_url: str) -> str:
    """Canonicalize URL: lowercase scheme/host, strip fragment and utm_*, sort query keys."""
    parts = urlsplit(raw_url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    if parts.username:
        auth = parts.username
        if parts.password:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    query_items = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    query_items.sort()
    query = urlencode(query_items, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def interval_jaccard(
    left: tuple[int, int] | None,
    right: tuple[int, int] | None,
) -> float:
    """Compute Jaccard overlap between two half-open line intervals [a, b)."""
    if left is None and right is None:
        return 1.0
    if left is None or right is None:
        return 0.0
    a1, b1 = left
    a2, b2 = right
    len1 = max(0, b1 - a1)
    len2 = max(0, b2 - a2)
    if len1 == 0 and len2 == 0:
        return 1.0
    inter = max(0, min(b1, b2) - max(a1, a2))
    union = len1 + len2 - inter
    if union <= 0:
        return 0.0
    return inter / union


def _resolve_single_path(raw_path: str, cwd: Path) -> tuple[str | None, str, str]:
    """Return (inode_ref_or_none, canonical_id, real_path) for one local path."""
    expanded = os.path.expanduser(raw_path)
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    real = os.path.realpath(str(candidate))
    try:
        st = os.stat(real)
        ino_ref = format_inode_ref(st.st_dev, st.st_ino)
        return ino_ref, f"ino:{ino_ref}", real
    except OSError:
        norm = os.path.normpath(real)
        return None, f"path:{norm}", norm


def resolve_path_inodes(raw_path: str, *, cwd: str | Path | None = None) -> list[str]:
    """Expand globs/symlinks/hardlinks and return sorted unique 'st_dev:st_ino' refs."""
    base = Path(cwd) if cwd is not None else Path.cwd()
    expanded = os.path.expanduser(raw_path)
    if _GLOB_CHARS_RE.search(expanded):
        pattern = expanded if os.path.isabs(expanded) else str(base / expanded)
        matches = sorted(glob.glob(pattern, recursive=True))
        inodes: set[str] = set()
        for match in matches:
            ino_ref, _, _ = _resolve_single_path(match, base)
            if ino_ref is not None:
                inodes.add(ino_ref)
        return sorted(inodes)
    ino_ref, _, _ = _resolve_single_path(expanded, base)
    return [ino_ref] if ino_ref is not None else []


@dataclass(frozen=True)
class ResourceIdentity:
    """OS-level canonical resource identity for a file, glob, or URL."""

    canonical_id: str
    inode_refs: tuple[str, ...] = ()
    interval: tuple[int, int] | None = None
    real_paths: tuple[str, ...] = ()


def resolve_resource_identity(
    targets: Sequence[str],
    *,
    cwd: str | Path | None = None,
    interval: tuple[int, int] | None = None,
) -> ResourceIdentity:
    """Resolve one or more file paths, globs, or URLs into a canonical identity."""
    if not targets:
        return ResourceIdentity(canonical_id="none", interval=interval)
    base = Path(cwd) if cwd is not None else Path.cwd()
    ids: set[str] = set()
    inodes: set[str] = set()
    real_paths: set[str] = set()
    for raw in targets:
        if not raw:
            continue
        if raw.startswith(("http://", "https://")):
            ids.add(f"url:{canonicalize_url(raw)}")
            continue
        expanded = os.path.expanduser(raw)
        if _GLOB_CHARS_RE.search(expanded):
            pattern = expanded if os.path.isabs(expanded) else str(base / expanded)
            matches = sorted(glob.glob(pattern, recursive=True))
            if not matches:
                ids.add(f"glob:{os.path.normpath(pattern)}")
                continue
            for match in matches:
                ino_ref, cid, real = _resolve_single_path(match, base)
                ids.add(cid)
                real_paths.add(real)
                if ino_ref is not None:
                    inodes.add(ino_ref)
        else:
            ino_ref, cid, real = _resolve_single_path(expanded, base)
            ids.add(cid)
            real_paths.add(real)
            if ino_ref is not None:
                inodes.add(ino_ref)
    if not ids:
        return ResourceIdentity(canonical_id="none", interval=interval)
    sorted_ids = sorted(ids)
    canonical_id = sorted_ids[0] if len(sorted_ids) == 1 else f"set:[{','.join(sorted_ids)}]"
    return ResourceIdentity(
        canonical_id=canonical_id,
        inode_refs=tuple(sorted(inodes)),
        interval=interval,
        real_paths=tuple(sorted(real_paths)),
    )


def _split_and_normalize_flags(
    verb: str,
    raw_tokens: Sequence[str],
) -> tuple[list[str], list[str], tuple[int, int] | None, bool]:
    """Split bundled flags, normalize aliases, strip presentation flags, and extract slice."""
    flags: list[str] = []
    positionals: list[str] = []
    interval: tuple[int, int] | None = None
    is_mutating = verb == "sed" and any(
        tok == "-i" or tok.startswith("-i") or tok == "--in-place" for tok in raw_tokens
    )
    i = 0
    after_double_dash = False
    while i < len(raw_tokens):
        tok = raw_tokens[i]
        if after_double_dash:
            positionals.append(tok)
            i += 1
            continue
        if tok == "--":
            after_double_dash = True
            i += 1
            continue
        if tok.startswith("--"):
            if tok in _STRIPPED_EXACT_FLAGS or tok.startswith(_STRIPPED_PREFIX_FLAGS):
                i += 1
                continue
            if "=" in tok:
                opt, val = tok.split("=", 1)
                norm_opt = _FLAG_ALIASES.get(opt, opt)
                if verb in ("head", "tail") and norm_opt == "-n" and val.isdigit():
                    n_val = int(val)
                    interval = (1, n_val + 1) if verb == "head" else (-n_val, 0)
                    i += 1
                    continue
                if norm_opt in _STRIPPED_EXACT_FLAGS:
                    i += 1
                    continue
                flags.append(f"{norm_opt}={val}")
                i += 1
                continue
            norm_opt = _FLAG_ALIASES.get(tok, tok)
            if verb in ("head", "tail") and norm_opt == "-n" and i + 1 < len(raw_tokens):
                val = raw_tokens[i + 1]
                if val.isdigit():
                    n_val = int(val)
                    interval = (1, n_val + 1) if verb == "head" else (-n_val, 0)
                    i += 2
                    continue
            if verb in ("cat", "grep", "rg") and norm_opt == "-n":
                i += 1
                continue
            if norm_opt in _STRIPPED_EXACT_FLAGS:
                i += 1
                continue
            if norm_opt == "-q" and verb == "pytest":
                i += 1
                continue
            flags.append(norm_opt)
            if norm_opt in _FLAGS_WITH_VALUE and i + 1 < len(raw_tokens):
                flags[-1] = f"{norm_opt}={raw_tokens[i + 1]}"
                i += 2
                continue
            i += 1
            continue
        dash_num = _DASH_NUM_RE.match(tok)
        if dash_num and verb in ("head", "tail"):
            n_val = int(dash_num.group(1))
            interval = (1, n_val + 1) if verb == "head" else (-n_val, 0)
            i += 1
            continue
        short_num = _SHORT_NUM_FLAG_RE.match(tok)
        if short_num:
            flag_ch = f"-{short_num.group(1)}"
            num_val = short_num.group(2)
            if verb in ("head", "tail") and flag_ch == "-n":
                n_val = int(num_val)
                interval = (1, n_val + 1) if verb == "head" else (-n_val, 0)
            else:
                flags.append(f"{flag_ch}={num_val}")
            i += 1
            continue
        alpha_cluster = _ALPHA_CLUSTER_RE.match(tok)
        if alpha_cluster:
            expanded_chars = sorted(f"-{ch}" for ch in alpha_cluster.group(1))
            for ch_flag in expanded_chars:
                if verb in ("cat", "grep", "rg", "sed") and ch_flag == "-n":
                    continue
                if ch_flag in _STRIPPED_EXACT_FLAGS:
                    continue
                flags.append(ch_flag)
            i += 1
            continue
        if tok.startswith("-") and len(tok) == 2:
            if verb in ("cat", "grep", "rg", "sed") and tok == "-n":
                i += 1
                continue
            if verb in ("head", "tail") and tok == "-n" and i + 1 < len(raw_tokens):
                val = raw_tokens[i + 1]
                if val.isdigit():
                    n_val = int(val)
                    interval = (1, n_val + 1) if verb == "head" else (-n_val, 0)
                    i += 2
                    continue
            if verb == "pytest" and tok in ("-q", "-v"):
                i += 1
                continue
            if tok in _STRIPPED_EXACT_FLAGS:
                i += 1
                continue
            flags.append(tok)
            if tok in ("-e", "-f", "-t", "-g", "-A", "-B", "-C", "-m", "-L") and i + 1 < len(raw_tokens):
                flags[-1] = f"{tok}={raw_tokens[i + 1]}"
                i += 2
                continue
            i += 1
            continue
        positionals.append(tok)
        i += 1

    if verb == "sed" and positionals:
        expr = positionals[0].strip()
        m_range = _SED_RANGE_RE.match(expr)
        m_single = _SED_SINGLE_RE.match(expr)
        if m_range:
            start, end = int(m_range.group(1)), int(m_range.group(2))
            if end >= start:
                interval = (start, end + 1)
                positionals = positionals[1:]
        elif m_single:
            line = int(m_single.group(1))
            interval = (line, line + 1)
            positionals = positionals[1:]

    flags = sorted(set(flags))
    return flags, positionals, interval, is_mutating


def _extract_interval_from_args(args: Mapping[str, Any]) -> tuple[int, int] | None:
    """Extract half-open [a, b) slice interval from structured tool arguments."""
    start = args.get("start_line", args.get("StartLine", args.get("line_start")))
    end = args.get("end_line", args.get("EndLine", args.get("line_end")))
    if isinstance(start, int) and not isinstance(start, bool):
        if isinstance(end, int) and not isinstance(end, bool) and end >= start:
            return (start, end + 1)
        limit = args.get("limit", args.get("lines"))
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            return (start, start + limit)
    offset = args.get("offset")
    limit = args.get("limit")
    if (
        isinstance(offset, int)
        and not isinstance(offset, bool)
        and isinstance(limit, int)
        and not isinstance(limit, bool)
        and limit > 0
    ):
        return (offset, offset + limit)
    for key in ("range", "slice", "line_range"):
        val = args.get(key)
        if (
            isinstance(val, (list, tuple))
            and len(val) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in val)
        ):
            a, b = int(val[0]), int(val[1])
            if b >= a:
                return (a, b + 1)
    return None


def _extract_targets_from_args(args: Mapping[str, Any]) -> list[str]:
    targets: list[str] = []
    for key in _FILE_PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            targets.append(val.strip())
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    targets.append(item.strip())
    for key in _URL_PATH_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            targets.append(val.strip())
    return targets


@dataclass(frozen=True)
class NormalizedCall:
    """Canonical output of Stages 1-2 of the SIGTHRASH v2 external normalizer."""

    canonical_tool_class: str
    verb: str
    canonical_flags: tuple[str, ...]
    canonical_args_jcs: str
    resource: ResourceIdentity
    is_opaque_exec: bool
    is_test_runner: bool
    is_mutating: bool
    raw_command: str | None = None


def normalize_tool_call(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    cwd: str | Path | None = None,
) -> NormalizedCall:
    """Apply Stage 1 (JCS + shell parser) and Stage 2 (OS resource identity)."""
    safe_args = dict(args) if args is not None else {}
    lower_tool = tool_name.strip().lower()
    raw_cmd = safe_args.get("command") or safe_args.get("cmd") or safe_args.get("CommandLine")
    interval = _extract_interval_from_args(safe_args)
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        cmd_str = " ".join(raw_cmd.strip().split())
        if _SHELL_META_RE.search(cmd_str):
            return NormalizedCall(
                canonical_tool_class="OPAQUE_EXEC",
                verb="opaque",
                canonical_flags=(),
                canonical_args_jcs=canonicalize_jcs({"command": cmd_str}),
                resource=ResourceIdentity(
                    canonical_id=f"opaque:{sha256_bytes(cmd_str.encode('utf-8'))[:16]}",
                    interval=interval,
                ),
                is_opaque_exec=True,
                is_test_runner=False,
                is_mutating=bool(re.search(r"(?:>>?|rm\s|mv\s|sed\s+-i|tee\s)", cmd_str)),
                raw_command=cmd_str,
            )
        try:
            parts = shlex.split(cmd_str)
        except ValueError:
            return NormalizedCall(
                canonical_tool_class="OPAQUE_EXEC",
                verb="opaque",
                canonical_flags=(),
                canonical_args_jcs=canonicalize_jcs({"command": cmd_str}),
                resource=ResourceIdentity(
                    canonical_id=f"opaque:{sha256_bytes(cmd_str.encode('utf-8'))[:16]}",
                    interval=interval,
                ),
                is_opaque_exec=True,
                is_test_runner=False,
                is_mutating=False,
                raw_command=cmd_str,
            )
        if not parts:
            return NormalizedCall(
                canonical_tool_class="OPAQUE_EXEC",
                verb="opaque",
                canonical_flags=(),
                canonical_args_jcs=canonicalize_jcs({"command": ""}),
                resource=ResourceIdentity(canonical_id="none"),
                is_opaque_exec=True,
                is_test_runner=False,
                is_mutating=False,
                raw_command="",
            )
        verb = os.path.basename(parts[0]).lower()
        rest = parts[1:]
        opaque_flags = OPAQUE_INTERPRETER_FLAGS.get(verb)
        if verb in OPAQUE_WRAPPERS or (
            opaque_flags is not None and any(tok in opaque_flags for tok in rest)
        ):
            return NormalizedCall(
                canonical_tool_class="OPAQUE_EXEC",
                verb=verb,
                canonical_flags=(),
                canonical_args_jcs=canonicalize_jcs({"command": cmd_str}),
                resource=ResourceIdentity(
                    canonical_id=f"opaque:{sha256_bytes(cmd_str.encode('utf-8'))[:16]}",
                    interval=interval,
                ),
                is_opaque_exec=True,
                is_test_runner=False,
                is_mutating=False,
                raw_command=cmd_str,
            )
        if verb not in ALLOWLISTED_SHELL_VERBS:
            return NormalizedCall(
                canonical_tool_class="OPAQUE_EXEC",
                verb=verb,
                canonical_flags=(),
                canonical_args_jcs=canonicalize_jcs({"command": cmd_str}),
                resource=ResourceIdentity(
                    canonical_id=f"opaque:{sha256_bytes(cmd_str.encode('utf-8'))[:16]}",
                    interval=interval,
                ),
                is_opaque_exec=True,
                is_test_runner=False,
                is_mutating=verb in ("rm", "mv", "cp", "touch", "mkdir", "tee", "chmod"),
                raw_command=cmd_str,
            )
        flags, positionals, parsed_interval, sed_mut = _split_and_normalize_flags(verb, rest)
        eff_interval = parsed_interval if parsed_interval is not None else interval
        is_test_runner = (
            verb == "pytest"
            or (verb == "cargo" and bool(positionals) and positionals[0] == "test")
            or (
                verb == "npm"
                and (
                    (bool(positionals) and positionals[0] == "test")
                    or (len(positionals) >= 2 and positionals[0] == "run" and positionals[1] == "test")
                )
            )
            or (verb == "git" and bool(positionals) and positionals[0] == "status")
        )
        target_candidates: list[str] = []
        pattern_args: list[str] = []
        if verb in ("cat", "head", "tail", "sed", "ls", "find"):
            target_candidates = list(positionals)
        elif verb in ("grep", "rg"):
            if len(positionals) >= 2:
                pattern_args = [positionals[0]]
                target_candidates = positionals[1:]
            elif positionals:
                pattern_args = [positionals[0]]
        elif verb in ("git", "pytest", "npm", "cargo"):
            base_dir = Path(cwd) if cwd is not None else Path.cwd()
            pattern_args = []
            target_candidates = []
            for p in positionals:
                probe = Path(p) if os.path.isabs(p) else (base_dir / p)
                if probe.exists() or _GLOB_CHARS_RE.search(p):
                    target_candidates.append(p)
                else:
                    pattern_args.append(p)
        if not target_candidates:
            target_candidates = _extract_targets_from_args(safe_args)
        resource = resolve_resource_identity(target_candidates, cwd=cwd, interval=eff_interval)
        if is_test_runner:
            sub = positionals[0] if verb != "pytest" and positionals else ""
            tool_class = f"TEST_RUNNER:{verb}_{sub}" if sub else f"TEST_RUNNER:{verb}"
        else:
            tool_class = f"SHELL_{verb.upper()}"
        is_mut = sed_mut or (
            verb == "git"
            and bool(positionals)
            and positionals[0] in ("checkout", "reset", "revert", "restore", "apply", "rm", "mv", "commit")
        )
        canonical_payload = {
            "tool_class": tool_class,
            "flags": flags,
            "patterns": pattern_args,
            "resource": resource.canonical_id,
        }
        return NormalizedCall(
            canonical_tool_class=tool_class,
            verb=verb,
            canonical_flags=tuple(flags),
            canonical_args_jcs=canonicalize_jcs(canonical_payload),
            resource=resource,
            is_opaque_exec=False,
            is_test_runner=is_test_runner,
            is_mutating=is_mut,
            raw_command=cmd_str,
        )

    targets = _extract_targets_from_args(safe_args)
    resource = resolve_resource_identity(targets, cwd=cwd, interval=interval)
    is_test_runner = lower_tool in ("pytest", "cargo_test", "npm_test", "git_status")
    is_mut = lower_tool in (
        "write_file",
        "edit_file",
        "apply_patch",
        "replace_file_content",
        "multi_replace_file_content",
        "delete_file",
        "patch",
        "write",
        "edit",
        "create_file",
        "append_file",
    )
    scrubbed_args = {
        k: v
        for k, v in safe_args.items()
        if k not in ("start_line", "end_line", "StartLine", "EndLine", "line_start", "line_end")
    }
    if resource.canonical_id != "none":
        for key in _FILE_PATH_KEYS + _URL_PATH_KEYS:
            if key in scrubbed_args:
                scrubbed_args[key] = resource.canonical_id
    tool_class = f"TEST_RUNNER:{lower_tool}" if is_test_runner else lower_tool.upper()
    canonical_payload = {
        "tool_class": tool_class,
        "args": scrubbed_args,
        "resource": resource.canonical_id,
    }
    return NormalizedCall(
        canonical_tool_class=tool_class,
        verb=lower_tool,
        canonical_flags=(),
        canonical_args_jcs=canonicalize_jcs(canonical_payload),
        resource=resource,
        is_opaque_exec=False,
        is_test_runner=is_test_runner,
        is_mutating=is_mut,
    )


def brent_cycle_detect(window: Sequence[Hashable]) -> tuple[int, int] | None:
    """Detect a repeated contiguous suffix cycle using Brent's power-of-two algorithm.

    Returns (cycle_length, start_offset) from the most recent element when at least
    one full period repeats consecutively at the tail of the window, else None.
    """
    n = len(window)
    if n < 2:
        return None
    rev = list(reversed(window))
    power = 1
    lam = 1
    tortoise_idx = 0
    hare_idx = 1
    found = False
    while hare_idx < n:
        if rev[tortoise_idx] == rev[hare_idx]:
            found = True
            break
        if power == lam:
            tortoise_idx = hare_idx
            power *= 2
            lam = 0
        hare_idx += 1
        lam += 1
    if not found or lam <= 0:
        return None
    mu = 0
    t_idx = 0
    h_idx = lam
    while h_idx < n and rev[t_idx] != rev[h_idx]:
        t_idx += 1
        h_idx += 1
        mu += 1
    if mu + 2 * lam <= n and rev[mu : mu + lam] == rev[mu + lam : mu + 2 * lam]:
        return (lam, mu)
    return None


class WorkspaceStateTracker:
    """Computes Merkle root W_t over tracked files' (st_dev, st_ino, norm_sha256)."""

    def __init__(
        self,
        *,
        workspace_root: str | Path | None = None,
        max_seen: int = 1024,
    ) -> None:
        self.workspace_root = Path(workspace_root) if workspace_root is not None else None
        self.max_seen = max_seen
        self.seen_w: OrderedDict[str, None] = OrderedDict()
        self._file_hash_cache: dict[str, tuple[int, int, int, int, int, str]] = {}
        self.last_w_t: str = ""
        self.prior_w_t: str = ""

    def _hash_file(self, path: Path, *, force_refresh: bool = False) -> tuple[int, int, str] | None:
        try:
            real = os.path.realpath(str(path))
            st = os.stat(real)
        except OSError:
            return None
        key = real
        cached = self._file_hash_cache.get(key)
        sig = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        if not force_refresh and cached is not None and cached[:5] == sig:
            return (st.st_dev, st.st_ino, cached[5])
        try:
            raw = Path(real).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        norm = normalize_text_for_hash(raw, is_python=real.endswith(".py"))
        digest = sha256_bytes(norm.encode("utf-8"))
        self._file_hash_cache[key] = (*sig, digest)
        return (st.st_dev, st.st_ino, digest)

    def _iter_workspace_files(self) -> list[Path]:
        if self.workspace_root is None or not self.workspace_root.exists():
            return []
        collected: list[Path] = []
        for root, dirs, files in os.walk(self.workspace_root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_SCAN_DIRS)
            for fname in sorted(files):
                collected.append(Path(root) / fname)
        return collected

    def compute_digest(
        self,
        tracked_files: Sequence[str | Path] | None = None,
        *,
        override_digest: str | None = None,
        force_refresh: bool = False,
    ) -> str:
        """Compute W_t without updating SeenW."""
        if override_digest is not None:
            return override_digest
        files: list[Path]
        if tracked_files is not None:
            files = [Path(p) for p in tracked_files]
        else:
            files = self._iter_workspace_files()
        seen_inodes: dict[tuple[int, int], str] = {}
        for fpath in files:
            entry = self._hash_file(fpath, force_refresh=force_refresh)
            if entry is None:
                continue
            dev, ino, norm_sha = entry
            leaf = sha256_canonical({"st_dev": dev, "st_ino": ino, "norm_sha256": norm_sha})
            seen_inodes[(dev, ino)] = leaf
        ordered_leaves = [seen_inodes[k] for k in sorted(seen_inodes)]
        return merkle_root(ordered_leaves)

    def record_digest(self, digest: str) -> bool:
        """Record digest in bounded LRU SeenW ring. Returns True iff digest was novel."""
        self.prior_w_t = self.last_w_t
        self.last_w_t = digest
        if digest in self.seen_w:
            self.seen_w.move_to_end(digest)
            return False
        self.seen_w[digest] = None
        if len(self.seen_w) > self.max_seen:
            self.seen_w.popitem(last=False)
        return True


@dataclass
class _WindowEntry:
    tool_class: str
    canonical_args_jcs: str
    resource_id: str
    interval: tuple[int, int] | None
    w_t: str
    simhash: int
    raw_sha256: str
    is_opaque_exec: bool
    is_test_runner: bool
    is_mutating: bool


@dataclass
class SigthrashObservation:
    """Result returned by SigthrashMonitor.observe()."""

    normalized: NormalizedCall
    raw_sha256: str
    simhash: int
    min_hamming: int
    max_interval_overlap: float
    workspace_state_digest_t: str
    workspace_state_prior_turn: str
    w_t_in_seen: bool
    verified_progress: bool
    revisit_count: int
    stall_tokens_burned: int
    brent_cycle: tuple[int, int] | None
    escalation_level: str | None
    should_halt: bool
    advisory_injection: str | None
    promote_resource_id: str | None
    alert: SigthrashAlert | None = None


class SigthrashMonitor:
    """Hardened SIGTHRASH v2 monitor with hybrid cycle detection and 3-level ladder."""

    def __init__(
        self,
        session_id: str,
        *,
        window_size: int = 64,
        seen_w_capacity: int = 1024,
        interval_overlap_threshold: float = 0.80,
        simhash_hamming_threshold: int = 6,
        max_stall_tokens: int = 4000,
        workspace_root: str | Path | None = None,
        cwd: str | Path | None = None,
    ) -> None:
        self.session_id = session_id
        self.window_size = window_size
        self.interval_overlap_threshold = interval_overlap_threshold
        self.simhash_hamming_threshold = simhash_hamming_threshold
        self.max_stall_tokens = max_stall_tokens
        self.cwd = Path(cwd) if cwd is not None else (Path(workspace_root) if workspace_root else None)
        self.workspace = WorkspaceStateTracker(
            workspace_root=workspace_root,
            max_seen=seen_w_capacity,
        )
        self._window: deque[_WindowEntry] = deque(maxlen=window_size)
        self._brent_keys: deque[tuple[str, str, str, int]] = deque(maxlen=window_size)
        self._known_working_inodes: set[str] = set()
        self._evicted_resources: set[str] = set()
        self._eviction_reread_counts: dict[str, int] = {}
        self._tested_w_digests: set[str] = set()
        self._last_test_failures: int | None = None
        self.stall_tokens_burned = 0
        self.alerts: list[SigthrashAlert] = []
        self._revert_count = 0

    def notify_compaction_eviction(self, resource_ids: Sequence[str]) -> None:
        """Mark resources evicted by compaction so re-reads trigger PIN_PROMOTE_2."""
        for rid in resource_ids:
            if not rid:
                continue
            self._evicted_resources.add(rid)
            self._known_working_inodes.discard(rid)

    def current_workspace_digest(
        self,
        tracked_files: Sequence[str | Path] | None = None,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Return current workspace Merkle root W_t."""
        return self.workspace.compute_digest(tracked_files, force_refresh=force_refresh)

    def seed_initial_workspace(
        self,
        tracked_files: Sequence[str | Path] | None = None,
        *,
        override_digest: str | None = None,
    ) -> str:
        """Seed SeenW with the initial workspace digest before turn 1."""
        digest = self.workspace.compute_digest(
            tracked_files,
            override_digest=override_digest,
            force_refresh=True,
        )
        self.workspace.record_digest(digest)
        return digest

    def _emit_alert(
        self,
        *,
        escalation_level: str,
        detector: str,
        normalized: NormalizedCall,
        overlap: float,
        hamming: int,
        w_t: str,
        prior_w: str,
        revisit_count: int,
        action_taken: str,
        receipt0_id: str | None = None,
    ) -> SigthrashAlert:
        alert = SigthrashAlert(
            alert_id=f"alert-{self.session_id}-{len(self.alerts):04d}-{uuid.uuid4().hex[:8]}",
            session_id=self.session_id,
            escalation_level=escalation_level,
            detector=detector,
            canonical_tool_class=normalized.canonical_tool_class,
            resource_identity=normalized.resource.canonical_id,
            interval_overlap_jaccard=max(0.0, min(1.0, float(overlap))),
            simhash_64_hamming=max(0, min(64, int(hamming))),
            workspace_state_digest_t=w_t,
            workspace_state_prior_turn=prior_w,
            revisit_count=revisit_count,
            stall_tokens_burned=self.stall_tokens_burned,
            action_taken=action_taken,
            receipt0_id=receipt0_id,
            timestamp_utc=utc_now_iso(),
        )
        self.alerts.append(alert)
        return alert

    def observe(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
        *,
        output: str | bytes = "",
        tokens_burned: int = 0,
        tracked_files: Sequence[str | Path] | None = None,
        workspace_state_digest: str | None = None,
        test_failures: int | None = None,
        force_workspace_refresh: bool = False,
        cwd: str | Path | None = None,
    ) -> SigthrashObservation:
        """Normalize a tool call + result, update SeenW, and run hybrid cycle detection."""
        eff_cwd = cwd if cwd is not None else self.cwd
        normalized = normalize_tool_call(tool_name, args, cwd=eff_cwd)
        raw_bytes = output if isinstance(output, (bytes, bytearray)) else str(output).encode("utf-8")
        output_text = raw_bytes.decode("utf-8", errors="replace")
        raw_sha = sha256_bytes(bytes(raw_bytes))
        sh = simhash_64(output_text) if output_text else 0
        sh_band = simhash_band_16(sh)

        need_refresh = force_workspace_refresh or normalized.is_mutating
        w_t = self.workspace.compute_digest(
            tracked_files,
            override_digest=workspace_state_digest,
            force_refresh=need_refresh,
        )
        prior_w = self.workspace.last_w_t
        was_novel_w = self.workspace.record_digest(w_t)
        w_t_in_seen = not was_novel_w

        # Determine working-set expansion via new (st_dev, st_ino).
        new_inodes = [
            ino for ino in normalized.resource.inode_refs if ino not in self._known_working_inodes
        ]
        eviction_hit_id: str | None = None
        for rid in (normalized.resource.canonical_id, *normalized.resource.inode_refs):
            if rid in self._evicted_resources:
                eviction_hit_id = rid
                break
        if normalized.resource.inode_refs:
            self._known_working_inodes.update(normalized.resource.inode_refs)
        elif normalized.resource.canonical_id not in ("none",):
            pass

        # Determine strict decrease in external test failures.
        test_failure_decreased = False
        if test_failures is not None:
            if self._last_test_failures is not None and test_failures < self._last_test_failures:
                test_failure_decreased = True
            self._last_test_failures = test_failures

        # For TEST_RUNNER, running on a workspace digest not previously tested counts as novel.
        test_w_novel = False
        if normalized.is_test_runner:
            if w_t not in self._tested_w_digests:
                test_w_novel = True
                self._tested_w_digests.add(w_t)

        is_state_revert = bool(
            normalized.is_mutating and w_t_in_seen and prior_w and w_t != prior_w
        )
        if is_state_revert:
            self._revert_count += 1

        verified_progress = (
            was_novel_w
            or (bool(new_inodes) and eviction_hit_id is None and not is_state_revert)
            or test_failure_decreased
            or test_w_novel
        )

        # Count matching non-novel revisits inside the L=64 sliding window.
        prior_matches = 0
        max_overlap = 0.0
        min_hamming = 64
        has_output_signal = bool(output_text)
        res_id = normalized.resource.canonical_id
        iv = normalized.resource.interval

        for prev in self._window:
            same_res = prev.resource_id == res_id and res_id != "none"
            same_w = prev.w_t == w_t
            same_search = (
                normalized.verb not in ("grep", "rg")
                or prev.canonical_args_jcs == normalized.canonical_args_jcs
            )
            overlap = interval_jaccard(iv, prev.interval) if same_res else 0.0
            ham = hamming_distance_64(sh, prev.simhash) if has_output_signal and prev.simhash else 64
            if not has_output_signal and prev.raw_sha256 == raw_sha and same_res and same_search:
                ham = 0
            same_mode = prev.is_mutating == normalized.is_mutating
            if normalized.is_mutating and prev.is_mutating and same_res and same_w:
                prior_matches += 1
                max_overlap = max(max_overlap, 1.0)
                min_hamming = min(min_hamming, ham)
                continue
            if (
                same_res
                and same_w
                and same_mode
                and same_search
                and overlap >= self.interval_overlap_threshold
            ):
                prior_matches += 1
                max_overlap = max(max_overlap, overlap)
                min_hamming = min(min_hamming, ham)
                continue
            if same_res and same_w and normalized.is_opaque_exec and prev.is_opaque_exec:
                prior_matches += 1
                max_overlap = max(max_overlap, 1.0 if prev.interval == iv else overlap)
                min_hamming = min(min_hamming, ham)
                continue
            if (
                has_output_signal
                and same_w
                and same_mode
                and ham <= self.simhash_hamming_threshold
                and prev.simhash
            ):
                if (
                    same_res
                    or normalized.is_opaque_exec
                    or prev.tool_class == normalized.canonical_tool_class
                ):
                    prior_matches += 1
                    max_overlap = max(max_overlap, overlap)
                    min_hamming = min(min_hamming, ham)

        revisit_count = prior_matches + 1 if prior_matches > 0 else 1

        brent_band = 0 if normalized.is_mutating else sh_band
        brent_key = (normalized.canonical_tool_class, res_id, w_t, brent_band)
        self._brent_keys.append(brent_key)
        self._window.append(
            _WindowEntry(
                tool_class=normalized.canonical_tool_class,
                canonical_args_jcs=normalized.canonical_args_jcs,
                resource_id=res_id,
                interval=iv,
                w_t=w_t,
                simhash=sh,
                raw_sha256=raw_sha,
                is_opaque_exec=normalized.is_opaque_exec,
                is_test_runner=normalized.is_test_runner,
                is_mutating=normalized.is_mutating,
            )
        )
        brent_hit = brent_cycle_detect(self._brent_keys)

        # Update stall token counter.
        if was_novel_w or test_failure_decreased or (bool(new_inodes) and eviction_hit_id is None):
            self.stall_tokens_burned = 0
        else:
            self.stall_tokens_burned += max(0, int(tokens_burned))

        # Track eviction-caused re-reads for PIN_PROMOTE_2.
        eviction_reread_n = 0
        if eviction_hit_id is not None and not was_novel_w:
            eviction_reread_n = self._eviction_reread_counts.get(eviction_hit_id, 0) + 1
            self._eviction_reread_counts[eviction_hit_id] = eviction_reread_n

        # TEST_RUNNER exemption: never halt when W_t is novel or test_failures decreases.
        test_runner_exempt = normalized.is_test_runner and (
            was_novel_w or test_w_novel or test_failure_decreased
        )

        # 3-level escalation ladder.
        escalation_level: str | None = None
        detector = "NON_NOVEL_REVISIT"
        action_taken = "ALLOW"
        should_halt = False
        advisory: str | None = None
        promote_id: str | None = None

        halt_evidence = (
            min_hamming <= self.simhash_hamming_threshold
            or max_overlap >= self.interval_overlap_threshold
            or brent_hit is not None
            or normalized.is_opaque_exec
        )
        stall_exceeded = (
            self.stall_tokens_burned >= self.max_stall_tokens and not was_novel_w
        )

        revert_cycle_halt = (
            is_state_revert and w_t_in_seen and brent_hit is not None and self._revert_count >= 3
        )
        if (
            not test_runner_exempt
            and (
                (revisit_count >= 3 and w_t_in_seen and halt_evidence)
                or revert_cycle_halt
                or stall_exceeded
            )
        ):
            escalation_level = "HALT_3"
            should_halt = True
            if stall_exceeded and not (revisit_count >= 3 and w_t_in_seen and halt_evidence):
                detector = "STALL_BUDGET"
            elif brent_hit is not None:
                detector = "EXACT_BRENT"
            elif normalized.is_opaque_exec:
                detector = "OPAQUE_EXEC"
            else:
                detector = "NON_NOVEL_REVISIT"
            action_taken = "HALT_EXECUTION"
            advisory = (
                f"[SIGTHRASH HALT_3 detector={detector}] Repeated non-progress loop on "
                f"{res_id} (revisit={revisit_count}, hamming={min_hamming}, "
                f"overlap={max_overlap:.2f}, stall_tokens={self.stall_tokens_burned})."
            )
        elif eviction_hit_id is not None and eviction_reread_n >= 2 and not was_novel_w:
            escalation_level = "PIN_PROMOTE_2"
            detector = "EVICTION_REREAD"
            action_taken = "PROMOTE_DYNAMIC_PIN"
            promote_id = eviction_hit_id
            advisory = (
                f"[SIGTHRASH PIN_PROMOTE_2] Eviction-caused re-read #{eviction_reread_n} of "
                f"{eviction_hit_id} with zero W_t delta; promoting into DynamicPinSlab."
            )
        elif not test_runner_exempt and (
            is_state_revert
            or (revisit_count == 2 and w_t_in_seen and not verified_progress)
        ):
            escalation_level = "WARN_1"
            detector = "STATE_REVERT" if is_state_revert else (
                "OPAQUE_EXEC" if normalized.is_opaque_exec else "NON_NOVEL_REVISIT"
            )
            action_taken = "INJECT_ADVISORY"
            advisory = (
                f"[SIGTHRASH WARN_1 detector={detector}] Non-progress signal on {res_id} "
                f"(revisit={revisit_count}, W_t_in_seen={w_t_in_seen}). "
                "Verify workspace diff before repeating this call."
            )

        alert: SigthrashAlert | None = None
        if escalation_level is not None:
            alert = self._emit_alert(
                escalation_level=escalation_level,
                detector=detector,
                normalized=normalized,
                overlap=max_overlap,
                hamming=min_hamming,
                w_t=w_t,
                prior_w=prior_w,
                revisit_count=revisit_count,
                action_taken=action_taken,
            )

        return SigthrashObservation(
            normalized=normalized,
            raw_sha256=raw_sha,
            simhash=sh,
            min_hamming=min_hamming,
            max_interval_overlap=max_overlap,
            workspace_state_digest_t=w_t,
            workspace_state_prior_turn=prior_w,
            w_t_in_seen=w_t_in_seen,
            verified_progress=verified_progress,
            revisit_count=revisit_count,
            stall_tokens_burned=self.stall_tokens_burned,
            brent_cycle=brent_hit,
            escalation_level=escalation_level,
            should_halt=should_halt,
            advisory_injection=advisory,
            promote_resource_id=promote_id,
            alert=alert,
        )
