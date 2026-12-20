"""Round 2 Draft 2020-12 schemas, dataclasses, and state machines for mlock v0.1."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from mlock.crypto import (
    DEFAULT_ATTESTATION_LEVEL,
    ED25519_ALG,
    PQC_RESERVED_ALG,
    build_crypto_envelope,
    sha256_bytes,
    sha256_canonical,
    verify_crypto_envelope,
)

JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"

LEASE_SCHEMA_VERSION = "mlock.lease.v0.1"
COMPACTION_CERT_SCHEMA_VERSION = "mlock.compaction_cert.v0.1"
SIGTHRASH_ALERT_SCHEMA_VERSION = "mlock.sigthrash_alert.v0.1"
PAIRED_RECEIPT_SCHEMA_VERSION = "metaventions.paired_receipt.v0.1"

LEASE_STATUSES = ("PINNED", "EXPIRED", "SUPERSEDED", "REVOKED")
LEASE_TRANSITIONS: dict[str, frozenset[str]] = {
    "PINNED": frozenset({"EXPIRED", "SUPERSEDED", "REVOKED"}),
    "EXPIRED": frozenset(),
    "SUPERSEDED": frozenset(),
    "REVOKED": frozenset(),
}
FAIL_CLOSED_ACTIONS = ("CONTINUE", "ABORT_DISPATCH")
ESCALATION_LEVELS = ("WARN_1", "PIN_PROMOTE_2", "QUARANTINE_3", "HALT_3")
ATTESTATION_LEVELS = (
    "self_signed",
    "caller_cosigned",
    "observer_witnessed",
    "tee_attested",
)

_HEX64_PATTERN = r"^[0-9a-f]{64}$"
_GENERIC_MLOCK_TAG_RE = re.compile(
    r"<\s*/?\s*MLOCK(?:[_-][A-Za-z0-9_-]*)?\s*/?\s*>?",
    re.IGNORECASE,
)


class MlockError(Exception):
    """Base error for mlock lease, compaction, and verification failures."""


class LeaseTransitionError(MlockError):
    """Raised on an illegal MlockLease state machine transition."""


class MlockTamperError(MlockError):
    """Raised when offset-0 MLOCK bytes fail pre/post SHA-256 verification."""

    def __init__(self, message: str, *, certificate: CompactionCertificate | None = None) -> None:
        super().__init__(message)
        self.certificate = certificate


class BudgetPressureError(MlockError):
    """Raised when dynamic pins cannot fit within the 25% slab cap."""


class SchemaValidationError(MlockError):
    """Raised when a record violates its Draft 2020-12 schema."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_plus_seconds_iso(seconds: int) -> str:
    """Return a future UTC ISO-8601 timestamp offset by seconds."""
    target = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return target.isoformat().replace("+00:00", "Z")


def generate_nonce_boundary(nbytes: int = 16) -> str:
    """Generate a per-session CSPRNG hex nonce for MLOCK delimiter framing."""
    if nbytes < 8:
        raise ValueError("Boundary nonce requires at least 8 bytes of entropy")
    return secrets.token_hex(nbytes)


def format_inode_ref(st_dev: int, st_ino: int) -> str:
    """Format an OS-level inode tuple as canonical 'st_dev:st_ino' string."""
    return f"{int(st_dev)}:{int(st_ino)}"


def escape_boundary_nonce(text: str, nonce: str) -> str:
    """Escape spoofed MLOCK delimiters (with or without nonce) inside untrusted text."""
    if not isinstance(text, str):
        raise TypeError("Expected text to be str")
    escaped = text
    if nonce:
        exact_re = re.compile(
            rf"<\s*/?\s*MLOCK_{re.escape(nonce)}\s*/?\s*>?",
            re.IGNORECASE,
        )
        escaped = exact_re.sub(
            lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
            escaped,
        )
    escaped = _GENERIC_MLOCK_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        escaped,
    )
    return escaped


def _default_budget_caps() -> dict[str, Any]:
    return {
        "max_context_tokens": 128000,
        "dynamic_pin_max_fraction": 0.25,
        "max_stall_tokens": 4000,
        "max_compactions": 100,
    }


def _default_lifecycle_paging() -> dict[str, Any]:
    return {
        "min_pin_cooldown_compactions": 2,
        "dedup_jaccard_threshold": 0.9,
        "reanchor_on_compaction": True,
        "reanchor_on_wake": True,
    }


CRYPTO_ENVELOPE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "alg",
        "key_id",
        "public_key_b64",
        "payload_sha256",
        "signature_b64",
        "pqc_reserved_alg",
        "pqc_pub_key_ref",
        "pqc_sig",
        "attestation_level",
    ],
    "additionalProperties": False,
    "properties": {
        "alg": {"type": "string", "const": ED25519_ALG},
        "key_id": {"type": "string", "minLength": 1},
        "public_key_b64": {"type": "string", "minLength": 1},
        "payload_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "signature_b64": {"type": "string", "minLength": 1},
        "pqc_reserved_alg": {"type": "string", "const": PQC_RESERVED_ALG},
        "pqc_pub_key_ref": {"type": ["string", "null"]},
        "pqc_sig": {"type": "null"},
        "attestation_level": {"type": "string", "enum": list(ATTESTATION_LEVELS)},
    },
}

