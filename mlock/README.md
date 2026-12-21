# BoundaryCore `mlock-lease` v0.3.1

Pure Python 3.10+ stdlib pre-trust AI Hulud repository firewall (`mlock scan-repo`), universal HTTP/SSE/MCP reverse proxy, lossless virtual-memory compaction vault, 7-format shadow trace auditor, SIGTHRASH v2 loop halts, and standalone zero-dependency JS/WebCrypto verifier for Metaventions BoundaryCore. It blocks silent auto-exec hooks, poisoned MCP configs, invisible Unicode/HTML injections, symlink escapes, and oversized hidden loaders before agents open a repo; keeps Step-0 mission rules immutable across context compaction and hibernation wakes; pages evicted context out to a content-addressed `zlib-9` Merkle vault with `0`-byte-loss reconstruction; normalizes actions across 8 domain-agnostic URI schemes (`fs://`, `shell://`, `http://`, `sql://`, `trade://`, `browser://`, `mcp://`, `generic://`); and emits offline-verifiable Ed25519-signed evidence bundles verifiable in Python and JavaScript/WebCrypto.

Zero third-party dependencies (`dependencies = []` in `pyproject.toml`, zero npm packages in `mlock/verify.mjs`). Zero subprocess `openssl` calls. Post-quantum algorithm fields carry `pqc_reserved_alg: "ML-DSA-65"` metadata slots only (no home-rolled ML-DSA signing math).

## Problem Statement

Long-horizon coding and tool-use agents fail silently when context compaction drops Step-0 constraints or working-set dependencies, causing repeated re-read loops, rule drift, and wasted token spend. This design addresses failure modes documented in:

- `arXiv:2612.29384` (context compaction erosion and pinned constraint survival)
- `arXiv:2612.28020` (re-read/edit thrashing and non-progress loop termination)
- `arXiv:2612.27996` (cryptographic provenance and externally resolved outcome receipts)

## Installation and Unified CLI (`mlock`)

```bash
# Install editable with zero runtime dependencies (Python >= 3.10)
pip install --no-deps -e .

# 1. Run the 90-second anchor demo and write a signed bundle
mlock demo --out mlock/out/demo_bundle.json

# 2. Verify a demo bundle, signed audit report, or paired summary offline
mlock verify mlock/out/demo_bundle.json
mlock verify mlock/out/live_audit_report.json
mlock verify mlock/out/paired_receipts_summary.json --quiet

# 3. Reproduce the preregistered 4-arm 290-task benchmark (seed=42)
mlock benchmark --seed 42 --out mlock/out/benchmark_report.json

# 4. Run the read-only privacy-filtered shadow trace auditor
mlock audit /path/to/tool-events.jsonl \
  --allow-repos repo-a,repo-b \
  --deny-keywords client-a,private-term \
  --redact \
  --out-json mlock/out/live_audit_report.json \
  --out-html mlock/out/live_audit_report.html \
  --out-pairs mlock/out/paired_receipts_summary.json

# 5. Stream tool calls through MlockProxy in shadow or enforce mode
cat tool_stream.jsonl | mlock proxy --mode shadow --stdin

# 6. Drop-in universal HTTP/SSE/MCP reverse proxy (one env var, zero code changes)
mlock serve --host 127.0.0.1 --port 8787 --mode shadow --vault-db /tmp/mlock_vault.sqlite3
# Point any Anthropic or OpenAI SDK / CLI at the local proxy:
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export OPENAI_BASE_URL=http://127.0.0.1:8787/v1

# 7. Reconstruct a vaulted session and emit an Ed25519-signed mlock.vault_proof.v0.1 manifest
mlock reconstruct --vault-db /tmp/mlock_vault.sqlite3 --session sess-123 --out vault_proof.json

# 8. Pre-trust AI Hulud repo/hook/MCP/SKILL.md firewall (read-only, exit 0=CLEAN, 2=REVIEW w/--strict, 3=BLOCK)
mlock scan-repo /path/to/cloned-repo --sign --strict --json repo_scan_receipt.json

# 9. Cross-runtime verification (Node 20+ CLI or Browser WebCrypto ESM, zero npm deps)
node mlock/verify.mjs mlock/out/repo_scan_demo_receipt.json
node mlock/verify.mjs mlock/out/universal_lossless_bundle.json
node mlock/verify.mjs mlock/out/multi_harness_audit.json
node mlock/verify.mjs mlock/out/demo_bundle.json
node mlock/verify.mjs mlock/out/live_audit_report.json
```

