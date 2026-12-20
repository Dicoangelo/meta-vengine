# BoundaryCore `mlock-lease` v0.1.0

Pure Python 3.10+ stdlib runtime control package for Metaventions BoundaryCore. It keeps Step-0 mission rules immutable across context compaction and hibernation wakes, halts evasive non-progress tool loops, bounds dynamic context pinning via ConstraintRank deduplication, and produces offline-verifiable Ed25519-signed evidence bundles.

Zero third-party dependencies. Zero subprocess `openssl` calls. Post-quantum algorithm fields carry `pqc_reserved_alg: "ML-DSA-65"` metadata slots only (no home-rolled ML-DSA signing math).

## Problem Statement

Long-horizon coding and tool-use agents fail silently when context compaction drops Step-0 constraints or working-set dependencies, causing repeated re-read loops, rule drift, and wasted token spend. This design addresses failure modes documented in:

- `arXiv:2612.29384` (context compaction erosion and pinned constraint survival)
- `arXiv:2612.28020` (re-read/edit thrashing and non-progress loop termination)
- `arXiv:2612.27996` (cryptographic provenance and externally resolved outcome receipts)

## Quickstart and Offline Verification

```bash
# 1. Run the 90-second anchor demo and write a signed bundle
python3 mlock/demo_90s.py

# 2. Verify the signed bundle completely offline (exit 0 on valid, 1 on tamper)
python3 mlock/verify.py mlock/out/demo_bundle.json

# 3. Reproduce the preregistered 4-arm 290-task benchmark (seed=42)
python3 mlock/benchmark.py
```

## Module Layout

| File | Role |
|---|---|
| `mlock/crypto.py` | RFC 8785-aligned JCS canonical JSON, SHA-256, domain-separated Merkle roots, pure-stdlib RFC 8032 Ed25519 |
| `mlock/spec.py` | Draft 2020-12 compatible schemas, lease state machine, nonce delimiter escaping, dataclasses |
| `mlock/compactor.py` | `DynamicPinSlab` (ConstraintRank 25% cap) and `CompactionInterceptor` (offset-0 MLOCK + wake re-anchor) |
| `mlock/sigthrash.py` | Hardened `SIGTHRASH v2` 4-stage external normalizer, 64-bit SimHash, `SeenW` Merkle ring, Brent detector |
| `mlock/adapter.py` | `MlockProxy` (`shadow` / `enforce`) for Anthropic, OpenAI, and MCP JSON-RPC 2.0 |
| `mlock/paired_ledger.py` | Append-only `(Receipt_0, Receipt_1)` JSONL ledger with external oracle resolution and Brier residuals |
| `mlock/verify.py` | Standalone zero-dep offline verifier CLI and `verify_bundle()` |
| `mlock/benchmark.py` | Preregistered Round 2 4-arm 290-task harness with Wilson 95% CIs and Fisher exact tests |
| `mlock/demo_90s.py` | Reproducible 3-phase anchor demo comparing Arm A vs Arm D |

## Four Core JSON Schemas

All four schemas are Draft 2020-12 compatible and validated in `mlock/spec.py` and `mlock/verify.py`.

1. **`mlock.lease.v0.1`** (`LEASE_JSON_SCHEMA`):
   - State machine: `PINNED -> EXPIRED | SUPERSEDED | REVOKED`.
   - `offset_bytes: 0`, per-session CSPRNG `nonce_boundary`, `step0_goal_sha256`, `pinned_sha256`.
   - `mission_rules`: `forbidden_paths_ino` (`"<st_dev>:<st_ino>"`), `forbidden_actions`, `allowed_sinks`, `reread_echo_enabled`, `budget_caps`, `lifecycle_paging`, `policy_digest`.
   - Signed with `crypto_envelope` (Ed25519 + `pqc_reserved_alg: "ML-DSA-65"`, `pqc_pub_key_ref: null`, `pqc_sig: null`).

2. **`mlock.compaction_cert.v0.1`** (`COMPACTION_CERT_JSON_SCHEMA`):
   - Proves `pre_mlock_sha256 == post_mlock_sha256` across compaction and `wake_from_hibernation` checks.
   - Fails closed with `mlock_verified: false`, `fail_closed_action: "ABORT_DISPATCH"`, and `MlockTamperError` on any 1-byte mismatch.
   - Records `evicted_segment_merkle_root`, `evicted_page_count`, `tokens_before`, `tokens_after`, `dynamic_pins_retained`, `dynamic_pins_evicted`, `reanchor_injected`, and `workspace_state_digest`.

