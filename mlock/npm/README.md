# @metaventions/mlock-verify

Standalone zero-dependency cross-runtime verifier for BoundaryCore `mlock-lease` artifacts. Implements RFC 8785 canonical JSON (JCS), SHA-256, domain-separated Merkle inclusion proofs, and RFC 8032 Ed25519 signature verification using Node's built-in `node:crypto` module or browser WebCrypto (`crypto.subtle`).

- Runtime dependencies: `0` (`"dependencies": {}`)
- Node requirement: `>=20.0.0`
- License: MIT

## CLI Usage

```bash
# Verify any supported artifact via npx
npx @metaventions/mlock-verify universal_lossless_bundle.json

# Pin an expected base64 Ed25519 public key and emit machine-readable JSON
npx @metaventions/mlock-verify demo_bundle.json --pubkey <base64_pubkey> --json

# Silent exit-code check (0 = valid, 1 = tampered or invalid)
npx @metaventions/mlock-verify live_audit_report.json --quiet
```

## ESM Import (Node and Browser WebCrypto)

`verify.mjs` has zero static `node:*` imports, so it imports cleanly in modern browsers via WebCrypto (`crypto.subtle`) as well as Node 20+ ESM runtimes.

```js
import {
  canonicalJcs,
  sha256Hex,
  verifyEd25519,
  verifyMerkleProof,
  verifyMlockArtifact,
} from "@metaventions/mlock-verify";

const artifact = await fetch("/universal_lossless_bundle.json").then((r) => r.json());
const result = await verifyMlockArtifact(artifact);

if (!result.valid) {
  console.error("Verification failed:", result.errors);
}
```

## Supported Artifact Schemas

- `mlock.vault_proof.v0.1` (lossless compaction manifests and page Merkle proofs)
- `mlock.repo_scan.v0.1` (pre-trust AI Hulud repo/hook/MCP/SKILL.md scan receipts)
- `mlock.audit_report.v0.1` (redacted multi-harness shadow trace audit reports)
- `metaventions.paired_receipts_summary.v0.1` (external-oracle paired receipt summaries)
- `mlock.lease.v0.1` (pinned Step-0 mission leases)
- `mlock.compaction_cert.v0.1` (compaction survival certificates)
- `metaventions.paired_receipt.v0.1` (chained `(Receipt_0, Receipt_1)` entries)
- `mlock.refusal.v0.1` (signed proxy refusal receipts)
- Full `demo_bundle.json` session bundles

## Scope Note

Signatures prove byte commitment over RFC 8785 canonical JSON (`proves_byte_commitment_only: true`). They do not prove factual truth of model output or host-level network isolation.