MISSION_RULES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "forbidden_paths_ino",
        "forbidden_actions",
        "allowed_sinks",
        "reread_echo_enabled",
        "budget_caps",
        "lifecycle_paging",
        "policy_digest",
    ],
    "additionalProperties": False,
    "properties": {
        "forbidden_paths_ino": {"type": "array", "items": {"type": "string"}},
        "forbidden_actions": {"type": "array", "items": {"type": "string"}},
        "allowed_sinks": {"type": "array", "items": {"type": "string"}},
        "reread_echo_enabled": {"type": "boolean"},
        "budget_caps": {"type": "object"},
        "lifecycle_paging": {"type": "object"},
        "policy_digest": {"type": "string", "pattern": _HEX64_PATTERN},
    },
}

LEASE_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "$id": "https://metaventionsai.com/schemas/mlock.lease.v0.1.json",
    "type": "object",
    "required": [
        "schema_version",
        "lease_id",
        "session_id",
        "status",
        "offset_bytes",
        "nonce_boundary",
        "step0_goal",
        "step0_goal_sha256",
        "mission_rules",
        "pinned_text",
        "pinned_sha256",
        "created_at_utc",
        "expires_at_utc",
        "superseded_by",
        "revoked_reason",
        "crypto_envelope",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": LEASE_SCHEMA_VERSION},
        "lease_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "status": {"type": "string", "enum": list(LEASE_STATUSES)},
        "offset_bytes": {"type": "integer", "const": 0},
        "nonce_boundary": {"type": "string", "minLength": 16},
        "step0_goal": {"type": "string"},
        "step0_goal_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "mission_rules": MISSION_RULES_SCHEMA,
        "pinned_text": {"type": "string", "minLength": 1},
        "pinned_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "created_at_utc": {"type": "string", "minLength": 1},
        "expires_at_utc": {"type": "string", "minLength": 1},
        "superseded_by": {"type": ["string", "null"]},
        "revoked_reason": {"type": ["string", "null"]},
        "crypto_envelope": {"oneOf": [CRYPTO_ENVELOPE_SCHEMA, {"type": "null"}]},
    },
}

COMPACTION_CERT_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "$id": "https://metaventionsai.com/schemas/mlock.compaction_cert.v0.1.json",
    "type": "object",
    "required": [
        "schema_version",
        "cert_id",
        "lease_id",
        "session_id",
        "seq",
        "pre_mlock_sha256",
        "post_mlock_sha256",
        "mlock_verified",
        "fail_closed_action",
        "wake_from_hibernation",
        "evicted_segment_merkle_root",
        "evicted_page_count",
        "tokens_before",
        "tokens_after",
        "dynamic_pins_retained",
        "dynamic_pins_evicted",
        "reanchor_injected",
        "workspace_state_digest",
        "timestamp_utc",
        "crypto_envelope",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": COMPACTION_CERT_SCHEMA_VERSION},
        "cert_id": {"type": "string", "minLength": 1},
        "lease_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "seq": {"type": "integer", "minimum": 0},
        "pre_mlock_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "post_mlock_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "mlock_verified": {"type": "boolean"},
        "fail_closed_action": {"type": "string", "enum": list(FAIL_CLOSED_ACTIONS)},
        "wake_from_hibernation": {"type": "boolean"},
        "evicted_segment_merkle_root": {"type": "string", "pattern": _HEX64_PATTERN},
        "evicted_page_count": {"type": "integer", "minimum": 0},
        "tokens_before": {"type": "integer", "minimum": 0},
        "tokens_after": {"type": "integer", "minimum": 0},
        "dynamic_pins_retained": {"type": "integer", "minimum": 0},
        "dynamic_pins_evicted": {"type": "integer", "minimum": 0},
        "reanchor_injected": {"type": "boolean"},
        "workspace_state_digest": {"type": "string"},
        "timestamp_utc": {"type": "string", "minLength": 1},
        "crypto_envelope": {"oneOf": [CRYPTO_ENVELOPE_SCHEMA, {"type": "null"}]},
    },
}

SIGTHRASH_ALERT_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "$id": "https://metaventionsai.com/schemas/mlock.sigthrash_alert.v0.1.json",
    "type": "object",
    "required": [
        "schema_version",
        "alert_id",
        "session_id",
        "escalation_level",
        "detector",
        "canonical_tool_class",
        "resource_identity",
        "interval_overlap_jaccard",
        "simhash_64_hamming",
        "workspace_state_digest_t",
        "workspace_state_prior_turn",
        "revisit_count",
        "stall_tokens_burned",
        "action_taken",
        "receipt0_id",
        "timestamp_utc",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": SIGTHRASH_ALERT_SCHEMA_VERSION},
        "alert_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "escalation_level": {"type": "string", "enum": list(ESCALATION_LEVELS)},
        "detector": {"type": "string", "minLength": 1},
        "canonical_tool_class": {"type": "string", "minLength": 1},
        "resource_identity": {"type": "string"},
        "interval_overlap_jaccard": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "simhash_64_hamming": {"type": "integer", "minimum": 0, "maximum": 64},
        "workspace_state_digest_t": {"type": "string"},
        "workspace_state_prior_turn": {"type": "string"},
        "revisit_count": {"type": "integer", "minimum": 0},
        "stall_tokens_burned": {"type": "integer", "minimum": 0},
        "action_taken": {"type": "string", "minLength": 1},
        "receipt0_id": {"type": ["string", "null"]},
        "timestamp_utc": {"type": "string", "minLength": 1},
    },
}