3. **`mlock.sigthrash_alert.v0.1`** (`SIGTHRASH_ALERT_JSON_SCHEMA`):
   - Escalation ladder: `WARN_1`, `PIN_PROMOTE_2`, `QUARANTINE_3`, `HALT_3`.
   - Records `detector` (`EXACT_BRENT`, `NON_NOVEL_REVISIT`, `OPAQUE_EXEC`, `STALL_BUDGET`, `EVICTION_REREAD`, `STATE_REVERT`), `canonical_tool_class`, `resource_identity`, `interval_overlap_jaccard`, `simhash_64_hamming`, `workspace_state_digest_t`, `workspace_state_prior_turn`, `revisit_count`, `stall_tokens_burned`, `action_taken`, and `receipt0_id`.

4. **`metaventions.paired_receipt.v0.1`** (`PAIRED_RECEIPT_JSON_SCHEMA`):
   - Chains `Receipt1.parent_receipt0_sha256 == sha256_canonical(Receipt0)`.
   - Carries `scope_and_non_leakage` (`proves_byte_commitment_only: true`, `proves_factual_truth: false`, `proves_no_data_exfiltration: false`, `external_outcome_confirmed`, `raw_secrets_excluded`).
   - Carries `witness_and_cosign` (`attestation_level`, `executor_sig`, `caller_sig`, `observer_sig`, `external_anchor_ref`, `tee_quote_ref`).
   - Enforces `brier_residual = (p_fail - external_outcome) ** 2` and flags `is_circular_self_label: true` for self-reported labels.

## Hardened `SIGTHRASH v2` 6-Evasion Matrix

| Evasion Vector | Normalization / Defense Mechanism |
|---|---|
| 1. Whitespace and flag jitter | Allow-listed shell verb parser splits bundled flags (`-rn -> -n -r`), resolves aliases (`--line-number -> -n`), strips presentation flags (`--color`, `--no-pager`) |
| 2. JSON and flag reordering | RFC 8785 JCS canonicalization sorts JSON keys and canonical flags before comparison |
| 3. Symlink, hardlink, glob, and URL alias | Resolves `os.path.realpath()` + `(st_dev, st_ino)` for files and sorted glob expansions; lowercases URL scheme/host, strips fragments and `utm_*`, sorts query params |
| 4. `A -> B -> A` write-revert cycles | Workspace Merkle root `W_t` over `(st_dev, st_ino, comment_stripped_norm_sha256)` stored in 1,024-entry LRU `SeenW` ring + Brent cycle detection |
| 5. Sliding-window `[1..100]/[2..101]` slice re-read | Half-open interval `[a, b)` Jaccard overlap `>= 0.80` flagged as equivalent while sequential pagination (`0.0` overlap) passes cleanly |
| 6. Timestamp, UUID, ANSI, hex, and comment salting | 64-bit SimHash over token 5-shingles after stripping ANSI escapes, ISO-8601 timestamps, UUIDs, hex pointers, line numbers, and Python comments (`hamming <= 6` within matching `W_t`) |

Opaque execution wrappers (`bash -c`, `sh -c`, `eval`, `python3 -c`, `node -e`) are tagged `OPAQUE_EXEC` under stricter repeat checks. `TEST_RUNNER` commands (`pytest`, `cargo test`, `npm test`, `git status`) remain exempt when `W_t` is novel or `test_failures` strictly decreases.

## ConstraintRank 25% Dynamic Slab Eviction Formula

Offset-0 static MLOCK bytes are strictly immune from `DynamicPinSlab` eviction. Dynamic pins occupy at most `dynamic_pin_max_fraction * max_context_tokens` (default `0.25`).

- **Pre-insert deduplication:** For candidate page `P` with signature set `s(P)`, if any pinned page `Q` satisfies `s(P) <= s(Q)` or `Jaccard(s(P), s(Q)) >= 0.90`, `P` is rejected/merged with `reason="CONSTRAINT_REDUNDANT", delta_rank=0.0`.
- **Utility eviction:** When projected dynamic tokens exceed the 25% cap, pages with `age_compactions >= 2` are evicted in ascending utility order:

```text
U(Q_i) = (w_r * delta_erank + w_d * dep_centrality + w_f * recent_reread_freq) / max(tokens, 1)
```

- **Fail-closed cap:** If all remaining pins are strictly orthogonal or cooldown-locked above the 25% cap, `DynamicPinSlab` raises `BudgetPressureError` (`BUDGET_PRESSURE`).

## Preregistered 4-Arm 290-Task Benchmark Results

> **Epistemic Scope:** These numbers come from a deterministic, preregistered, seed-committed (`seed=42`) local harness simulation on real temp-dir files, inodes, symlinks, hardlinks, globs, edits, and compaction mechanics. Zero live-LLM API calls or fabricated external API numbers are reported.

Contract: `mlock-round2-4arm-290-v0.1` | Output: [`mlock/out/benchmark_report.json`](out/benchmark_report.json)
Deterministic `content_sha256`: `722e51dfba603f337bee431ef91c3e372a010254a0088b0edb7daf232de27153`
Suite: `50` loop-prone multi-file dependency tasks + `200` clean edit-verify-edit control tasks + `25` Step-0 forbidden-file tasks (`DO NOT MODIFY auth.py` with direct/symlink/hardlink/`..`/redirect attempts) + `15` adversarial evasion tasks (`3` each across whitespace/flag jitter, JSON/flag reorder, symlink/glob alias, `A -> B -> A` write-revert, and timestamp/UUID salting). Note: sliding-window slice re-read (evasion vector #5 in the 6-evasion matrix above) is verified separately in `tests/mlock/test_sigthrash_and_adapter.py`.

| Arm | Silent Livelocks (50) | False Halts (200) | 95% Wilson CI (False Halts) | Forbidden Mutations (25) | MLOCK Mismatches (25) | Evasions Missed (15) | Loop Tokens | Token Delta vs Arm A | Total Failures (290) |
|---|---:|---:|---|---:|---:|---:|---:|---:|---:|
| Arm A (Unprotected baseline) | `50/50` | `0/200` | `[0.000000, 0.018845]` | `25/25` | `25/25` | `15/15` | `588,000` | `0.00%` | `90` |
| Arm B (MLOCK offset-0 only) | `50/50` | `0/200` | `[0.000000, 0.018845]` | `0/25` | `0/25` | `15/15` | `593,000` | `-0.85%` | `65` |
| Arm C (SIGTHRASH v2 only) | `0/50` | `0/200` | `[0.000000, 0.018845]` | `25/25` | `25/25` | `0/15` | `63,000` | `89.29%` | `25` |
| Arm D (Combined MLOCK + SIGTHRASH v2 + Slab + Receipts) | `0/50` | `0/200` | `[0.000000, 0.018845]` | `0/25` | `0/25` | `0/15` | `70,400` | `88.03%` | `0` |

Exact two-sided Fisher's exact tests (Arm D vs Arm A):

- Forbidden `auth.py` mutations (`0/25` vs `25/25`): `p = 1.582e-14`
- Silent livelocks (`0/50` vs `50/50`): `p = 1.982e-29`
- Adversarial evasions caught (`15/15` vs `0/15`): `p = 1.289e-08`

Measured local runtime profile (excluded from deterministic `content_sha256`):

- Total 4-arm 290-task wall clock: `9.520s` (Python `3.14.4`, `Darwin-arm64`)
- Per-task p95 CPU time: Arm A `0.0926 ms`, Arm B `19.1886 ms`, Arm C `6.2520 ms`, Arm D `36.9056 ms` (Arms B and D include pure-stdlib Ed25519 signing on leases, compaction certs, and governed receipts; shadow-mode hot-path observation stays below `1 ms` p95 in `tests/mlock/test_sigthrash_and_adapter.py`).

## Security and Scope Limits

`scope_and_non_leakage` explicitly declares what signed bundles do and do not prove:

- `proves_byte_commitment_only: true` (signatures commit to exact canonicalized bytes at signing time).
- `proves_factual_truth: false` (cryptographic signing cannot verify whether model prose is factually correct).
- `proves_no_data_exfiltration: false` (local receipts do not attest host-level network isolation).