## Pre-Trust Repo Firewall (`mlock scan-repo`, v0.3.1)

Run before opening any newly cloned repository in Claude Code, Antigravity/Gemini CLI, Codex, Cursor, or OpenCode:

- **7 vectors covered:** silent auto-exec hooks (`.claude`/`.gemini`/`.codex`/`.vscode/tasks.json`/`.git/hooks`/`.husky`), planted hidden-dir loaders (oversized `>100 KB`, minified `>5,000` chars/line, obfuscated, or hook-referenced), poisoned MCP configs (shell wrappers, unpinned remote auto-exec, non-localhost endpoints, secret env forwarding), poisoned agent rules/skills (Zero-Width, Bidi overrides, Unicode Tag Block `U+E0000..U+E007F`, HTML comment injections, `alwaysApply: true` exec, IOCs), hijacked GitHub Actions workflows, symlink escape traps (never reads external targets), and read-only git commit replay checks (reused messages, date skew `>3600s`).
- **Signed receipts (`mlock.repo_scan.v0.1`):** SHA-256 hashes every inspected file into a domain-separated `0x00`/`0x01` RFC 6962 Merkle root, canonicalizes via RFC 8785 JCS, optionally signs with Ed25519 (`--sign`, reserved `pqc_reserved_alg: "ML-DSA-65"`), and records `scope_and_non_leakage` (*proves static pre-trust scan commitment only, not absence of arbitrary runtime code bugs*).
- **Fail-closed exit codes:** `0` (`CLEAN`, or `REVIEW` without `--strict`), `2` (`REVIEW` with `--strict`), `3` (`BLOCK` on any `HIGH`/`CRITICAL` finding).

## 30-Second VPC Docker Sidecar, npm Verifier, and Checksums

Run the zero-bloat non-root (`UID 10001`, read-only root filesystem, stdlib healthcheck) VPC sidecar in one command from the repository root:

```bash
# Start the mlock reverse proxy with persistent SQLite WAL vault volume
docker compose -f mlock/docker-compose.yml up -d

# Optional overrides: custom port, enforce mode, and upstream target
MLOCK_PORT=8787 MLOCK_MODE=enforce MLOCK_UPSTREAM=https://api.anthropic.com \
  docker compose -f mlock/docker-compose.yml up -d

# Drop-in SDK / CLI redirect (zero code changes)
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export OPENAI_BASE_URL=http://127.0.0.1:8787/v1

# Check health (pure-stdlib endpoint, no curl required inside container)
curl -sf http://127.0.0.1:8787/_mlock/health
```

Standalone zero-dependency verification package (`mlock/npm/`, `"dependencies": {}`):

```bash
# CLI verification via npx
npx @metaventions/mlock-verify mlock/out/universal_lossless_bundle.json

# Or directly from the repository checkout
./mlock/npm/verify.mjs mlock/out/universal_lossless_bundle.json --json
```

Verify all 8 pinned release artifacts against `mlock/out/SHA256SUMS`:

```bash
cd mlock/out && shasum -a 256 -c SHA256SUMS
# On Linux:
cd mlock/out && sha256sum -c SHA256SUMS
```

## Universal Lossless v0.3.0 Proof Artifacts