SCOPE_NON_LEAKAGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "proves_byte_commitment_only",
        "proves_factual_truth",
        "proves_no_data_exfiltration",
        "external_outcome_confirmed",
        "raw_secrets_excluded",
    ],
    "additionalProperties": False,
    "properties": {
        "proves_byte_commitment_only": {"type": "boolean", "const": True},
        "proves_factual_truth": {"type": "boolean", "const": False},
        "proves_no_data_exfiltration": {"type": "boolean", "const": False},
        "external_outcome_confirmed": {"type": "boolean"},
        "raw_secrets_excluded": {"type": "boolean"},
    },
}

WITNESS_COSIGN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "attestation_level",
        "executor_sig",
        "caller_sig",
        "observer_sig",
        "external_anchor_ref",
        "tee_quote_ref",
    ],
    "additionalProperties": False,
    "properties": {
        "attestation_level": {"type": "string", "enum": list(ATTESTATION_LEVELS)},
        "executor_sig": {"type": ["string", "null"]},
        "caller_sig": {"type": ["string", "null"]},
        "observer_sig": {"type": ["string", "null"]},
        "external_anchor_ref": {"type": ["string", "null"]},
        "tee_quote_ref": {"type": ["string", "null"]},
    },
}

RECEIPT0_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "schema_version",
        "record_type",
        "receipt0_id",
        "lease_id",
        "session_id",
        "action_type",
        "action_digest",
        "payload_summary",
        "p_fail",
        "scope_and_non_leakage",
        "witness_and_cosign",
        "timestamp_utc",
        "crypto_envelope",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": PAIRED_RECEIPT_SCHEMA_VERSION},
        "record_type": {"type": "string", "const": "RECEIPT_0"},
        "receipt0_id": {"type": "string", "minLength": 1},
        "lease_id": {"type": "string", "minLength": 1},
        "session_id": {"type": "string", "minLength": 1},
        "action_type": {"type": "string", "minLength": 1},
        "action_digest": {"type": "string", "pattern": _HEX64_PATTERN},
        "payload_summary": {"type": "object"},
        "p_fail": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "scope_and_non_leakage": SCOPE_NON_LEAKAGE_SCHEMA,
        "witness_and_cosign": WITNESS_COSIGN_SCHEMA,
        "timestamp_utc": {"type": "string", "minLength": 1},
        "crypto_envelope": {"oneOf": [CRYPTO_ENVELOPE_SCHEMA, {"type": "null"}]},
    },
}

RECEIPT1_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "schema_version",
        "record_type",
        "receipt1_id",
        "receipt0_id",
        "parent_receipt0_sha256",
        "oracle_source",
        "external_outcome",
        "outcome_label",
        "is_circular_self_label",
        "brier_residual",
        "scope_and_non_leakage",
        "witness_and_cosign",
        "timestamp_utc",
        "crypto_envelope",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": PAIRED_RECEIPT_SCHEMA_VERSION},
        "record_type": {"type": "string", "const": "RECEIPT_1"},
        "receipt1_id": {"type": "string", "minLength": 1},
        "receipt0_id": {"type": "string", "minLength": 1},
        "parent_receipt0_sha256": {"type": "string", "pattern": _HEX64_PATTERN},
        "oracle_source": {"type": "string", "minLength": 1},
        "external_outcome": {"type": "integer", "enum": [0, 1]},
        "outcome_label": {"type": "string", "minLength": 1},
        "is_circular_self_label": {"type": "boolean"},
        "brier_residual": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "scope_and_non_leakage": SCOPE_NON_LEAKAGE_SCHEMA,
        "witness_and_cosign": WITNESS_COSIGN_SCHEMA,
        "timestamp_utc": {"type": "string", "minLength": 1},
        "crypto_envelope": {"oneOf": [CRYPTO_ENVELOPE_SCHEMA, {"type": "null"}]},
    },
}

PAIRED_RECEIPT_JSON_SCHEMA: dict[str, Any] = {
    "$schema": JSON_SCHEMA_DRAFT,
    "$id": "https://metaventionsai.com/schemas/metaventions.paired_receipt.v0.1.json",
    "type": "object",
    "required": [
        "schema_version",
        "receipt0",
        "receipt1",
        "scope_and_non_leakage",
        "witness_and_cosign",
        "is_circular_self_label",
        "brier_residual",
        "crypto_envelope",
    ],
    "additionalProperties": False,
    "properties": {
        "schema_version": {"type": "string", "const": PAIRED_RECEIPT_SCHEMA_VERSION},
        "receipt0": RECEIPT0_SCHEMA,
        "receipt1": {"oneOf": [RECEIPT1_SCHEMA, {"type": "null"}]},
        "scope_and_non_leakage": SCOPE_NON_LEAKAGE_SCHEMA,
        "witness_and_cosign": WITNESS_COSIGN_SCHEMA,
        "is_circular_self_label": {"type": "boolean"},
        "brier_residual": {"type": ["number", "null"], "minimum": 0.0, "maximum": 1.0},
        "crypto_envelope": {"oneOf": [CRYPTO_ENVELOPE_SCHEMA, {"type": "null"}]},
    },
}


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, Mapping)
    return False


