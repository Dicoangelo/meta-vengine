"""Pure-stdlib content-addressed lossless virtual-memory page vault for mlock v0.3.0.

Stores evicted context pages immutably using zlib level-9 compression and SHA-256
content addressing (in-memory dict or durable SQLite WAL file), with exact Merkle
inclusion proofs aligned bit-for-bit with mlock.crypto.merkle_root().
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mlock.crypto import (
    build_crypto_envelope,
    canonicalize_jcs,
    merkle_root,
    sha256_bytes,
    sha256_canonical,
    verify_crypto_envelope,
)
from mlock.spec import JSON_SCHEMA_DRAFT, MlockError

VAULT_PROOF_SCHEMA_VERSION = "mlock.vault_proof.v0.1"
COMPRESSION_ALG = "zlib-9"
_ZLIB_LEVEL = 9
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FAULT_POINTER_RE = re.compile(
    r"^\[MLOCK_PAGE:([0-9a-f]{12})\|seq=(\d+)\|idx=(\d+)\|bytes=(\d+)\|tokens=(\d+)\]$"
)

_HEX64_SCHEMA: dict[str, Any] = {"type": "string", "pattern": r"^[0-9a-f]{64}$"}

_MERKLE_STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["side", "hash"],
    "properties": {
        "side": {"type": "string", "enum": ["left", "right"]},
        "hash": _HEX64_SCHEMA,
    },
}

PAGE_PROOF_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "title": "mlock.vault_proof.v0.1 page proof",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "proof_type",
        "vault_id",
        "session_id",
        "compaction_seq",
        "page_index",
        "page_sha256",
        "raw_bytes",
        "compressed_bytes",
        "compression_alg",
        "payload_kind",
        "token_estimate",
        "fault_pointer",
        "merkle_root",
        "merkle_proof",
    ],
    "properties": {
        "schema_version": {"const": VAULT_PROOF_SCHEMA_VERSION},
        "proof_type": {"const": "PAGE_PROOF"},
        "vault_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "compaction_seq": {"type": "integer", "minimum": 0},
        "page_index": {"type": "integer", "minimum": 0},
        "page_sha256": _HEX64_SCHEMA,
        "raw_bytes": {"type": "integer", "minimum": 0},
        "compressed_bytes": {"type": "integer", "minimum": 0},
        "compression_alg": {"const": COMPRESSION_ALG},
        "payload_kind": {"type": "string", "enum": ["json", "text", "bytes"]},
        "token_estimate": {"type": "integer", "minimum": 0},
        "fault_pointer": {"type": "string", "minLength": 1},
        "merkle_root": _HEX64_SCHEMA,
        "merkle_proof": {"type": "array", "items": _MERKLE_STEP_SCHEMA},
    },
}

VAULT_PROOF_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "title": "mlock.vault_proof.v0.1 session manifest",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "proof_type",
        "vault_id",
        "session_id",
        "total_pages_vaulted",
        "total_raw_bytes",
        "total_compressed_bytes",
        "unique_pages_stored",
        "unique_compressed_bytes",
        "compression_ratio",
        "active_token_reduction_pct",
        "merkle_roots",
        "original_session_sha256",
        "reconstructed_session_sha256",
        "lossless_verified",
        "page_proofs",
        "crypto_envelope",
    ],
    "properties": {
        "schema_version": {"const": VAULT_PROOF_SCHEMA_VERSION},
        "proof_type": {"const": "SESSION_MANIFEST"},
        "vault_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "total_pages_vaulted": {"type": "integer", "minimum": 0},
        "total_raw_bytes": {"type": "integer", "minimum": 0},
        "total_compressed_bytes": {"type": "integer", "minimum": 0},
        "unique_pages_stored": {"type": "integer", "minimum": 0},
        "unique_compressed_bytes": {"type": "integer", "minimum": 0},
        "compression_ratio": {"type": "number", "minimum": 0},
        "active_token_reduction_pct": {"type": "number"},
        "merkle_roots": {"type": "array", "items": _HEX64_SCHEMA},
        "original_session_sha256": _HEX64_SCHEMA,
        "reconstructed_session_sha256": _HEX64_SCHEMA,
        "lossless_verified": {"type": "boolean"},
        "page_proofs": {"type": "array", "items": PAGE_PROOF_JSON_SCHEMA},
        "crypto_envelope": {"type": ["object", "null"]},
    },
}


class PageIntegrityError(MlockError):
    """Raised when a vaulted page fails decompression, SHA-256, or Merkle proof checks."""

    def __init__(
        self,
        message: str,
        *,
        manifest: ReconstructedSession | None = None,
    ) -> None:
        super().__init__(message)
        self.manifest = manifest


def _parse_hex64(value: str) -> bytes:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ValueError(f"Expected 64-char lowercase hex SHA-256 digest, got {value!r}")
    return bytes.fromhex(value)


def _estimate_bytes_tokens(raw_bytes: bytes) -> int:
    if not raw_bytes:
        return 0
    return max(1, (len(raw_bytes) + 3) // 4)


def canonical_jcs_bytes(obj: Any) -> bytes:
    """Serialize any JCS-compatible value into UTF-8 canonical JSON bytes."""
    return canonicalize_jcs(obj).encode("utf-8")


def canonical_page_bytes(page: Any) -> tuple[bytes, str]:
    """Encode a page into deterministic raw bytes and its payload_kind tag.

    Strings are encoded as exact UTF-8 bytes so page digests match
    ContextPage.digest() and mlock.crypto.merkle_root() bit-for-bit.
    Mappings, lists, and other JSON-compatible values use RFC 8785 JCS bytes.
    """
    if isinstance(page, (bytes, bytearray)):
        return bytes(page), "bytes"
    if isinstance(page, str):
        return page.encode("utf-8"), "text"
    return canonical_jcs_bytes(page), "json"


def _decode_page_bytes(raw_bytes: bytes, payload_kind: str) -> Any:
    if payload_kind == "bytes":
        return raw_bytes
    if payload_kind == "text":
        return raw_bytes.decode("utf-8")
    if payload_kind == "json":
        return json.loads(raw_bytes.decode("utf-8"))
    raise PageIntegrityError(f"Unknown vaulted payload_kind: {payload_kind!r}")


def compute_session_sha256(pages: Sequence[Any]) -> str:
    """Compute canonical SHA-256 over an ordered sequence of session pages."""
    return sha256_canonical(list(pages))


def build_merkle_proof(leaf_hashes: Sequence[str], index: int) -> list[dict[str, str]]:
    """Build a domain-separated SHA-256 Merkle inclusion proof matching mlock.crypto.merkle_root.

    Each step contains {"side": "left" | "right", "hash": "<64-hex>"} where hash is the
    sibling node digest at that tree level (leaf nodes are SHA-256(0x00 || digest)).
    """
    if not leaf_hashes:
        raise ValueError("Cannot build Merkle proof for empty leaf list")
    if index < 0 or index >= len(leaf_hashes):
        raise IndexError(f"Merkle leaf index {index} out of range for {len(leaf_hashes)} leaves")

    level = [hashlib.sha256(b"\x00" + _parse_hex64(digest)).digest() for digest in leaf_hashes]
    proof: list[dict[str, str]] = []
    pos = index
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        if pos % 2 == 0:
            sibling = level[pos + 1]
            side = "right"
        else:
            sibling = level[pos - 1]
            side = "left"
        proof.append({"side": side, "hash": sibling.hex()})
        next_level: list[bytes] = []
        for idx in range(0, len(level), 2):
            next_level.append(hashlib.sha256(b"\x01" + level[idx] + level[idx + 1]).digest())
        level = next_level
        pos //= 2
    return proof


def verify_merkle_proof(
    leaf_hash: str,
    proof: Sequence[Mapping[str, Any]],
    expected_root: str,
) -> bool:
    """Verify a Merkle inclusion proof against expected_root using mlock.crypto domain tags."""
    if not isinstance(proof, Sequence) or isinstance(proof, (str, bytes, bytearray)):
        return False
    try:
        current = hashlib.sha256(b"\x00" + _parse_hex64(leaf_hash)).digest()
        expected = _parse_hex64(expected_root)
        for step in proof:
            if not isinstance(step, Mapping):
                return False
            side = step.get("side")
            sib_hex = step.get("hash")
            if not isinstance(sib_hex, str):
                return False
            sibling = _parse_hex64(sib_hex)
            if side == "left":
                current = hashlib.sha256(b"\x01" + sibling + current).digest()
            elif side == "right":
                current = hashlib.sha256(b"\x01" + current + sibling).digest()
            else:
                return False
    except (TypeError, ValueError):
        return False
    return current == expected


def format_fault_pointer(
    page_sha256: str,
    compaction_seq: int,
    page_index: int,
    raw_bytes: int,
    token_estimate: int,
) -> str:
    """Format a compact deterministic page fault pointer referencing a vaulted page."""
    _parse_hex64(page_sha256)
    return (
        f"[MLOCK_PAGE:{page_sha256[:12]}|seq={int(compaction_seq)}"
        f"|idx={int(page_index)}|bytes={int(raw_bytes)}|tokens={int(token_estimate)}]"
    )


def parse_fault_pointer(pointer: str) -> dict[str, Any]:
    """Parse a deterministic [MLOCK_PAGE:...] fault pointer back into structured fields."""
    if not isinstance(pointer, str):
        raise ValueError("Fault pointer must be a string")
    match = _FAULT_POINTER_RE.fullmatch(pointer.strip())
    if not match:
        raise ValueError(f"Invalid MLOCK_PAGE fault pointer: {pointer!r}")
    return {
        "sha256_prefix": match.group(1),
        "compaction_seq": int(match.group(2)),
        "page_index": int(match.group(3)),
        "raw_bytes": int(match.group(4)),
        "token_estimate": int(match.group(5)),
    }


def format_batch_summary_pointer(
    compaction_seq: int,
    total_count: int,
    omitted_count: int,
    batch_merkle_root: str,
    raw_bytes: int,
    token_estimate: int,
) -> str:
    """Format a bounded summary pointer when inline pointers exceed active prompt budget."""
    _parse_hex64(batch_merkle_root)
    return (
        f"[MLOCK_PAGE_SUMMARY|seq={int(compaction_seq)}|count={int(total_count)}"
        f"|omitted={int(omitted_count)}|merkle={batch_merkle_root[:12]}"
        f"|bytes={int(raw_bytes)}|tokens={int(token_estimate)}]"
    )


@dataclass
class VaultPageRecord:
    """Content-addressed metadata record for one vaulted page."""

    page_sha256: str
    raw_bytes: int
    compressed_bytes: int
    payload_kind: str
    token_estimate: int
    compaction_seq: int
    page_index: int
    fault_pointer: str
    deduplicated: bool


@dataclass
class VaultEvictionResult:
    """Output returned by LosslessPageVault.page_out()."""

    vault_id: str
    session_id: str
    compaction_seq: int
    merkle_root: str
    page_hashes: list[str]
    pointers: list[str]
    page_proofs: list[dict[str, Any]]
    records: list[VaultPageRecord]
    raw_bytes: int
    compressed_bytes: int
    unique_new_bytes: int
    tokens_evicted: int
    pointer_tokens: int


@dataclass
class ReconstructedSession:
    """Verified reconstruction output and mlock.vault_proof.v0.1 session manifest."""

    vault_id: str
    session_id: str
    reconstructed_pages: list[Any]
    total_pages_vaulted: int
    total_raw_bytes: int
    total_compressed_bytes: int
    unique_pages_stored: int
    unique_compressed_bytes: int
    compression_ratio: float
    active_token_reduction_pct: float
    merkle_roots: list[str]
    original_session_sha256: str
    reconstructed_session_sha256: str
    lossless_verified: bool
    page_proofs: list[dict[str, Any]]
    schema_version: str = VAULT_PROOF_SCHEMA_VERSION
    proof_type: str = "SESSION_MANIFEST"
    crypto_envelope: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the mlock.vault_proof.v0.1 manifest (excluding reconstructed_pages body)."""
        return {
            "schema_version": self.schema_version,
            "proof_type": self.proof_type,
            "vault_id": self.vault_id,
            "session_id": self.session_id,
            "total_pages_vaulted": int(self.total_pages_vaulted),
            "total_raw_bytes": int(self.total_raw_bytes),
            "total_compressed_bytes": int(self.total_compressed_bytes),
            "unique_pages_stored": int(self.unique_pages_stored),
            "unique_compressed_bytes": int(self.unique_compressed_bytes),
            "compression_ratio": float(self.compression_ratio),
            "active_token_reduction_pct": float(self.active_token_reduction_pct),
            "merkle_roots": list(self.merkle_roots),
            "original_session_sha256": self.original_session_sha256,
            "reconstructed_session_sha256": self.reconstructed_session_sha256,
            "lossless_verified": bool(self.lossless_verified),
            "page_proofs": list(self.page_proofs),
            "crypto_envelope": (
                dict(self.crypto_envelope) if self.crypto_envelope is not None else None
            ),
        }

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        """Sign this manifest with Ed25519 and attach crypto_envelope."""
        env = build_crypto_envelope(self.to_dict(), seed32, key_id)
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        """Verify crypto_envelope against a pinned base64 Ed25519 public key."""
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)