| Artifact | Schema | Size | `content_sha256` | Key Verified Claims |
|---|---|---:|---|---|
| [`mlock/out/universal_lossless_bundle.json`](out/universal_lossless_bundle.json) | `mlock.vault_proof.v0.1` | `130,311` B | `edab4666fff7b5371e7cf4815528b36a341d341137ea1bdf498816bba820ed81` | `120`-turn (`118` vaulted, `2` active tail) multi-domain (`fs://`, `trade://`, `sql://`, `http://`, `mcp://`) session, `3` compactions, `105,063` B raw -> `39,268` B `zlib-9` (`2.6755x`), `97.64%` active token reduction, `118/118` Merkle proofs verified, `0`-byte loss (`1f2ca355...e91367`), Ed25519-signed (`seed=42`). `file_sha256`: `6def5d09668501feb54788626294144867f299489b568ce00a48ca0e838e740f`. |
| [`mlock/out/multi_harness_audit.json`](out/multi_harness_audit.json) | `mlock.audit_report.v0.1` | `10,386` B | `826c96c63cd4db98072eb467714260cca3368dd2acb811e5a8160de20ae3574e` | Redacted multi-harness shadow audit (`audit-4eeff240c4fe`) spanning `claude_tool_events` (`35,311`) + `antigravity_transcript` (`135`) = `35,446` kept events across `1,005` sessions (`208,840` scanned, `26,385` denied dropped). Schemes observed: `fs://` (`19,157`), `shell://` (`12,401`), `mcp://` (`2,000`), `generic://` (`1,888`). `file_sha256`: `72d68bc89ee6a60f51b5b865fb25f0b693dac3461f4f99503bbf4781f0f52d3b`. |

All v0.3.0 artifacts pass clean verification (exit `0`) and reject 1-byte or Merkle-sibling tampering (exit `1`) across Python (`python3 -m mlock verify`), Node (`node mlock/verify.mjs`), and BoundaryCore (`darwin-immune-compiler v0.4.1`).

## Module Layout

| File | Role |
|---|---|
| `mlock/crypto.py` | RFC 8785-aligned JCS canonical JSON, SHA-256, domain-separated Merkle roots, pure-stdlib RFC 8032 Ed25519 |
| `mlock/spec.py` | Draft 2020-12 compatible schemas, lease state machine, nonce delimiter escaping, dataclasses |
| `mlock/compactor.py` | `DynamicPinSlab` (ConstraintRank 25% cap) and `CompactionInterceptor` (offset-0 MLOCK, wake re-anchor, optional `LosslessPageVault` hook) |
| `mlock/vault.py` | `LosslessPageVault` (memory or SQLite WAL, `zlib-9` CAS, SHA-256 integrity, domain-separated Merkle proofs, `mlock.vault_proof.v0.1` manifests) |
| `mlock/universal.py` | Domain-agnostic 8-scheme URI action taxonomy (`fs://`, `shell://`, `http://`, `sql://`, `trade://`, `browser://`, `mcp://`, `generic://`) and 7-format trace auto-parser |
| `mlock/server.py` | `MlockReverseProxyServer` (`ThreadingHTTPServer` HTTP/SSE/MCP proxy for `/v1/messages`, `/v1/chat/completions`, `/v1/responses`, `/v1beta/*`, `/mcp`, `/_mlock/*`) |
| `mlock/sigthrash.py` | Hardened `SIGTHRASH v2` 4-stage external normalizer, 64-bit SimHash, `SeenW` Merkle ring, Brent detector |
| `mlock/adapter.py` | `MlockProxy` (`shadow` / `enforce`) for Anthropic, OpenAI, and MCP JSON-RPC 2.0 |
| `mlock/paired_ledger.py` | Append-only `(Receipt_0, Receipt_1)` JSONL ledger with external oracle resolution and Brier residuals |
| `mlock/audit.py` | Read-only 7-format shadow trace auditor powered by `mlock.universal` with `formats_detected`, `schemes_observed`, 4 empirical detectors, and single-file Black Amethyst HTML report |
| `mlock/repo_scanner.py` | Pure-stdlib read-only pre-trust AI Hulud 7-vector repo/hook/MCP/SKILL.md firewall emitting `mlock.repo_scan.v0.1` receipts |
| `mlock/cli.py` | Unified `mlock` CLI (`demo`, `verify`, `benchmark`, `audit`, `proxy`, `serve`, `reconstruct`, `scan-repo`) |
| `mlock/__main__.py` | `python3 -m mlock` entrypoint |
| `mlock/verify.py` | Standalone zero-dep offline verifier CLI for bundles, `mlock.audit_report.v0.1`, `metaventions.paired_receipts_summary.v0.1`, `mlock.vault_proof.v0.1`, `mlock.repo_scan.v0.1`, and `mlock.refusal.v0.1` |
| `mlock/verify.mjs` | Zero-dependency Node 22+ CLI and browser WebCrypto ESM verifier matching `mlock/verify.py` bit-for-bit |
| `mlock/benchmark.py` | Preregistered Round 2 4-arm 290-task harness with Wilson 95% CIs and Fisher exact tests |
| `mlock/demo_90s.py` | Reproducible 3-phase anchor demo comparing Arm A vs Arm D |

