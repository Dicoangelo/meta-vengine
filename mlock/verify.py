"""Standalone zero-dependency offline verifier for mlock-lease v0.1 bundles."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mlock.crypto import sha256_bytes, sha256_canonical, verify_crypto_envelope
from mlock.spec import (
    COMPACTION_CERT_JSON_SCHEMA,
    LEASE_JSON_SCHEMA,
    PAIRED_RECEIPT_JSON_SCHEMA,
    RECEIPT0_SCHEMA,
    RECEIPT1_SCHEMA,
    SIGTHRASH_ALERT_JSON_SCHEMA,
    MissionRules,
    validate_json_schema,
)


def _resolve_pinned_key(
    envelope: Any,
    default_pub_b64: str,
    trusted_keys: Mapping[str, str],
) -> str:
    if isinstance(envelope, Mapping):
        key_id = envelope.get("key_id")
        if isinstance(key_id, str) and key_id in trusted_keys:
            return trusted_keys[key_id]
    return default_pub_b64


def verify_bundle(
    bundle: Mapping[str, Any],
    *,
    pinned_pub_b64: str | None = None,
) -> dict[str, Any]:
    """Verify lease, compaction certificates, alerts, and paired receipt chains offline."""
    errors: list[str] = []
    checked = {
        "lease": False,
        "compaction_certs": 0,
        "alerts": 0,
        "paired_receipts": 0,
        "receipt1_links": 0,
    }

    if not isinstance(bundle, Mapping):
        return {
            "valid": False,
            "schema_version": "mlock.verify_result.v0.1",
            "lease_id": None,
            "checked": checked,
            "errors": ["bundle must be a JSON object"],
        }

    lease = bundle.get("lease")
    if not isinstance(lease, Mapping):
        errors.append("bundle.lease: missing or invalid object")
        return {
            "valid": False,
            "schema_version": "mlock.verify_result.v0.1",
            "lease_id": None,
            "checked": checked,
            "errors": errors,
        }

    lease_errors = validate_json_schema(lease, LEASE_JSON_SCHEMA, root_name="lease")
    errors.extend(lease_errors)

    lease_env = lease.get("crypto_envelope")
    trusted_keys: dict[str, str] = {}
    raw_trusted = bundle.get("trusted_keys")
    if isinstance(raw_trusted, Mapping):
        for k, v in raw_trusted.items():
            if isinstance(k, str) and isinstance(v, str):
                trusted_keys[k] = v

    if pinned_pub_b64 is not None:
        default_pub = pinned_pub_b64
        trusted_keys = {}
    elif isinstance(bundle.get("public_key_b64"), str):
        default_pub = str(bundle["public_key_b64"])
    elif isinstance(lease_env, Mapping) and isinstance(lease_env.get("public_key_b64"), str):
        default_pub = str(lease_env["public_key_b64"])
    else:
        default_pub = ""

    if not default_pub:
        errors.append("lease.crypto_envelope: missing Ed25519 public key")
    elif not isinstance(lease_env, Mapping):
        errors.append("lease.crypto_envelope: missing signature envelope")
    else:
        lease_pub = _resolve_pinned_key(lease_env, default_pub, trusted_keys)
        if not verify_crypto_envelope(lease, lease_env, lease_pub):
            errors.append("lease.crypto_envelope: Ed25519 signature or payload hash mismatch")

    pinned_text = lease.get("pinned_text")
    pinned_sha = lease.get("pinned_sha256")
    if isinstance(pinned_text, str) and isinstance(pinned_sha, str):
        actual_pinned_sha = sha256_bytes(pinned_text.encode("utf-8"))
        if actual_pinned_sha != pinned_sha:
            errors.append(
                f"lease.pinned_sha256: mismatch (expected {pinned_sha}, computed {actual_pinned_sha})"
            )

    goal = lease.get("step0_goal")
    goal_sha = lease.get("step0_goal_sha256")
    if isinstance(goal, str) and isinstance(goal_sha, str):
        actual_goal_sha = sha256_bytes(goal.encode("utf-8"))
        if actual_goal_sha != goal_sha:
            errors.append(
                f"lease.step0_goal_sha256: mismatch (expected {goal_sha}, computed {actual_goal_sha})"
            )

    raw_rules = lease.get("mission_rules")
    if isinstance(raw_rules, Mapping):
        try:
            rules = MissionRules.from_dict(raw_rules)
            computed_policy = rules.compute_policy_digest()
            if rules.policy_digest != computed_policy:
                errors.append(
                    f"lease.mission_rules.policy_digest: mismatch "
                    f"(expected {rules.policy_digest}, computed {computed_policy})"
                )
        except Exception as exc:
            errors.append(f"lease.mission_rules: invalid rules ({exc})")

    checked["lease"] = True
    lease_id = lease.get("lease_id")
    session_id = lease.get("session_id")

    certs = bundle.get("compaction_certs", [])
    if not isinstance(certs, list):
        errors.append("bundle.compaction_certs: expected list")
        certs = []

    for idx, cert in enumerate(certs):
        prefix = f"compaction_certs[{idx}]"
        if not isinstance(cert, Mapping):
            errors.append(f"{prefix}: expected object")
            continue
        errors.extend(validate_json_schema(cert, COMPACTION_CERT_JSON_SCHEMA, root_name=prefix))
        checked["compaction_certs"] += 1
        if cert.get("lease_id") != lease_id:
            errors.append(f"{prefix}.lease_id: does not match bundle lease_id")
        pre_sha = cert.get("pre_mlock_sha256")
        post_sha = cert.get("post_mlock_sha256")
        if pre_sha != post_sha:
            errors.append(f"{prefix}: pre_mlock_sha256 != post_mlock_sha256")
        if isinstance(pinned_sha, str) and pre_sha != pinned_sha:
            errors.append(f"{prefix}: pre_mlock_sha256 does not match lease.pinned_sha256")
        if cert.get("mlock_verified") is not True:
            errors.append(f"{prefix}.mlock_verified: expected True")
        if cert.get("fail_closed_action") != "CONTINUE":
            errors.append(f"{prefix}.fail_closed_action: expected CONTINUE")
        env = cert.get("crypto_envelope")
        if not isinstance(env, Mapping):
            errors.append(f"{prefix}.crypto_envelope: missing signature envelope")
        elif default_pub:
            cert_pub = _resolve_pinned_key(env, default_pub, trusted_keys)
            if not verify_crypto_envelope(cert, env, cert_pub):
                errors.append(f"{prefix}.crypto_envelope: Ed25519 signature or payload hash mismatch")

    alerts = bundle.get("alerts", [])
    if not isinstance(alerts, list):
        errors.append("bundle.alerts: expected list")
        alerts = []

    for idx, alert in enumerate(alerts):
        prefix = f"alerts[{idx}]"
        if not isinstance(alert, Mapping):
            errors.append(f"{prefix}: expected object")
            continue
        errors.extend(validate_json_schema(alert, SIGTHRASH_ALERT_JSON_SCHEMA, root_name=prefix))
        checked["alerts"] += 1
        if alert.get("session_id") != session_id:
            errors.append(f"{prefix}.session_id: does not match bundle session_id")

    receipts = bundle.get("paired_receipts", [])
    if not isinstance(receipts, list):
        errors.append("bundle.paired_receipts: expected list")
        receipts = []

    for idx, entry in enumerate(receipts):
        prefix = f"paired_receipts[{idx}]"
        if not isinstance(entry, Mapping):
            errors.append(f"{prefix}: expected object")
            continue
        checked["paired_receipts"] += 1
        if "receipt0" in entry:
            errors.extend(validate_json_schema(entry, PAIRED_RECEIPT_JSON_SCHEMA, root_name=prefix))
            r0 = entry.get("receipt0")
            r1 = entry.get("receipt1")
            env_outer = entry.get("crypto_envelope")
            if isinstance(env_outer, Mapping) and default_pub:
                outer_pub = _resolve_pinned_key(env_outer, default_pub, trusted_keys)
                if not verify_crypto_envelope(entry, env_outer, outer_pub):
                    errors.append(f"{prefix}.crypto_envelope: Ed25519 signature mismatch")
        else:
            errors.extend(validate_json_schema(entry, RECEIPT0_SCHEMA, root_name=prefix))
            r0 = entry
            r1 = None

        if not isinstance(r0, Mapping):
            errors.append(f"{prefix}.receipt0: missing or invalid object")
            continue
        if r0.get("lease_id") != lease_id:
            errors.append(f"{prefix}.receipt0.lease_id: does not match bundle lease_id")
        r0_env = r0.get("crypto_envelope")
        if not isinstance(r0_env, Mapping):
            errors.append(f"{prefix}.receipt0.crypto_envelope: missing signature envelope")
        elif default_pub:
            r0_pub = _resolve_pinned_key(r0_env, default_pub, trusted_keys)
            if not verify_crypto_envelope(r0, r0_env, r0_pub):
                errors.append(f"{prefix}.receipt0.crypto_envelope: Ed25519 signature mismatch")

        if r1 is not None:
            if not isinstance(r1, Mapping):
                errors.append(f"{prefix}.receipt1: expected object or null")
                continue
            errors.extend(validate_json_schema(r1, RECEIPT1_SCHEMA, root_name=f"{prefix}.receipt1"))
            checked["receipt1_links"] += 1
            if r1.get("receipt0_id") != r0.get("receipt0_id"):
                errors.append(f"{prefix}.receipt1.receipt0_id: mismatch with receipt0")
            expected_parent_sha = sha256_canonical(r0)
            if r1.get("parent_receipt0_sha256") != expected_parent_sha:
                errors.append(
                    f"{prefix}.receipt1.parent_receipt0_sha256: chain mismatch "
                    f"(expected {expected_parent_sha}, got {r1.get('parent_receipt0_sha256')})"
                )
            p_fail = r0.get("p_fail")
            outcome = r1.get("external_outcome")
            brier = r1.get("brier_residual")
            if (
                isinstance(p_fail, (int, float))
                and not isinstance(p_fail, bool)
                and isinstance(outcome, int)
                and not isinstance(outcome, bool)
                and isinstance(brier, (int, float))
                and not isinstance(brier, bool)
            ):
                expected_brier = (float(p_fail) - float(outcome)) ** 2
                if abs(float(brier) - expected_brier) > 1e-9:
                    errors.append(
                        f"{prefix}.receipt1.brier_residual: mismatch "
                        f"(expected {expected_brier:.9f}, got {brier})"
                    )
            r1_env = r1.get("crypto_envelope")
            if not isinstance(r1_env, Mapping):
                errors.append(f"{prefix}.receipt1.crypto_envelope: missing signature envelope")
            elif default_pub:
                r1_pub = _resolve_pinned_key(r1_env, default_pub, trusted_keys)
                if not verify_crypto_envelope(r1, r1_env, r1_pub):
                    errors.append(f"{prefix}.receipt1.crypto_envelope: Ed25519 signature mismatch")

    return {
        "valid": len(errors) == 0,
        "schema_version": "mlock.verify_result.v0.1",
        "lease_id": lease_id if isinstance(lease_id, str) else None,
        "checked": checked,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline zero-dependency verifier for mlock-lease v0.1 bundles."
    )
    parser.add_argument("bundle", type=Path, help="Path to JSON bundle file")
    parser.add_argument(
        "--pubkey",
        default=None,
        help="Optional pinned base64 Ed25519 public key overriding bundle metadata",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON verification output",
    )
    args = parser.parse_args(argv)

    try:
        raw_bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        result = {
            "valid": False,
            "schema_version": "mlock.verify_result.v0.1",
            "lease_id": None,
            "checked": {},
            "errors": [f"failed to load bundle: {exc}"],
        }
        print(json.dumps(result, indent=2) if args.json else f"FAIL: {result['errors'][0]}")
        return 1

    result = verify_bundle(raw_bundle, pinned_pub_b64=args.pubkey)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif result["valid"]:
        c = result["checked"]
        print(
            f"VERIFIED lease={result['lease_id']} "
            f"certs={c['compaction_certs']} alerts={c['alerts']} "
            f"receipts={c['paired_receipts']} links={c['receipt1_links']}"
        )
    else:
        print(f"FAIL lease={result['lease_id']} errors={len(result['errors'])}")
        for err in result["errors"]:
            print(f"  - {err}")
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