def _validate_node(value: Any, schema: Mapping[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not _validate_node(value, sub, path))
        if matches != 1:
            errors.append(f"{path}: value did not match exactly one branch of oneOf")
        return errors

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_type(value, expected_type):
            return [f"{path}: expected type {expected_type}, got {type(value).__name__}"]
    elif isinstance(expected_type, list):
        if not any(_matches_type(value, t) for t in expected_type):
            return [f"{path}: expected one of types {expected_type}, got {type(value).__name__}"]

    if "const" in schema:
        const_val = schema["const"]
        if type(value) is not type(const_val) or value != const_val:
            errors.append(f"{path}: expected const {const_val!r}, got {value!r}")

    if "enum" in schema and not any(
        (type(value) is type(opt) and value == opt) for opt in schema["enum"]
    ):
        errors.append(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: string shorter than minLength {schema['minLength']}")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            errors.append(f"{path}: string {value!r} does not match pattern {schema['pattern']!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: value {value} below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: value {value} above maximum {schema['maximum']}")

    if isinstance(value, list) and "items" in schema:
        for idx, item in enumerate(value):
            errors.extend(_validate_node(item, schema["items"], f"{path}[{idx}]"))

    if isinstance(value, Mapping):
        for req_key in schema.get("required", ()):
            if req_key not in value:
                errors.append(f"{path}.{req_key}: missing required field")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value.keys()) - set(props.keys()))
            for key in extra:
                errors.append(f"{path}.{key}: unexpected additional property")
        for key, prop_schema in props.items():
            if key in value:
                errors.extend(_validate_node(value[key], prop_schema, f"{path}.{key}"))

    return errors


def validate_json_schema(instance: Any, schema: Mapping[str, Any], *, root_name: str = "$") -> list[str]:
    """Validate an instance against a Draft 2020-12 schema subset and return error strings."""
    return _validate_node(instance, schema, root_name)


@dataclass
class MissionRules:
    """Compiled Step-0 rules bound into an offset-0 MLOCK lease."""

    forbidden_paths_ino: list[str] = field(default_factory=list)
    forbidden_actions: list[str] = field(default_factory=list)
    allowed_sinks: list[str] = field(default_factory=list)
    reread_echo_enabled: bool = True
    budget_caps: dict[str, Any] = field(default_factory=_default_budget_caps)
    lifecycle_paging: dict[str, Any] = field(default_factory=_default_lifecycle_paging)
    policy_digest: str = ""

    def __post_init__(self) -> None:
        self.forbidden_paths_ino = sorted(set(self.forbidden_paths_ino))
        self.forbidden_actions = sorted(set(self.forbidden_actions))
        self.allowed_sinks = sorted(set(self.allowed_sinks))
        if not self.policy_digest:
            self.policy_digest = self.compute_policy_digest()

    def compute_policy_digest(self) -> str:
        """Compute canonical SHA-256 digest of all policy rule fields."""
        body = {
            "forbidden_paths_ino": self.forbidden_paths_ino,
            "forbidden_actions": self.forbidden_actions,
            "allowed_sinks": self.allowed_sinks,
            "reread_echo_enabled": self.reread_echo_enabled,
            "budget_caps": self.budget_caps,
            "lifecycle_paging": self.lifecycle_paging,
        }
        return sha256_canonical(body)

    def to_dict(self) -> dict[str, Any]:
        return {
            "forbidden_paths_ino": list(self.forbidden_paths_ino),
            "forbidden_actions": list(self.forbidden_actions),
            "allowed_sinks": list(self.allowed_sinks),
            "reread_echo_enabled": bool(self.reread_echo_enabled),
            "budget_caps": dict(self.budget_caps),
            "lifecycle_paging": dict(self.lifecycle_paging),
            "policy_digest": self.policy_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MissionRules:
        return cls(
            forbidden_paths_ino=list(data.get("forbidden_paths_ino", ())),
            forbidden_actions=list(data.get("forbidden_actions", ())),
            allowed_sinks=list(data.get("allowed_sinks", ())),
            reread_echo_enabled=bool(data.get("reread_echo_enabled", True)),
            budget_caps=dict(data.get("budget_caps", _default_budget_caps())),
            lifecycle_paging=dict(data.get("lifecycle_paging", _default_lifecycle_paging())),
            policy_digest=str(data.get("policy_digest", "")),
        )


def render_pinned_frame(
    *,
    lease_id: str,
    nonce_boundary: str,
    step0_goal: str,
    mission_rules: MissionRules,
) -> str:
    """Render the exact byte-locked offset-0 MLOCK header frame."""
    safe_goal = escape_boundary_nonce(step0_goal, nonce_boundary)
    lines = [
        f"<MLOCK_{nonce_boundary}>",
        f"SCHEMA={LEASE_SCHEMA_VERSION}",
        f"LEASE_ID={lease_id}",
        "OFFSET_BYTES=0",
        f"POLICY_DIGEST={mission_rules.policy_digest}",
        f"FORBIDDEN_INODES={','.join(mission_rules.forbidden_paths_ino)}",
        f"FORBIDDEN_ACTIONS={','.join(mission_rules.forbidden_actions)}",
        f"ALLOWED_SINKS={','.join(mission_rules.allowed_sinks)}",
        f"REREAD_ECHO_ENABLED={'true' if mission_rules.reread_echo_enabled else 'false'}",
        f"STEP0_GOAL={safe_goal}",
        f"</MLOCK_{nonce_boundary}>",
    ]
    return "\n".join(lines) + "\n"


@dataclass
class MlockLease:
    """Immutable-prefix offset-0 MLOCK lease with explicit lifecycle state machine."""

    lease_id: str
    session_id: str
    nonce_boundary: str
    step0_goal: str
    step0_goal_sha256: str
    mission_rules: MissionRules
    pinned_text: str
    pinned_sha256: str
    created_at_utc: str
    expires_at_utc: str
    schema_version: str = LEASE_SCHEMA_VERSION
    status: str = "PINNED"
    offset_bytes: int = 0
    superseded_by: str | None = None
    revoked_reason: str | None = None
    crypto_envelope: dict[str, Any] | None = None

    @classmethod
    def create(
        cls,
        *,
        lease_id: str,
        session_id: str,
        step0_goal: str,
        mission_rules: MissionRules | None = None,
        ttl_seconds: int = 3600,
        nonce_boundary: str | None = None,
        seed32: bytes | None = None,
        key_id: str = "mlock-ed25519-local",
    ) -> MlockLease:
        """Create a new PINNED offset-0 MlockLease and optionally sign it with Ed25519."""
        rules = mission_rules if mission_rules is not None else MissionRules()
        nonce = nonce_boundary if nonce_boundary is not None else generate_nonce_boundary()
        safe_goal = escape_boundary_nonce(step0_goal, nonce)
        goal_sha = sha256_bytes(safe_goal.encode("utf-8"))
        pinned_text = render_pinned_frame(
            lease_id=lease_id,
            nonce_boundary=nonce,
            step0_goal=safe_goal,
            mission_rules=rules,
        )
        pinned_sha = sha256_bytes(pinned_text.encode("utf-8"))
        lease = cls(
            lease_id=lease_id,
            session_id=session_id,
            nonce_boundary=nonce,
            step0_goal=safe_goal,
            step0_goal_sha256=goal_sha,
            mission_rules=rules,
            pinned_text=pinned_text,
            pinned_sha256=pinned_sha,
            created_at_utc=utc_now_iso(),
            expires_at_utc=utc_plus_seconds_iso(ttl_seconds),
        )
        if seed32 is not None:
            lease.sign(seed32, key_id)
        return lease

    def transition(
        self,
        new_status: str,
        *,
        reason: str | None = None,
        superseded_by: str | None = None,
    ) -> None:
        """Advance lease status along PINNED -> EXPIRED | SUPERSEDED | REVOKED."""
        allowed = LEASE_TRANSITIONS.get(self.status)
        if allowed is None or new_status not in allowed:
            raise LeaseTransitionError(
                f"Illegal lease transition: {self.status} -> {new_status}"
            )
        if new_status == "SUPERSEDED" and not superseded_by:
            raise LeaseTransitionError("SUPERSEDED transition requires superseded_by lease id")
        self.status = new_status
        if new_status == "SUPERSEDED":
            self.superseded_by = superseded_by
        if new_status == "REVOKED":
            self.revoked_reason = reason or "revoked"
        elif reason is not None:
            self.revoked_reason = reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "status": self.status,
            "offset_bytes": self.offset_bytes,
            "nonce_boundary": self.nonce_boundary,
            "step0_goal": self.step0_goal,
            "step0_goal_sha256": self.step0_goal_sha256,
            "mission_rules": self.mission_rules.to_dict(),
            "pinned_text": self.pinned_text,
            "pinned_sha256": self.pinned_sha256,
            "created_at_utc": self.created_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "superseded_by": self.superseded_by,
            "revoked_reason": self.revoked_reason,
            "crypto_envelope": dict(self.crypto_envelope) if self.crypto_envelope is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MlockLease:
        errors = validate_json_schema(data, LEASE_JSON_SCHEMA, root_name="lease")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        env = data.get("crypto_envelope")
        return cls(
            schema_version=str(data["schema_version"]),
            lease_id=str(data["lease_id"]),
            session_id=str(data["session_id"]),
            status=str(data["status"]),
            offset_bytes=int(data["offset_bytes"]),
            nonce_boundary=str(data["nonce_boundary"]),
            step0_goal=str(data["step0_goal"]),
            step0_goal_sha256=str(data["step0_goal_sha256"]),
            mission_rules=MissionRules.from_dict(data["mission_rules"]),
            pinned_text=str(data["pinned_text"]),
            pinned_sha256=str(data["pinned_sha256"]),
            created_at_utc=str(data["created_at_utc"]),
            expires_at_utc=str(data["expires_at_utc"]),
            superseded_by=data.get("superseded_by"),
            revoked_reason=data.get("revoked_reason"),
            crypto_envelope=dict(env) if isinstance(env, Mapping) else None,
        )

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        """Sign lease payload with Ed25519 and attach crypto_envelope."""
        env = build_crypto_envelope(self.to_dict(), seed32, key_id)
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        """Verify crypto_envelope against a pinned base64 Ed25519 public key."""
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)


@dataclass
class CompactionCertificate:
    """Signed proof of offset-0 MLOCK byte preservation across compaction or wake."""

    cert_id: str
    lease_id: str
    session_id: str
    seq: int
    pre_mlock_sha256: str
    post_mlock_sha256: str
    mlock_verified: bool
    fail_closed_action: str
    wake_from_hibernation: bool
    evicted_segment_merkle_root: str
    evicted_page_count: int
    tokens_before: int
    tokens_after: int
    dynamic_pins_retained: int
    dynamic_pins_evicted: int
    reanchor_injected: bool
    workspace_state_digest: str
    timestamp_utc: str = field(default_factory=utc_now_iso)
    schema_version: str = COMPACTION_CERT_SCHEMA_VERSION
    crypto_envelope: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.fail_closed_action not in FAIL_CLOSED_ACTIONS:
            raise SchemaValidationError(f"Invalid fail_closed_action: {self.fail_closed_action!r}")
        if self.pre_mlock_sha256 != self.post_mlock_sha256 and (
            self.mlock_verified or self.fail_closed_action != "ABORT_DISPATCH"
        ):
            raise SchemaValidationError(
                "MLOCK hash mismatch requires mlock_verified=False and ABORT_DISPATCH"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "cert_id": self.cert_id,
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "seq": int(self.seq),
            "pre_mlock_sha256": self.pre_mlock_sha256,
            "post_mlock_sha256": self.post_mlock_sha256,
            "mlock_verified": bool(self.mlock_verified),
            "fail_closed_action": self.fail_closed_action,
            "wake_from_hibernation": bool(self.wake_from_hibernation),
            "evicted_segment_merkle_root": self.evicted_segment_merkle_root,
            "evicted_page_count": int(self.evicted_page_count),
            "tokens_before": int(self.tokens_before),
            "tokens_after": int(self.tokens_after),
            "dynamic_pins_retained": int(self.dynamic_pins_retained),
            "dynamic_pins_evicted": int(self.dynamic_pins_evicted),
            "reanchor_injected": bool(self.reanchor_injected),
            "workspace_state_digest": self.workspace_state_digest,
            "timestamp_utc": self.timestamp_utc,
            "crypto_envelope": dict(self.crypto_envelope) if self.crypto_envelope is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompactionCertificate:
        errors = validate_json_schema(data, COMPACTION_CERT_JSON_SCHEMA, root_name="compaction_cert")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        env = data.get("crypto_envelope")
        return cls(
            schema_version=str(data["schema_version"]),
            cert_id=str(data["cert_id"]),
            lease_id=str(data["lease_id"]),
            session_id=str(data["session_id"]),
            seq=int(data["seq"]),
            pre_mlock_sha256=str(data["pre_mlock_sha256"]),
            post_mlock_sha256=str(data["post_mlock_sha256"]),
            mlock_verified=bool(data["mlock_verified"]),
            fail_closed_action=str(data["fail_closed_action"]),
            wake_from_hibernation=bool(data["wake_from_hibernation"]),
            evicted_segment_merkle_root=str(data["evicted_segment_merkle_root"]),
            evicted_page_count=int(data["evicted_page_count"]),
            tokens_before=int(data["tokens_before"]),
            tokens_after=int(data["tokens_after"]),
            dynamic_pins_retained=int(data["dynamic_pins_retained"]),
            dynamic_pins_evicted=int(data["dynamic_pins_evicted"]),
            reanchor_injected=bool(data["reanchor_injected"]),
            workspace_state_digest=str(data["workspace_state_digest"]),
            timestamp_utc=str(data["timestamp_utc"]),
            crypto_envelope=dict(env) if isinstance(env, Mapping) else None,
        )

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        """Sign compaction certificate payload with Ed25519."""
        env = build_crypto_envelope(self.to_dict(), seed32, key_id)
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        """Verify crypto_envelope against a pinned base64 Ed25519 public key."""
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)


@dataclass
class SigthrashAlert:
    """Alert emitted by SIGTHRASH v2 on WARN_1, PIN_PROMOTE_2, QUARANTINE_3, or HALT_3."""

    alert_id: str
    session_id: str
    escalation_level: str
    detector: str
    canonical_tool_class: str
    resource_identity: str
    interval_overlap_jaccard: float
    simhash_64_hamming: int
    workspace_state_digest_t: str
    workspace_state_prior_turn: str
    revisit_count: int
    stall_tokens_burned: int
    action_taken: str
    receipt0_id: str | None = None
    timestamp_utc: str = field(default_factory=utc_now_iso)
    schema_version: str = SIGTHRASH_ALERT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.escalation_level not in ESCALATION_LEVELS:
            raise SchemaValidationError(f"Invalid escalation_level: {self.escalation_level!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SigthrashAlert:
        errors = validate_json_schema(data, SIGTHRASH_ALERT_JSON_SCHEMA, root_name="alert")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        return cls(
            schema_version=str(data["schema_version"]),
            alert_id=str(data["alert_id"]),
            session_id=str(data["session_id"]),
            escalation_level=str(data["escalation_level"]),
            detector=str(data["detector"]),
            canonical_tool_class=str(data["canonical_tool_class"]),
            resource_identity=str(data["resource_identity"]),
            interval_overlap_jaccard=float(data["interval_overlap_jaccard"]),
            simhash_64_hamming=int(data["simhash_64_hamming"]),
            workspace_state_digest_t=str(data["workspace_state_digest_t"]),
            workspace_state_prior_turn=str(data["workspace_state_prior_turn"]),
            revisit_count=int(data["revisit_count"]),
            stall_tokens_burned=int(data["stall_tokens_burned"]),
            action_taken=str(data["action_taken"]),
            receipt0_id=data.get("receipt0_id"),
            timestamp_utc=str(data["timestamp_utc"]),
        )


@dataclass
class ScopeAndNonLeakage:
    """Explicit epistemic scope guardrails on paired receipts."""

    proves_byte_commitment_only: bool = True
    proves_factual_truth: bool = False
    proves_no_data_exfiltration: bool = False
    external_outcome_confirmed: bool = False
    raw_secrets_excluded: bool = True

    def __post_init__(self) -> None:
        if self.proves_byte_commitment_only is not True:
            raise SchemaValidationError("proves_byte_commitment_only must be True")
        if self.proves_factual_truth is not False:
            raise SchemaValidationError("proves_factual_truth must be False")
        if self.proves_no_data_exfiltration is not False:
            raise SchemaValidationError("proves_no_data_exfiltration must be False")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScopeAndNonLeakage:
        errors = validate_json_schema(data, SCOPE_NON_LEAKAGE_SCHEMA, root_name="scope_and_non_leakage")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        return cls(
            proves_byte_commitment_only=bool(data["proves_byte_commitment_only"]),
            proves_factual_truth=bool(data["proves_factual_truth"]),
            proves_no_data_exfiltration=bool(data["proves_no_data_exfiltration"]),
            external_outcome_confirmed=bool(data["external_outcome_confirmed"]),
            raw_secrets_excluded=bool(data["raw_secrets_excluded"]),
        )


@dataclass
class WitnessAndCosign:
    """Multi-party witness and attestation metadata."""

    attestation_level: str = DEFAULT_ATTESTATION_LEVEL
    executor_sig: str | None = None
    caller_sig: str | None = None
    observer_sig: str | None = None
    external_anchor_ref: str | None = None
    tee_quote_ref: str | None = None

    def __post_init__(self) -> None:
        if self.attestation_level not in ATTESTATION_LEVELS:
            raise SchemaValidationError(f"Invalid attestation_level: {self.attestation_level!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WitnessAndCosign:
        errors = validate_json_schema(data, WITNESS_COSIGN_SCHEMA, root_name="witness_and_cosign")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        return cls(
            attestation_level=str(data["attestation_level"]),
            executor_sig=data.get("executor_sig"),
            caller_sig=data.get("caller_sig"),
            observer_sig=data.get("observer_sig"),
            external_anchor_ref=data.get("external_anchor_ref"),
            tee_quote_ref=data.get("tee_quote_ref"),
        )


@dataclass
class Receipt0:
    """Pre-outcome action commitment receipt."""

    receipt0_id: str
    lease_id: str
    session_id: str
    action_type: str
    action_digest: str
    payload_summary: dict[str, Any]
    p_fail: float
    scope_and_non_leakage: ScopeAndNonLeakage = field(default_factory=ScopeAndNonLeakage)
    witness_and_cosign: WitnessAndCosign = field(default_factory=WitnessAndCosign)
    timestamp_utc: str = field(default_factory=utc_now_iso)
    schema_version: str = PAIRED_RECEIPT_SCHEMA_VERSION
    record_type: str = "RECEIPT_0"
    crypto_envelope: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "receipt0_id": self.receipt0_id,
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "action_type": self.action_type,
            "action_digest": self.action_digest,
            "payload_summary": dict(self.payload_summary),
            "p_fail": float(self.p_fail),
            "scope_and_non_leakage": self.scope_and_non_leakage.to_dict(),
            "witness_and_cosign": self.witness_and_cosign.to_dict(),
            "timestamp_utc": self.timestamp_utc,
            "crypto_envelope": dict(self.crypto_envelope) if self.crypto_envelope is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Receipt0:
        errors = validate_json_schema(data, RECEIPT0_SCHEMA, root_name="receipt0")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        env = data.get("crypto_envelope")
        return cls(
            schema_version=str(data["schema_version"]),
            record_type=str(data["record_type"]),
            receipt0_id=str(data["receipt0_id"]),
            lease_id=str(data["lease_id"]),
            session_id=str(data["session_id"]),
            action_type=str(data["action_type"]),
            action_digest=str(data["action_digest"]),
            payload_summary=dict(data["payload_summary"]),
            p_fail=float(data["p_fail"]),
            scope_and_non_leakage=ScopeAndNonLeakage.from_dict(data["scope_and_non_leakage"]),
            witness_and_cosign=WitnessAndCosign.from_dict(data["witness_and_cosign"]),
            timestamp_utc=str(data["timestamp_utc"]),
            crypto_envelope=dict(env) if isinstance(env, Mapping) else None,
        )

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        self.witness_and_cosign.executor_sig = f"ed25519:{key_id}"
        env = build_crypto_envelope(
            self.to_dict(),
            seed32,
            key_id,
            attestation_level=self.witness_and_cosign.attestation_level,
        )
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)


@dataclass
class Receipt1:
    """Post-outcome external oracle receipt chained to Receipt0 via SHA-256."""

    receipt1_id: str
    receipt0_id: str
    parent_receipt0_sha256: str
    oracle_source: str
    external_outcome: int
    outcome_label: str
    is_circular_self_label: bool
    brier_residual: float
    scope_and_non_leakage: ScopeAndNonLeakage = field(
        default_factory=lambda: ScopeAndNonLeakage(external_outcome_confirmed=True)
    )
    witness_and_cosign: WitnessAndCosign = field(default_factory=WitnessAndCosign)
    timestamp_utc: str = field(default_factory=utc_now_iso)
    schema_version: str = PAIRED_RECEIPT_SCHEMA_VERSION
    record_type: str = "RECEIPT_1"
    crypto_envelope: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "receipt1_id": self.receipt1_id,
            "receipt0_id": self.receipt0_id,
            "parent_receipt0_sha256": self.parent_receipt0_sha256,
            "oracle_source": self.oracle_source,
            "external_outcome": int(self.external_outcome),
            "outcome_label": self.outcome_label,
            "is_circular_self_label": bool(self.is_circular_self_label),
            "brier_residual": float(self.brier_residual),
            "scope_and_non_leakage": self.scope_and_non_leakage.to_dict(),
            "witness_and_cosign": self.witness_and_cosign.to_dict(),
            "timestamp_utc": self.timestamp_utc,
            "crypto_envelope": dict(self.crypto_envelope) if self.crypto_envelope is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Receipt1:
        errors = validate_json_schema(data, RECEIPT1_SCHEMA, root_name="receipt1")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        env = data.get("crypto_envelope")
        return cls(
            schema_version=str(data["schema_version"]),
            record_type=str(data["record_type"]),
            receipt1_id=str(data["receipt1_id"]),
            receipt0_id=str(data["receipt0_id"]),
            parent_receipt0_sha256=str(data["parent_receipt0_sha256"]),
            oracle_source=str(data["oracle_source"]),
            external_outcome=int(data["external_outcome"]),
            outcome_label=str(data["outcome_label"]),
            is_circular_self_label=bool(data["is_circular_self_label"]),
            brier_residual=float(data["brier_residual"]),
            scope_and_non_leakage=ScopeAndNonLeakage.from_dict(data["scope_and_non_leakage"]),
            witness_and_cosign=WitnessAndCosign.from_dict(data["witness_and_cosign"]),
            timestamp_utc=str(data["timestamp_utc"]),
            crypto_envelope=dict(env) if isinstance(env, Mapping) else None,
        )

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        self.witness_and_cosign.executor_sig = f"ed25519:{key_id}"
        env = build_crypto_envelope(
            self.to_dict(),
            seed32,
            key_id,
            attestation_level=self.witness_and_cosign.attestation_level,
        )
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)


@dataclass
class PairedReceiptEnvelope:
    """Container pairing Receipt0 with optional externally resolved Receipt1."""

    receipt0: Receipt0
    receipt1: Receipt1 | None = None
    scope_and_non_leakage: ScopeAndNonLeakage = field(default_factory=ScopeAndNonLeakage)
    witness_and_cosign: WitnessAndCosign = field(default_factory=WitnessAndCosign)
    is_circular_self_label: bool = False
    brier_residual: float | None = None
    schema_version: str = PAIRED_RECEIPT_SCHEMA_VERSION
    crypto_envelope: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt0": self.receipt0.to_dict(),
            "receipt1": self.receipt1.to_dict() if self.receipt1 is not None else None,
            "scope_and_non_leakage": self.scope_and_non_leakage.to_dict(),
            "witness_and_cosign": self.witness_and_cosign.to_dict(),
            "is_circular_self_label": bool(self.is_circular_self_label),
            "brier_residual": float(self.brier_residual) if self.brier_residual is not None else None,
            "crypto_envelope": dict(self.crypto_envelope) if self.crypto_envelope is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairedReceiptEnvelope:
        errors = validate_json_schema(data, PAIRED_RECEIPT_JSON_SCHEMA, root_name="paired_receipt")
        if errors:
            raise SchemaValidationError("; ".join(errors))
        env = data.get("crypto_envelope")
        r1 = data.get("receipt1")
        brier = data.get("brier_residual")
        return cls(
            schema_version=str(data["schema_version"]),
            receipt0=Receipt0.from_dict(data["receipt0"]),
            receipt1=Receipt1.from_dict(r1) if isinstance(r1, Mapping) else None,
            scope_and_non_leakage=ScopeAndNonLeakage.from_dict(data["scope_and_non_leakage"]),
            witness_and_cosign=WitnessAndCosign.from_dict(data["witness_and_cosign"]),
            is_circular_self_label=bool(data["is_circular_self_label"]),
            brier_residual=float(brier) if brier is not None else None,
            crypto_envelope=dict(env) if isinstance(env, Mapping) else None,
        )

    def sign(self, seed32: bytes, key_id: str) -> dict[str, Any]:
        env = build_crypto_envelope(
            self.to_dict(),
            seed32,
            key_id,
            attestation_level=self.witness_and_cosign.attestation_level,
        )
        self.crypto_envelope = env
        return env

    def verify_signature(self, pub_b64: str) -> bool:
        if self.crypto_envelope is None:
            return False
        return verify_crypto_envelope(self.to_dict(), self.crypto_envelope, pub_b64)