class LosslessPageVault:
    """Immutable content-addressed page vault backed by memory or SQLite WAL storage.

    Every page is compressed with zlib level-9, verified by SHA-256 on both page_out
    and page_in, and anchored under exact mlock.crypto.merkle_root() proofs.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        vault_id: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.db_path = Path(db_path) if db_path is not None else None
        self._conn: sqlite3.Connection | None = None

        self._mem_pages: dict[str, tuple[bytes, int, int, str, int]] = {}
        self._mem_batches: dict[tuple[str, int], dict[str, Any]] = {}
        self._mem_entries: dict[tuple[str, int], list[dict[str, Any]]] = {}

        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self.db_path),
                timeout=30.0,
                check_same_thread=False,
            )
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._init_schema()
            self.vault_id = self._load_or_set_vault_id(vault_id)
        else:
            self.vault_id = vault_id or f"vault-{secrets.token_hex(8)}"

    def _init_schema(self) -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vault_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pages (
                    page_sha256 TEXT PRIMARY KEY,
                    compressed_blob BLOB NOT NULL,
                    raw_bytes INTEGER NOT NULL,
                    compressed_bytes INTEGER NOT NULL,
                    payload_kind TEXT NOT NULL,
                    token_estimate INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS eviction_batches (
                    session_id TEXT NOT NULL,
                    compaction_seq INTEGER NOT NULL,
                    merkle_root TEXT NOT NULL,
                    leaf_count INTEGER NOT NULL,
                    raw_bytes INTEGER NOT NULL,
                    compressed_bytes INTEGER NOT NULL,
                    PRIMARY KEY (session_id, compaction_seq)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batch_entries (
                    session_id TEXT NOT NULL,
                    compaction_seq INTEGER NOT NULL,
                    page_index INTEGER NOT NULL,
                    page_sha256 TEXT NOT NULL,
                    fault_pointer TEXT NOT NULL,
                    merkle_proof_json TEXT NOT NULL,
                    PRIMARY KEY (session_id, compaction_seq, page_index),
                    FOREIGN KEY (session_id, compaction_seq)
                        REFERENCES eviction_batches (session_id, compaction_seq),
                    FOREIGN KEY (page_sha256)
                        REFERENCES pages (page_sha256)
                )
                """
            )

    def _load_or_set_vault_id(self, requested: str | None) -> str:
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT value FROM vault_meta WHERE key = 'vault_id'"
        ).fetchone()
        if row is not None:
            existing = str(row[0])
            if requested is not None and requested != existing:
                raise ValueError(
                    f"Existing vault_id {existing!r} conflicts with requested {requested!r}"
                )
            return existing
        resolved = requested or f"vault-{secrets.token_hex(8)}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO vault_meta (key, value) VALUES ('vault_id', ?)",
                (resolved,),
            )
        return resolved

    def close(self) -> None:
        """Close the backing SQLite connection if open."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> LosslessPageVault:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("LosslessPageVault SQLite connection is closed")
        return self._conn

    def _verify_compressed_blob(
        self,
        page_sha256: str,
        compressed_blob: bytes,
        expected_raw_bytes: int,
    ) -> bytes:
        try:
            raw_bytes = zlib.decompress(bytes(compressed_blob))
        except zlib.error as exc:
            raise PageIntegrityError(
                f"Corrupt zlib stream for page {page_sha256}: {exc}"
            ) from exc
        if len(raw_bytes) != expected_raw_bytes:
            raise PageIntegrityError(
                f"Raw byte length mismatch for page {page_sha256}: "
                f"expected={expected_raw_bytes} actual={len(raw_bytes)}"
            )
        actual_sha = sha256_bytes(raw_bytes)
        if actual_sha != page_sha256:
            raise PageIntegrityError(
                f"SHA-256 mismatch for page {page_sha256}: actual={actual_sha}"
            )
        return raw_bytes

    def _fetch_page_row(self, page_sha256: str) -> tuple[bytes, int, int, str, int] | None:
        if self.db_path is not None:
            conn = self._require_conn()
            row = conn.execute(
                """
                SELECT compressed_blob, raw_bytes, compressed_bytes, payload_kind, token_estimate
                FROM pages
                WHERE page_sha256 = ?
                """,
                (page_sha256,),
            ).fetchone()
            if row is None:
                return None
            return (bytes(row[0]), int(row[1]), int(row[2]), str(row[3]), int(row[4]))
        return self._mem_pages.get(page_sha256)

    def _store_page_cas(
        self,
        page_sha256: str,
        compressed_blob: bytes,
        raw_bytes_len: int,
        payload_kind: str,
        token_estimate: int,
    ) -> tuple[bool, int]:
        """Insert page into CAS via INSERT OR IGNORE; verify existing row if deduplicated."""
        existing = self._fetch_page_row(page_sha256)
        if existing is not None:
            ex_blob, ex_raw_len, ex_comp_len, ex_kind, _ = existing
            self._verify_compressed_blob(page_sha256, ex_blob, ex_raw_len)
            if ex_raw_len != raw_bytes_len or ex_kind != payload_kind:
                raise PageIntegrityError(
                    f"CAS metadata mismatch for deduplicated page {page_sha256}"
                )
            return True, ex_comp_len

        comp_len = len(compressed_blob)
        if self.db_path is not None:
            conn = self._require_conn()
            conn.execute(
                """
                INSERT OR IGNORE INTO pages (
                    page_sha256, compressed_blob, raw_bytes,
                    compressed_bytes, payload_kind, token_estimate
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    page_sha256,
                    compressed_blob,
                    raw_bytes_len,
                    comp_len,
                    payload_kind,
                    token_estimate,
                ),
            )
        else:
            self._mem_pages[page_sha256] = (
                compressed_blob,
                raw_bytes_len,
                comp_len,
                payload_kind,
                token_estimate,
            )
        return False, comp_len

    def _load_batch_entries(
        self,
        session_id: str,
        compaction_seq: int,
    ) -> list[dict[str, Any]]:
        if self.db_path is not None:
            conn = self._require_conn()
            rows = conn.execute(
                """
                SELECT page_index, page_sha256, fault_pointer, merkle_proof_json
                FROM batch_entries
                WHERE session_id = ? AND compaction_seq = ?
                ORDER BY page_index ASC
                """,
                (session_id, compaction_seq),
            ).fetchall()
            return [
                {
                    "page_index": int(r[0]),
                    "page_sha256": str(r[1]),
                    "fault_pointer": str(r[2]),
                    "merkle_proof": json.loads(str(r[3])),
                }
                for r in rows
            ]
        return list(self._mem_entries.get((session_id, compaction_seq), []))

    def _build_page_proof_dict(
        self,
        *,
        session_id: str,
        compaction_seq: int,
        page_index: int,
        page_sha256: str,
        raw_bytes_len: int,
        compressed_bytes_len: int,
        payload_kind: str,
        token_estimate: int,
        fault_pointer: str,
        batch_root: str,
        merkle_proof: list[dict[str, str]],
    ) -> dict[str, Any]:
        return {
            "schema_version": VAULT_PROOF_SCHEMA_VERSION,
            "proof_type": "PAGE_PROOF",
            "vault_id": self.vault_id,
            "session_id": session_id,
            "compaction_seq": int(compaction_seq),
            "page_index": int(page_index),
            "page_sha256": page_sha256,
            "raw_bytes": int(raw_bytes_len),
            "compressed_bytes": int(compressed_bytes_len),
            "compression_alg": COMPRESSION_ALG,
            "payload_kind": payload_kind,
            "token_estimate": int(token_estimate),
            "fault_pointer": fault_pointer,
            "merkle_root": batch_root,
            "merkle_proof": merkle_proof,
        }

    def page_out(
        self,
        session_id: str,
        compaction_seq: int,
        pages: Sequence[dict[str, Any] | str | bytes],
    ) -> VaultEvictionResult:
        """Persist evicted pages losslessly in CAS and emit fault pointers + Merkle proofs."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        if not isinstance(compaction_seq, int) or isinstance(compaction_seq, bool) or compaction_seq < 0:
            raise ValueError("compaction_seq must be a non-negative integer")

        prepared: list[tuple[bytes, str, str, bytes, int]] = []
        leaf_hashes: list[str] = []
        for idx, page in enumerate(pages):
            raw_bytes, payload_kind = canonical_page_bytes(page)
            page_sha = sha256_bytes(raw_bytes)
            compressed = zlib.compress(raw_bytes, level=_ZLIB_LEVEL)
            # Round-trip verify before persisting (fail-closed on write).
            self._verify_compressed_blob(page_sha, compressed, len(raw_bytes))
            token_est = _estimate_bytes_tokens(raw_bytes)
            prepared.append((raw_bytes, payload_kind, page_sha, compressed, token_est))
            leaf_hashes.append(page_sha)

        batch_root = merkle_root(leaf_hashes)

        with self._lock:
            existing_batch = self._get_batch_meta(session_id, compaction_seq)
            if existing_batch is not None:
                existing_entries = self._load_batch_entries(session_id, compaction_seq)
                existing_hashes = [e["page_sha256"] for e in existing_entries]
                if existing_batch["merkle_root"] != batch_root or existing_hashes != leaf_hashes:
                    raise ValueError(
                        f"Conflicting batch already exists for session={session_id!r} "
                        f"compaction_seq={compaction_seq}"
                    )

            total_raw = sum(len(item[0]) for item in prepared)
            total_comp = 0
            unique_new_bytes = 0
            tokens_evicted = 0
            pointer_tokens = 0
            records: list[VaultPageRecord] = []
            pointers: list[str] = []
            page_proofs: list[dict[str, Any]] = []
            entry_rows: list[tuple[str, int, int, str, str, str]] = []
            mem_entry_list: list[dict[str, Any]] = []

            try:
                for idx, (raw_bytes, payload_kind, page_sha, compressed, token_est) in enumerate(
                    prepared
                ):
                    dedup, stored_comp_len = self._store_page_cas(
                        page_sha,
                        compressed,
                        len(raw_bytes),
                        payload_kind,
                        token_est,
                    )
                    if not dedup:
                        unique_new_bytes += stored_comp_len
                    pointer = format_fault_pointer(
                        page_sha,
                        compaction_seq,
                        idx,
                        len(raw_bytes),
                        token_est,
                    )
                    proof_steps = build_merkle_proof(leaf_hashes, idx)
                    page_proof = self._build_page_proof_dict(
                        session_id=session_id,
                        compaction_seq=compaction_seq,
                        page_index=idx,
                        page_sha256=page_sha,
                        raw_bytes_len=len(raw_bytes),
                        compressed_bytes_len=stored_comp_len,
                        payload_kind=payload_kind,
                        token_estimate=token_est,
                        fault_pointer=pointer,
                        batch_root=batch_root,
                        merkle_proof=proof_steps,
                    )
                    total_comp += stored_comp_len
                    tokens_evicted += token_est
                    pointer_tokens += _estimate_bytes_tokens(pointer.encode("utf-8"))
                    pointers.append(pointer)
                    page_proofs.append(page_proof)
                    records.append(
                        VaultPageRecord(
                            page_sha256=page_sha,
                            raw_bytes=len(raw_bytes),
                            compressed_bytes=stored_comp_len,
                            payload_kind=payload_kind,
                            token_estimate=token_est,
                            compaction_seq=compaction_seq,
                            page_index=idx,
                            fault_pointer=pointer,
                            deduplicated=dedup,
                        )
                    )
                    entry_rows.append(
                        (
                            session_id,
                            compaction_seq,
                            idx,
                            page_sha,
                            pointer,
                            canonicalize_jcs(proof_steps),
                        )
                    )
                    mem_entry_list.append(
                        {
                            "page_index": idx,
                            "page_sha256": page_sha,
                            "fault_pointer": pointer,
                            "merkle_proof": proof_steps,
                        }
                    )

                if existing_batch is None:
                    if self.db_path is not None:
                        conn = self._require_conn()
                        conn.execute(
                            """
                            INSERT INTO eviction_batches (
                                session_id, compaction_seq, merkle_root,
                                leaf_count, raw_bytes, compressed_bytes
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                session_id,
                                compaction_seq,
                                batch_root,
                                len(prepared),
                                total_raw,
                                total_comp,
                            ),
                        )
                        conn.executemany(
                            """
                            INSERT INTO batch_entries (
                                session_id, compaction_seq, page_index,
                                page_sha256, fault_pointer, merkle_proof_json
                            ) VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            entry_rows,
                        )
                    else:
                        self._mem_batches[(session_id, compaction_seq)] = {
                            "session_id": session_id,
                            "compaction_seq": compaction_seq,
                            "merkle_root": batch_root,
                            "leaf_count": len(prepared),
                            "raw_bytes": total_raw,
                            "compressed_bytes": total_comp,
                        }
                        self._mem_entries[(session_id, compaction_seq)] = mem_entry_list

                if self.db_path is not None:
                    self._require_conn().commit()
            except Exception:
                if self.db_path is not None:
                    self._require_conn().rollback()
                raise

        return VaultEvictionResult(
            vault_id=self.vault_id,
            session_id=session_id,
            compaction_seq=compaction_seq,
            merkle_root=batch_root,
            page_hashes=leaf_hashes,
            pointers=pointers,
            page_proofs=page_proofs,
            records=records,
            raw_bytes=total_raw,
            compressed_bytes=total_comp,
            unique_new_bytes=unique_new_bytes,
            tokens_evicted=tokens_evicted,
            pointer_tokens=pointer_tokens,
        )

    def _get_batch_meta(self, session_id: str, compaction_seq: int) -> dict[str, Any] | None:
        if self.db_path is not None:
            conn = self._require_conn()
            row = conn.execute(
                """
                SELECT session_id, compaction_seq, merkle_root,
                       leaf_count, raw_bytes, compressed_bytes
                FROM eviction_batches
                WHERE session_id = ? AND compaction_seq = ?
                """,
                (session_id, compaction_seq),
            ).fetchone()
            if row is None:
                return None
            return {
                "session_id": str(row[0]),
                "compaction_seq": int(row[1]),
                "merkle_root": str(row[2]),
                "leaf_count": int(row[3]),
                "raw_bytes": int(row[4]),
                "compressed_bytes": int(row[5]),
            }
        meta = self._mem_batches.get((session_id, compaction_seq))
        return dict(meta) if meta is not None else None

    def list_batches(self, session_id: str) -> list[dict[str, Any]]:
        """Return ordered compaction batch metadata for session_id."""
        with self._lock:
            if self.db_path is not None:
                conn = self._require_conn()
                rows = conn.execute(
                    """
                    SELECT session_id, compaction_seq, merkle_root,
                           leaf_count, raw_bytes, compressed_bytes
                    FROM eviction_batches
                    WHERE session_id = ?
                    ORDER BY compaction_seq ASC
                    """,
                    (session_id,),
                ).fetchall()
                return [
                    {
                        "session_id": str(r[0]),
                        "compaction_seq": int(r[1]),
                        "merkle_root": str(r[2]),
                        "leaf_count": int(r[3]),
                        "raw_bytes": int(r[4]),
                        "compressed_bytes": int(r[5]),
                    }
                    for r in rows
                ]
            batches = [
                dict(meta)
                for (sid, _), meta in self._mem_batches.items()
                if sid == session_id
            ]
            batches.sort(key=lambda item: item["compaction_seq"])
            return batches

    def list_session_proofs(self, session_id: str) -> list[dict[str, Any]]:
        """Return all mlock.vault_proof.v0.1 page proof dicts in (seq, page_index) order."""
        with self._lock:
            proofs: list[dict[str, Any]] = []
            for batch in self.list_batches(session_id):
                seq = int(batch["compaction_seq"])
                batch_root = str(batch["merkle_root"])
                entries = self._load_batch_entries(session_id, seq)
                for entry in entries:
                    sha = entry["page_sha256"]
                    row = self._fetch_page_row(sha)
                    if row is None:
                        raise PageIntegrityError(
                            f"Missing vaulted blob for page {sha} (seq={seq}, idx={entry['page_index']})"
                        )
                    _, raw_len, comp_len, payload_kind, token_est = row
                    proofs.append(
                        self._build_page_proof_dict(
                            session_id=session_id,
                            compaction_seq=seq,
                            page_index=entry["page_index"],
                            page_sha256=sha,
                            raw_bytes_len=raw_len,
                            compressed_bytes_len=comp_len,
                            payload_kind=payload_kind,
                            token_estimate=token_est,
                            fault_pointer=entry["fault_pointer"],
                            batch_root=batch_root,
                            merkle_proof=entry["merkle_proof"],
                        )
                    )
            return proofs

    def get_page_proof(
        self,
        session_id: str,
        compaction_seq: int,
        page_index: int,
    ) -> dict[str, Any] | None:
        """Fetch the stored mlock.vault_proof.v0.1 page proof for one batch slot."""
        with self._lock:
            batch = self._get_batch_meta(session_id, compaction_seq)
            if batch is None:
                return None
            for entry in self._load_batch_entries(session_id, compaction_seq):
                if entry["page_index"] == page_index:
                    sha = entry["page_sha256"]
                    row = self._fetch_page_row(sha)
                    if row is None:
                        raise PageIntegrityError(f"Missing vaulted blob for page {sha}")
                    _, raw_len, comp_len, payload_kind, token_est = row
                    return self._build_page_proof_dict(
                        session_id=session_id,
                        compaction_seq=compaction_seq,
                        page_index=page_index,
                        page_sha256=sha,
                        raw_bytes_len=raw_len,
                        compressed_bytes_len=comp_len,
                        payload_kind=payload_kind,
                        token_estimate=token_est,
                        fault_pointer=entry["fault_pointer"],
                        batch_root=str(batch["merkle_root"]),
                        merkle_proof=entry["merkle_proof"],
                    )
            return None

    def page_in(
        self,
        page_sha256: str,
        *,
        proof: Mapping[str, Any] | None = None,
    ) -> bytes:
        """Fetch, decompress, and fail-closed verify one vaulted page by SHA-256."""
        try:
            _parse_hex64(page_sha256)
        except ValueError as exc:
            raise PageIntegrityError(str(exc)) from exc

        with self._lock:
            row = self._fetch_page_row(page_sha256)
        if row is None:
            raise PageIntegrityError(f"Page not found in vault: {page_sha256}")
        compressed_blob, raw_bytes_len, _, _, _ = row
        raw_bytes = self._verify_compressed_blob(page_sha256, compressed_blob, raw_bytes_len)

        if proof is not None:
            if not isinstance(proof, Mapping):
                raise PageIntegrityError("Merkle proof envelope must be a mapping")
            schema = proof.get("schema_version")
            if schema is not None and schema != VAULT_PROOF_SCHEMA_VERSION:
                raise PageIntegrityError(f"Unsupported vault proof schema_version: {schema!r}")
            proof_sha = proof.get("page_sha256")
            if proof_sha != page_sha256:
                raise PageIntegrityError(
                    f"Proof page_sha256 mismatch: expected={page_sha256} got={proof_sha!r}"
                )
            batch_root = proof.get("merkle_root")
            merkle_steps = proof.get("merkle_proof")
            if not isinstance(batch_root, str) or merkle_steps is None:
                raise PageIntegrityError("Proof missing merkle_root or merkle_proof")
            if not verify_merkle_proof(page_sha256, merkle_steps, batch_root):
                raise PageIntegrityError(
                    f"Merkle inclusion proof failed for page {page_sha256} against {batch_root}"
                )
        return raw_bytes

    def reconstruct_session(
        self,
        session_id: str,
        active_tail: Sequence[Any],
        *,
        expected_original_sha256: str | None = None,
        active_pointer_tokens: int | None = None,
    ) -> ReconstructedSession:
        """Replay all vaulted batches in (compaction_seq, page_index) order + active_tail.

        Verifies every page's zlib stream, SHA-256 digest, batch Merkle root, and Merkle
        inclusion proof before declaring lossless_verified=True. Raises PageIntegrityError
        (fail-closed, with manifest attached when hashes diverge) on any mismatch.
        """
        if expected_original_sha256 is not None:
            try:
                _parse_hex64(expected_original_sha256)
            except ValueError as exc:
                raise PageIntegrityError(f"Invalid expected_original_sha256: {exc}") from exc

        restored_pages: list[Any] = []
        page_proofs: list[dict[str, Any]] = []
        merkle_roots: list[str] = []
        total_raw_bytes = 0
        total_compressed_bytes = 0
        total_vaulted_tokens = 0
        raw_pointer_tokens = 0
        unique_sizes: dict[str, int] = {}

        with self._lock:
            batches = self.list_batches(session_id)
            for batch in batches:
                seq = int(batch["compaction_seq"])
                batch_root = str(batch["merkle_root"])
                entries = self._load_batch_entries(session_id, seq)
                if len(entries) != int(batch["leaf_count"]):
                    raise PageIntegrityError(
                        f"Batch entry count mismatch for seq={seq}: "
                        f"expected={batch['leaf_count']} actual={len(entries)}"
                    )
                leaf_hashes = [e["page_sha256"] for e in entries]
                computed_root = merkle_root(leaf_hashes)
                if computed_root != batch_root:
                    raise PageIntegrityError(
                        f"Batch Merkle root mismatch for seq={seq}: "
                        f"expected={batch_root} computed={computed_root}"
                    )
                merkle_roots.append(batch_root)

                for expected_idx, entry in enumerate(entries):
                    if entry["page_index"] != expected_idx:
                        raise PageIntegrityError(
                            f"Non-contiguous page_index in seq={seq}: "
                            f"expected={expected_idx} got={entry['page_index']}"
                        )
                    sha = entry["page_sha256"]
                    row = self._fetch_page_row(sha)
                    if row is None:
                        raise PageIntegrityError(
                            f"Missing vaulted blob for page {sha} (seq={seq}, idx={expected_idx})"
                        )
                    compressed_blob, raw_len, comp_len, payload_kind, token_est = row
                    raw_bytes = self._verify_compressed_blob(sha, compressed_blob, raw_len)
                    proof_steps = entry["merkle_proof"]
                    if not verify_merkle_proof(sha, proof_steps, batch_root):
                        raise PageIntegrityError(
                            f"Merkle proof verification failed during replay "
                            f"(seq={seq}, idx={expected_idx}, sha={sha})"
                        )
                    page_proof = self._build_page_proof_dict(
                        session_id=session_id,
                        compaction_seq=seq,
                        page_index=expected_idx,
                        page_sha256=sha,
                        raw_bytes_len=raw_len,
                        compressed_bytes_len=comp_len,
                        payload_kind=payload_kind,
                        token_estimate=token_est,
                        fault_pointer=entry["fault_pointer"],
                        batch_root=batch_root,
                        merkle_proof=proof_steps,
                    )
                    restored_pages.append(_decode_page_bytes(raw_bytes, payload_kind))
                    page_proofs.append(page_proof)
                    total_raw_bytes += raw_len
                    total_compressed_bytes += comp_len
                    total_vaulted_tokens += token_est
                    raw_pointer_tokens += _estimate_bytes_tokens(
                        entry["fault_pointer"].encode("utf-8")
                    )
                    unique_sizes[sha] = comp_len

        tail_list = list(active_tail)
        full_pages = restored_pages + tail_list
        reconstructed_sha = compute_session_sha256(full_pages)
        original_sha = (
            expected_original_sha256 if expected_original_sha256 is not None else reconstructed_sha
        )
        lossless_ok = reconstructed_sha == original_sha

        unique_comp_bytes = sum(unique_sizes.values())
        compression_ratio = (
            round(total_raw_bytes / unique_comp_bytes, 4) if unique_comp_bytes > 0 else 0.0
        )

        tail_tokens = 0
        for item in tail_list:
            item_bytes, _ = canonical_page_bytes(item)
            tail_tokens += _estimate_bytes_tokens(item_bytes)
        full_tokens = total_vaulted_tokens + tail_tokens
        ptr_tokens = raw_pointer_tokens if active_pointer_tokens is None else max(0, int(active_pointer_tokens))
        if full_tokens > 0 and page_proofs:
            active_tokens = tail_tokens + ptr_tokens
            reduction_pct = round(((full_tokens - active_tokens) / full_tokens) * 100.0, 2)
        else:
            reduction_pct = 0.0

        manifest = ReconstructedSession(
            vault_id=self.vault_id,
            session_id=session_id,
            reconstructed_pages=full_pages,
            total_pages_vaulted=len(page_proofs),
            total_raw_bytes=total_raw_bytes,
            total_compressed_bytes=total_compressed_bytes,
            unique_pages_stored=len(unique_sizes),
            unique_compressed_bytes=unique_comp_bytes,
            compression_ratio=compression_ratio,
            active_token_reduction_pct=reduction_pct,
            merkle_roots=merkle_roots,
            original_session_sha256=original_sha,
            reconstructed_session_sha256=reconstructed_sha,
            lossless_verified=lossless_ok,
            page_proofs=page_proofs,
        )
        if not lossless_ok:
            raise PageIntegrityError(
                f"Lossless reconstruction hash mismatch for session {session_id!r}: "
                f"expected={original_sha} reconstructed={reconstructed_sha}",
                manifest=manifest,
            )
        return manifest

    def stats(self, session_id: str | None = None) -> dict[str, Any]:
        """Return storage and deduplication metrics for the vault or one session."""
        with self._lock:
            if session_id is None:
                if self.db_path is not None:
                    conn = self._require_conn()
                    row = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(compressed_bytes), 0) FROM pages"
                    ).fetchone()
                    unique_pages, unique_raw, unique_comp = int(row[0]), int(row[1]), int(row[2])
                    batch_count = int(conn.execute("SELECT COUNT(*) FROM eviction_batches").fetchone()[0])
                else:
                    unique_pages = len(self._mem_pages)
                    unique_raw = sum(v[1] for v in self._mem_pages.values())
                    unique_comp = sum(v[2] for v in self._mem_pages.values())
                    batch_count = len(self._mem_batches)
                return {
                    "vault_id": self.vault_id,
                    "storage_backend": "sqlite_wal" if self.db_path is not None else "memory",
                    "batch_count": batch_count,
                    "unique_pages_stored": unique_pages,
                    "unique_raw_bytes": unique_raw,
                    "unique_compressed_bytes": unique_comp,
                    "compression_ratio": round(unique_raw / unique_comp, 4) if unique_comp > 0 else 0.0,
                }

            batches = self.list_batches(session_id)
            total_raw = sum(int(b["raw_bytes"]) for b in batches)
            total_comp = sum(int(b["compressed_bytes"]) for b in batches)
            unique_sizes: dict[str, int] = {}
            total_pages = 0
            for batch in batches:
                for entry in self._load_batch_entries(session_id, int(batch["compaction_seq"])):
                    total_pages += 1
                    row = self._fetch_page_row(entry["page_sha256"])
                    if row is not None:
                        unique_sizes[entry["page_sha256"]] = row[2]
            unique_comp = sum(unique_sizes.values())
            return {
                "vault_id": self.vault_id,
                "session_id": session_id,
                "storage_backend": "sqlite_wal" if self.db_path is not None else "memory",
                "batch_count": len(batches),
                "total_pages_vaulted": total_pages,
                "total_raw_bytes": total_raw,
                "total_compressed_bytes": total_comp,
                "unique_pages_stored": len(unique_sizes),
                "unique_compressed_bytes": unique_comp,
                "compression_ratio": round(total_raw / unique_comp, 4) if unique_comp > 0 else 0.0,
            }