## Live Metaventions Trace Audit (Redacted, Read-Only)

Signed artifacts: [`mlock/out/live_audit_report.json`](out/live_audit_report.json) (`content_sha256: 383c1739800667dca10a2cca92c4e2275faad11642dbd6313f99611c43541624`), [`mlock/out/live_audit_report.html`](out/live_audit_report.html), and [`mlock/out/paired_receipts_summary.json`](out/paired_receipts_summary.json) (`content_sha256: 3ae2ba35d2a283a5c4828ad9cdc20fd8c910657cc0e320eb40d1be6c40b762f2`).

- **Privacy & Scope:** `208,445` raw events scanned; `26,363` dropped by deny policy and secret-prefix filter (`1` secret line caught); `146,771` outside allow-listed personal repos dropped; `35,311` personal Metaventions events kept across `1,004` sessions (`frontier-alpha`, `burstiness`, `researchgravity`, `friendlyface`, `metaventions`, `meta-vengine`). Zero raw host paths, emails, session IDs, or deny terms emitted.
- **`SIGTHRASH v2` Shadow Replay:** `3,031` total alerts (`2,796` structural loop alerts: `1,071` `EXACT_BRENT`, `1,725` `NON_NOVEL_REVISIT`; plus `235` `STALL_BUDGET`). `WARN_1: 1,491`, `HALT_3: 1,540`, `466/1,004` sessions affected (`46.41%`), worst revisit streak `21`, `1,540` recoverable calls (`4.36%`), `528,920` conservative est. recoverable tokens (`token_source: estimated_deterministic`).
- **`KEEL`-Style Offload Analyzer:** `9,816` unique candidate calls (`27.80%`; `3,067,680` est. tokens): `1,228` consecutive identical `Read`/`Grep`/`Glob`, `870` non-consecutive unchanged session re-reads, and `7,718` shell burst calls (`3+` consecutive `Bash` without intervening edit).
- **Long-Session `MLOCK` Exposure:** `144` sessions `>= 40` calls, `68` `>= 80`, `45` `>= 150` (median `9.0`, p90 `59.7`, p95 `133.5`, max `1,687`); `2,098` total unedited re-reads across `463` files; `151` post-gap (`>= 10` calls) unedited re-reads across `48` sessions (worst gap `76`).
- **External-Oracle Paired Receipts (`is_circular_self_label: false`):** `8,148` `Edit`/`Write` events (`1,163` failed edits excluded); `N = 1,180` successful `Edit`/`Write` -> next `Bash` external outcome pairs (`1,134` pass, `46` fail), base rate `q = 0.038983`, Wilson 95% CI `[0.029352, 0.051606]`, Merkle root `b92584325cd818e51c811a3bdeea7ceee11a3f2b0fa539f9e1728490174369c8`, plus `10` Ed25519-signed sample pairs. Update 3 sample gates met (`1,180 >= 500` pilot and `>= 1,000` public); strict base-rate band `[0.05, 0.95]` reports `false` (`q = 0.0390`).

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
