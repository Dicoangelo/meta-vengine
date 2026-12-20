"""Day-1 PairedReceiptLedger sealing Receipt0 and externally resolved Receipt1.

Pure Python 3.10+ stdlib only. Enforces SHA-256 parent chaining, Brier residual
scoring, circular self-label flagging, ML-DSA-65 metadata slots, and Round 2
Apex readiness Go/No-Go gate reporting.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mlock.crypto import (
    DEFAULT_ATTESTATION_LEVEL,
    b64_encode,
    generate_ed25519_keypair,
    sha256_canonical,
)
from mlock.spec import (
    PairedReceiptEnvelope,
    Receipt0,
    Receipt1,
    ScopeAndNonLeakage,
    WitnessAndCosign,
    utc_now_iso,
)

_CIRCULAR_ORACLE_TOKENS: frozenset[str] = frozenset(
    {
        "self",
        "self_label",
        "self_eval",
        "self_report",
        "agent_self",
        "agent_claim",
        "model_self",
        "model_self_report",
        "llm_judge_self",
        "circular",
    }
)


def _classify_circularity(
    oracle_source: str,
    *,
    oracle_is_external: bool = True,
    explicit_circular: bool | None = None,
) -> bool:
    """Return True iff outcome label is circular/self-reported rather than external."""
    if not oracle_is_external:
        return True
    if explicit_circular is True:
        return True
    norm = oracle_source.strip().lower()
    if norm in _CIRCULAR_ORACLE_TOKENS:
        return True
    for tok in ("self_label", "self_eval", "self_report", "circular", "agent_claim"):
        if tok in norm:
            return True
    return False


class PairedReceiptLedger:
    """Append-only JSONL ledger of signed (Receipt0, Receipt1) pairs."""

    def __init__(
        self,
        ledger_path: str | Path | None = None,
        *,
        seed32: bytes | None = None,
        key_id: str = "mlock-ed25519-local",
        lease_id: str = "lease-default",
        session_id: str = "session-default",
        attestation_level: str = DEFAULT_ATTESTATION_LEVEL,
    ) -> None:
        if seed32 is None:
            seed32, pub32 = generate_ed25519_keypair()
        else:
            from mlock.crypto import ed25519_public_from_seed

            pub32 = ed25519_public_from_seed(seed32)
        self.seed32 = seed32
        self.pub32 = pub32
        self.public_key_b64 = b64_encode(pub32)
        self.key_id = key_id
        self.lease_id = lease_id
        self.session_id = session_id
        self.attestation_level = attestation_level
        self.ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._envelopes: dict[str, PairedReceiptEnvelope] = {}
        self._order: list[str] = []

    def _append_jsonl(self, record: Mapping[str, Any]) -> None:
        if self.ledger_path is None:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(record), sort_keys=True) + "\n")

    @property
    def envelopes(self) -> list[PairedReceiptEnvelope]:
        return [self._envelopes[rid] for rid in self._order]

    def get(self, receipt0_id: str) -> PairedReceiptEnvelope | None:
        return self._envelopes.get(receipt0_id)

    def record_receipt0(
        self,
        *,
        action_type: str,
        payload_summary: Mapping[str, Any],
        p_fail: float = 0.5,
        action_digest: str | None = None,
        lease_id: str | None = None,
        session_id: str | None = None,
        raw_secrets_excluded: bool = True,
        external_anchor_ref: str | None = None,
        tee_quote_ref: str | None = None,
        caller_sig: str | None = None,
        observer_sig: str | None = None,
        receipt0_id: str | None = None,
    ) -> Receipt0:
        """Create, sign, append, and return a pre-outcome Receipt0."""
        if isinstance(p_fail, bool) or not (0.0 <= float(p_fail) <= 1.0):
            raise ValueError(f"p_fail must be in [0.0, 1.0], got {p_fail!r}")
        eff_lease = lease_id if lease_id is not None else self.lease_id
        eff_session = session_id if session_id is not None else self.session_id
        rid = receipt0_id or f"r0-{eff_session}-{len(self._order):04d}-{uuid.uuid4().hex[:8]}"
        summary = dict(payload_summary)
        digest = action_digest if action_digest is not None else sha256_canonical(summary)
        scope = ScopeAndNonLeakage(
            proves_byte_commitment_only=True,
            proves_factual_truth=False,
            proves_no_data_exfiltration=False,
            external_outcome_confirmed=False,
            raw_secrets_excluded=raw_secrets_excluded,
        )
        witness = WitnessAndCosign(
            attestation_level=self.attestation_level,
            caller_sig=caller_sig,
            observer_sig=observer_sig,
            external_anchor_ref=external_anchor_ref,
            tee_quote_ref=tee_quote_ref,
        )
        r0 = Receipt0(
            receipt0_id=rid,
            lease_id=eff_lease,
            session_id=eff_session,
            action_type=action_type,
            action_digest=digest,
            payload_summary=summary,
            p_fail=float(p_fail),
            scope_and_non_leakage=scope,
            witness_and_cosign=witness,
            timestamp_utc=utc_now_iso(),
        )
        r0.sign(self.seed32, self.key_id)
        envelope = PairedReceiptEnvelope(
            receipt0=r0,
            receipt1=None,
            scope_and_non_leakage=scope,
            witness_and_cosign=witness,
            is_circular_self_label=False,
            brier_residual=None,
        )
        envelope.sign(self.seed32, self.key_id)
        self._envelopes[rid] = envelope
        self._order.append(rid)
        self._append_jsonl(r0.to_dict())
        return r0

    def resolve_external_oracle(
        self,
        receipt0_id: str,
        *,
        external_outcome: int,
        oracle_source: str,
        outcome_label: str,
        oracle_is_external: bool = True,
        explicit_circular: bool | None = None,
        external_anchor_ref: str | None = None,
        caller_sig: str | None = None,
        observer_sig: str | None = None,
        tee_quote_ref: str | None = None,
    ) -> Receipt1:
        """Seal Receipt1 chained to Receipt0 with Brier residual and circularity check."""
        if receipt0_id not in self._envelopes:
            raise KeyError(f"Unknown receipt0_id: {receipt0_id!r}")
        if isinstance(external_outcome, bool) or external_outcome not in (0, 1):
            raise ValueError(f"external_outcome must be int 0 or 1, got {external_outcome!r}")
        env = self._envelopes[receipt0_id]
        r0 = env.receipt0
        is_circular = _classify_circularity(
            oracle_source,
            oracle_is_external=oracle_is_external,
            explicit_circular=explicit_circular,
        )
        parent_sha = sha256_canonical(r0.to_dict())
        brier = (float(r0.p_fail) - float(external_outcome)) ** 2
        scope = ScopeAndNonLeakage(
            proves_byte_commitment_only=True,
            proves_factual_truth=False,
            proves_no_data_exfiltration=False,
            external_outcome_confirmed=not is_circular,
            raw_secrets_excluded=r0.scope_and_non_leakage.raw_secrets_excluded,
        )
        witness = WitnessAndCosign(
            attestation_level=self.attestation_level,
            caller_sig=caller_sig or r0.witness_and_cosign.caller_sig,
            observer_sig=observer_sig or r0.witness_and_cosign.observer_sig,
            external_anchor_ref=external_anchor_ref or r0.witness_and_cosign.external_anchor_ref,
            tee_quote_ref=tee_quote_ref or r0.witness_and_cosign.tee_quote_ref,
        )
        r1 = Receipt1(
            receipt1_id=f"r1-{receipt0_id}-{uuid.uuid4().hex[:8]}",
            receipt0_id=receipt0_id,
            parent_receipt0_sha256=parent_sha,
            oracle_source=oracle_source,
            external_outcome=int(external_outcome),
            outcome_label=outcome_label,
            is_circular_self_label=is_circular,
            brier_residual=brier,
            scope_and_non_leakage=scope,
            witness_and_cosign=witness,
            timestamp_utc=utc_now_iso(),
        )
        r1.sign(self.seed32, self.key_id)
        updated = PairedReceiptEnvelope(
            receipt0=r0,
            receipt1=r1,
            scope_and_non_leakage=scope,
            witness_and_cosign=witness,
            is_circular_self_label=is_circular,
            brier_residual=brier,
        )
        updated.sign(self.seed32, self.key_id)
        self._envelopes[receipt0_id] = updated
        self._append_jsonl(r1.to_dict())
        return r1

    def resolve_pytest_outcome(
        self,
        receipt0_id: str,
        *,
        returncode: int,
        failures: int = 0,
        passed: int = 0,
        external_anchor_ref: str | None = None,
    ) -> Receipt1:
        """Resolve Receipt1 from external pytest return code and failure count."""
        outcome = 1 if (returncode != 0 or failures > 0) else 0
        label = f"pytest_fail_{failures}" if outcome == 1 else f"pytest_pass_{passed}"
        return self.resolve_external_oracle(
            receipt0_id,
            external_outcome=outcome,
            oracle_source="pytest",
            outcome_label=label,
            oracle_is_external=True,
            external_anchor_ref=external_anchor_ref,
        )

    def resolve_git_revert_outcome(
        self,
        receipt0_id: str,
        *,
        reverted: bool,
        commit_sha: str | None = None,
    ) -> Receipt1:
        """Resolve Receipt1 from external git revert observation."""
        outcome = 1 if reverted else 0
        label = "git_reverted" if reverted else "git_retained"
        return self.resolve_external_oracle(
            receipt0_id,
            external_outcome=outcome,
            oracle_source="git_revert",
            outcome_label=label,
            oracle_is_external=True,
            external_anchor_ref=commit_sha,
        )

    def to_bundle_receipts(self) -> list[dict[str, Any]]:
        """Serialize all paired receipt envelopes for offline verify_bundle()."""
        return [self._envelopes[rid].to_dict() for rid in self._order]

    def apex_readiness_summary(
        self,
        *,
        pilot_min_n: int = 50,
        pilot_min_positives: int = 10,
        public_min_n: int = 200,
        public_min_positives: int = 30,
        min_base_rate: float = 0.05,
        max_base_rate: float = 0.95,
    ) -> dict[str, Any]:
        """Compute Round 2's 4 Go/No-Go readiness gates over non-circular resolved pairs."""
        total = len(self._order)
        all_resolved = [
            env.receipt1 for env in self._envelopes.values() if env.receipt1 is not None
        ]
        circular = [r1 for r1 in all_resolved if r1.is_circular_self_label]
        external = [r1 for r1 in all_resolved if not r1.is_circular_self_label]

        n_resolved = len(external)
        positives = sum(r1.external_outcome for r1 in external)
        base_rate_q = (positives / n_resolved) if n_resolved > 0 else 0.0
        bernoulli_var = base_rate_q * (1.0 - base_rate_q)
        mean_brier = (
            sum(r1.brier_residual for r1 in external) / n_resolved if n_resolved > 0 else None
        )

        gate_non_circular = n_resolved > 0 and len(circular) == 0
        gate_base_rate = n_resolved > 0 and (min_base_rate <= base_rate_q <= max_base_rate)
        gate_brier_beats_climatology = (
            mean_brier is not None and mean_brier < bernoulli_var
        )

        ready_pilot = (
            gate_non_circular
            and n_resolved >= pilot_min_n
            and positives >= pilot_min_positives
            and gate_base_rate
        )
        ready_public = (
            gate_non_circular
            and n_resolved >= public_min_n
            and positives >= public_min_positives
            and gate_base_rate
            and gate_brier_beats_climatology
        )

        return {
            "n_total": total,
            "n_resolved": n_resolved,
            "n_circular_excluded": len(circular),
            "positives": positives,
            "base_rate_q": round(base_rate_q, 6),
            "bernoulli_variance_factor": round(bernoulli_var, 6),
            "mean_brier": round(mean_brier, 6) if mean_brier is not None else None,
            "ready_for_directional_pilot": ready_pilot,
            "ready_for_public_claim": ready_public,
            "gates": {
                "external_non_circular_oracle": gate_non_circular,
                "pilot_sample_and_positives": (
                    n_resolved >= pilot_min_n and positives >= pilot_min_positives
                ),
                "public_sample_and_positives": (
                    n_resolved >= public_min_n and positives >= public_min_positives
                ),
                "base_rate_variance_band": gate_base_rate,
                "brier_beats_base_rate_climatology": gate_brier_beats_climatology,
            },
        }
