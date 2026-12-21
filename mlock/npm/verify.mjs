#!/usr/bin/env node
/**
 * Standalone zero-dependency cross-language verifier for mlock-lease artifacts.
 *
 * Works as:
 *   - Node 22+ CLI:  node mlock/verify.mjs <artifact.json> [--pubkey <b64>] [--json]
 *   - Node ESM import: import { verifyMlockArtifact, verifyEd25519, ... } from "./verify.mjs"
 *   - Browser ESM import: zero node:* static imports, WebCrypto (crypto.subtle) fallback.
 */

const ED25519_ALG = "Ed25519";
const PQC_RESERVED_ALG = "ML-DSA-65";
const AUDIT_REPORT_SCHEMA = "mlock.audit_report.v0.1";
const PAIRED_SUMMARY_SCHEMA = "metaventions.paired_receipts_summary.v0.1";
const LEASE_SCHEMA = "mlock.lease.v0.1";
const COMPACTION_CERT_SCHEMA = "mlock.compaction_cert.v0.1";
const PAIRED_RECEIPT_SCHEMA = "metaventions.paired_receipt.v0.1";
const VAULT_PROOF_SCHEMA = "mlock.vault_proof.v0.1";
const REFUSAL_SCHEMA = "mlock.refusal.v0.1";
const REPO_SCAN_SCHEMA = "mlock.repo_scan.v0.1";

// ASN.1 DER SubjectPublicKeyInfo prefix for raw 32-byte RFC 8032 Ed25519 public key.
const ED25519_SPKI_PREFIX = new Uint8Array([
  0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65,
  0x70, 0x03, 0x21, 0x00,
]);

const HEX64_RE = /^[0-9a-f]{64}$/;
const STRICT_B64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

const TEXT_ENCODER = new TextEncoder();

let _cachedNodeCryptoPromise = null;

function _isNodeRuntime() {
  return (
    typeof process !== "undefined" &&
    process !== null &&
    typeof process.versions === "object" &&
    process.versions !== null &&
    typeof process.versions.node === "string"
  );
}

async function _getNodeCrypto() {
  if (!_isNodeRuntime()) {
    return null;
  }
  if (_cachedNodeCryptoPromise === null) {
    _cachedNodeCryptoPromise = import("node:crypto").catch(() => null);
  }
  return _cachedNodeCryptoPromise;
}

function _isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function _toBytes(input) {
  if (input instanceof Uint8Array) {
    return input;
  }
  if (input instanceof ArrayBuffer) {
    return new Uint8Array(input);
  }
  if (ArrayBuffer.isView(input)) {
    return new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
  }
  if (typeof input === "string") {
    return TEXT_ENCODER.encode(input);
  }
  throw new TypeError(`Expected string or bytes-like input, got ${typeof input}`);
}

function _bytesToHex(bytes) {
  let out = "";
  for (let i = 0; i < bytes.length; i += 1) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

function _hexToBytes(hex) {
  if (typeof hex !== "string" || !HEX64_RE.test(hex)) {
    return null;
  }
  const out = new Uint8Array(32);
  for (let i = 0; i < 32; i += 1) {
    out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return out;
}

function _concatBytes(...chunks) {
  let total = 0;
  for (const chunk of chunks) {
    total += chunk.length;
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

function _b64ToBytes(b64) {
  if (typeof b64 !== "string" || b64.length === 0 || !STRICT_B64_RE.test(b64)) {
    return null;
  }
  if (typeof Buffer !== "undefined") {
    return new Uint8Array(Buffer.from(b64, "base64"));
  }
  if (typeof atob === "function") {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      out[i] = bin.charCodeAt(i);
    }
    return out;
  }
  return null;
}

function _stripEnvelope(payload) {
  const out = {};
  for (const key of Object.keys(payload)) {
    if (key !== "crypto_envelope") {
      out[key] = payload[key];
    }
  }
  return out;
}

/**
 * Serialize any JSON value into RFC 8785 canonical JSON matching mlock/crypto.py.
 */
export function canonicalJcs(value) {
  if (value === null || value === undefined) {
    return "null";
  }
  const kind = typeof value;
  if (kind === "boolean") {
    return value ? "true" : "false";
  }
  if (kind === "number") {
    if (!Number.isFinite(value)) {
      throw new RangeError(`Non-finite float is forbidden in canonical JSON: ${String(value)}`);
    }
    if (value === 0) {
      return "0";
    }
    return JSON.stringify(value);
  }
  if (kind === "bigint") {
    return value.toString(10);
  }
  if (kind === "string") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    const parts = new Array(value.length);
    for (let i = 0; i < value.length; i += 1) {
      parts[i] = canonicalJcs(value[i]);
    }
    return `[${parts.join(",")}]`;
  }
  if (kind === "object") {
    // JS string comparison orders strictly by UTF-16 code units, matching RFC 8785
    // and Python's key.encode("utf-16-be") sort order.
    const keys = Object.keys(value).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    const pairs = [];
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      if (value[k] === undefined) {
        continue;
      }
      pairs.push(`${JSON.stringify(k)}:${canonicalJcs(value[k])}`);
    }
    return `{${pairs.join(",")}}`;
  }
  throw new TypeError(`Unsupported type for canonical JSON: ${kind}`);
}

async function _sha256Bytes(bytes) {
  const nodeCrypto = await _getNodeCrypto();
  if (nodeCrypto !== null) {
    return new Uint8Array(nodeCrypto.createHash("sha256").update(bytes).digest());
  }
  if (globalThis.crypto && globalThis.crypto.subtle) {
    const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
    return new Uint8Array(digest);
  }
  throw new Error("No SHA-256 implementation available in this runtime");
}

/**
 * Compute lowercase SHA-256 hex digest of bytes or UTF-8 string.
 */
export async function sha256Hex(bytesOrString) {
  const bytes = _toBytes(bytesOrString);
  const digest = await _sha256Bytes(bytes);
  return _bytesToHex(digest);
}

/**
 * Verify a domain-separated SHA-256 Merkle inclusion proof matching mlock/crypto.py:merkle_root.
 *
 * Leaf node: SHA-256(0x00 || raw_leaf_32_bytes) (when options.hashLeaf !== false).
 * Internal node: SHA-256(0x01 || left_32_bytes || right_32_bytes).
 */
export async function verifyMerkleProof(leafHash, proof, expectedRoot, options = {}) {
  const hashLeaf = options.hashLeaf !== false;
  const leafRaw = _hexToBytes(typeof leafHash === "string" ? leafHash.toLowerCase() : "");
  const rootRaw = _hexToBytes(typeof expectedRoot === "string" ? expectedRoot.toLowerCase() : "");
  if (leafRaw === null || rootRaw === null || !Array.isArray(proof)) {
    return false;
  }

  let current = hashLeaf
    ? await _sha256Bytes(_concatBytes(new Uint8Array([0x00]), leafRaw))
    : leafRaw;

  for (let i = 0; i < proof.length; i += 1) {
    const step = proof[i];
    if (!_isPlainObject(step)) {
      return false;
    }
    const sibHex = step.hash ?? step.sibling ?? step.sibling_hash;
    const sibBytes = _hexToBytes(typeof sibHex === "string" ? sibHex.toLowerCase() : "");
    if (sibBytes === null) {
      return false;
    }
    let side = step.position ?? step.side ?? step.direction;
    if (typeof side === "string") {
      side = side.trim().toLowerCase();
    } else if (typeof step.is_left === "boolean") {
      side = step.is_left ? "left" : "right";
    } else {
      return false;
    }

    let combined;
    if (side === "left" || side === "l") {
      combined = _concatBytes(new Uint8Array([0x01]), sibBytes, current);
    } else if (side === "right" || side === "r") {
      combined = _concatBytes(new Uint8Array([0x01]), current, sibBytes);
    } else {
      return false;
    }
    current = await _sha256Bytes(combined);
  }

  return _bytesToHex(current) === expectedRoot.toLowerCase();
}

/**
 * Verify an RFC 8032 Ed25519 signature over raw bytes, string, or payload object
 * (for objects, strips crypto_envelope and serializes via canonicalJcs).
 */
export async function verifyEd25519(payloadObj, sigB64, pubKeyB64) {
  const pubBytes = _b64ToBytes(pubKeyB64);
  const sigBytes = _b64ToBytes(sigB64);
  if (pubBytes === null || sigBytes === null || pubBytes.length !== 32 || sigBytes.length !== 64) {
    return false;
  }

  let msgBytes;
  try {
    if (payloadObj instanceof Uint8Array || payloadObj instanceof ArrayBuffer || ArrayBuffer.isView(payloadObj)) {
      msgBytes = _toBytes(payloadObj);
    } else if (typeof payloadObj === "string") {
      msgBytes = TEXT_ENCODER.encode(payloadObj);
    } else if (_isPlainObject(payloadObj)) {
      msgBytes = TEXT_ENCODER.encode(canonicalJcs(_stripEnvelope(payloadObj)));
    } else {
      return false;
    }
  } catch {
    return false;
  }

  const spkiBytes = _concatBytes(ED25519_SPKI_PREFIX, pubBytes);

  const nodeCrypto = await _getNodeCrypto();
  if (nodeCrypto !== null) {
    try {
      const keyObj = nodeCrypto.createPublicKey({
        key: Buffer.from(spkiBytes),
        format: "der",
        type: "spki",
      });
      return nodeCrypto.verify(null, msgBytes, keyObj, sigBytes);
    } catch {
      return false;
    }
  }

  if (globalThis.crypto && globalThis.crypto.subtle) {
    try {
      let cryptoKey;
      try {
        cryptoKey = await globalThis.crypto.subtle.importKey(
          "raw",
          pubBytes,
          { name: "Ed25519" },
          false,
          ["verify"],
        );
      } catch {
        cryptoKey = await globalThis.crypto.subtle.importKey(
          "spki",
          spkiBytes,
          { name: "Ed25519" },
          false,
          ["verify"],
        );
      }
      return await globalThis.crypto.subtle.verify(
        { name: "Ed25519" },
        cryptoKey,
        sigBytes,
        msgBytes,
      );
    } catch {
      return false;
    }
  }

  return false;
}

async function verifyCryptoEnvelope(payload, envelope, pubB64) {
  if (!_isPlainObject(payload) || !_isPlainObject(envelope)) {
    return false;
  }
  if (envelope.alg !== ED25519_ALG) {
    return false;
  }
  if (envelope.pqc_reserved_alg !== PQC_RESERVED_ALG) {
    return false;
  }
  if (envelope.pqc_sig !== null) {
    return false;
  }
  if (typeof pubB64 !== "string" || typeof envelope.public_key_b64 !== "string") {
    return false;
  }
  if (envelope.public_key_b64 !== pubB64) {
    return false;
  }
  if (typeof envelope.signature_b64 !== "string" || typeof envelope.payload_sha256 !== "string") {
    return false;
  }
  let canonicalBytes;
  try {
    canonicalBytes = TEXT_ENCODER.encode(canonicalJcs(_stripEnvelope(payload)));
  } catch {
    return false;
  }
  const actualSha = await sha256Hex(canonicalBytes);
  if (actualSha !== envelope.payload_sha256) {
    return false;
  }
  return verifyEd25519(canonicalBytes, envelope.signature_b64, pubB64);
}

function _resolvePinnedKey(envelope, defaultPub, trustedKeys) {
  if (_isPlainObject(envelope) && typeof envelope.key_id === "string" && trustedKeys[envelope.key_id]) {
    return trustedKeys[envelope.key_id];
  }
  return defaultPub;
}

async function _verifyPolicyDigest(rawRules, errors, prefix) {
  if (!_isPlainObject(rawRules)) {
    return;
  }
  const body = {
    forbidden_paths_ino: Array.isArray(rawRules.forbidden_paths_ino) ? rawRules.forbidden_paths_ino : [],
    forbidden_actions: Array.isArray(rawRules.forbidden_actions) ? rawRules.forbidden_actions : [],
    allowed_sinks: Array.isArray(rawRules.allowed_sinks) ? rawRules.allowed_sinks : [],
    reread_echo_enabled: Boolean(rawRules.reread_echo_enabled ?? true),
    budget_caps: _isPlainObject(rawRules.budget_caps) ? rawRules.budget_caps : {},
    lifecycle_paging: _isPlainObject(rawRules.lifecycle_paging) ? rawRules.lifecycle_paging : {},
  };
  try {
    const computed = await sha256Hex(canonicalJcs(body));
    if (rawRules.policy_digest !== computed) {
      errors.push(`${prefix}.policy_digest: mismatch (expected ${rawRules.policy_digest}, computed ${computed})`);
    }
  } catch (exc) {
    errors.push(`${prefix}: invalid policy rules (${exc.message})`);
  }
}

async function _verifyLeaseObject(lease, defaultPub, trustedKeys, errors, prefix = "lease") {
  const env = lease.crypto_envelope;
  if (!defaultPub) {
    errors.push(`${prefix}.crypto_envelope: missing Ed25519 public key`);
  } else if (!_isPlainObject(env)) {
    errors.push(`${prefix}.crypto_envelope: missing signature envelope`);
  } else {
    const leasePub = _resolvePinnedKey(env, defaultPub, trustedKeys);
    if (!(await verifyCryptoEnvelope(lease, env, leasePub))) {
      errors.push(`${prefix}.crypto_envelope: Ed25519 signature or payload hash mismatch`);
    }
  }

  if (typeof lease.pinned_text === "string" && typeof lease.pinned_sha256 === "string") {
    const actualPinned = await sha256Hex(lease.pinned_text);
    if (actualPinned !== lease.pinned_sha256) {
      errors.push(`${prefix}.pinned_sha256: mismatch (expected ${lease.pinned_sha256}, computed ${actualPinned})`);
    }
  } else {
    errors.push(`${prefix}: missing pinned_text or pinned_sha256`);
  }

  if (typeof lease.step0_goal === "string" && typeof lease.step0_goal_sha256 === "string") {
    const actualGoal = await sha256Hex(lease.step0_goal);
    if (actualGoal !== lease.step0_goal_sha256) {
      errors.push(`${prefix}.step0_goal_sha256: mismatch (expected ${lease.step0_goal_sha256}, computed ${actualGoal})`);
    }
  } else {
    errors.push(`${prefix}: missing step0_goal or step0_goal_sha256`);
  }

  await _verifyPolicyDigest(lease.mission_rules, errors, `${prefix}.mission_rules`);
}

async function _verifyCompactionCert(cert, defaultPub, trustedKeys, errors, prefix, expectedLeaseId = null, expectedPinnedSha = null) {
  if (expectedLeaseId !== null && cert.lease_id !== expectedLeaseId) {
    errors.push(`${prefix}.lease_id: does not match lease_id`);
  }
  if (cert.pre_mlock_sha256 !== cert.post_mlock_sha256) {
    errors.push(`${prefix}: pre_mlock_sha256 != post_mlock_sha256`);
  }
  if (expectedPinnedSha !== null && cert.pre_mlock_sha256 !== expectedPinnedSha) {
    errors.push(`${prefix}: pre_mlock_sha256 does not match lease.pinned_sha256`);
  }
  if (cert.mlock_verified !== true) {
    errors.push(`${prefix}.mlock_verified: expected true`);
  }
  if (cert.fail_closed_action !== "CONTINUE") {
    errors.push(`${prefix}.fail_closed_action: expected CONTINUE`);
  }
  const env = cert.crypto_envelope;
  if (!_isPlainObject(env)) {
    errors.push(`${prefix}.crypto_envelope: missing signature envelope`);
  } else if (defaultPub) {
    const certPub = _resolvePinnedKey(env, defaultPub, trustedKeys);
    if (!(await verifyCryptoEnvelope(cert, env, certPub))) {
      errors.push(`${prefix}.crypto_envelope: Ed25519 signature or payload hash mismatch`);
    }
  }
}

async function _verifyPairedReceiptEntry(entry, defaultPub, trustedKeys, errors, prefix, expectedLeaseId = null) {
  let r0;
  let r1 = null;
  let links = 0;

  if ("receipt0" in entry) {
    r0 = entry.receipt0;
    r1 = entry.receipt1 ?? null;
    const outerEnv = entry.crypto_envelope;
    if (_isPlainObject(outerEnv) && defaultPub) {
      const outerPub = _resolvePinnedKey(outerEnv, defaultPub, trustedKeys);
      if (!(await verifyCryptoEnvelope(entry, outerEnv, outerPub))) {
        errors.push(`${prefix}.crypto_envelope: Ed25519 signature mismatch`);
      }
    } else if (!_isPlainObject(outerEnv)) {
      errors.push(`${prefix}.crypto_envelope: missing signature envelope`);
    }
  } else {
    r0 = entry;
  }

  if (!_isPlainObject(r0)) {
    errors.push(`${prefix}.receipt0: missing or invalid object`);
    return links;
  }
  if (expectedLeaseId !== null && r0.lease_id !== expectedLeaseId) {
    errors.push(`${prefix}.receipt0.lease_id: does not match bundle lease_id`);
  }
  const r0Env = r0.crypto_envelope;
  if (!_isPlainObject(r0Env)) {
    errors.push(`${prefix}.receipt0.crypto_envelope: missing signature envelope`);
  } else if (defaultPub) {
    const r0Pub = _resolvePinnedKey(r0Env, defaultPub, trustedKeys);
    if (!(await verifyCryptoEnvelope(r0, r0Env, r0Pub))) {
      errors.push(`${prefix}.receipt0.crypto_envelope: Ed25519 signature mismatch`);
    }
  }

  if (r1 !== null) {
    if (!_isPlainObject(r1)) {
      errors.push(`${prefix}.receipt1: expected object or null`);
      return links;
    }
    links += 1;
    if (r1.receipt0_id !== r0.receipt0_id) {
      errors.push(`${prefix}.receipt1.receipt0_id: mismatch with receipt0`);
    }
    const expectedParent = await sha256Hex(canonicalJcs(r0));
    if (r1.parent_receipt0_sha256 !== expectedParent) {
      errors.push(`${prefix}.receipt1.parent_receipt0_sha256: chain mismatch`);
    }
    if (
      typeof r0.p_fail === "number" &&
      typeof r1.external_outcome === "number" &&
      typeof r1.brier_residual === "number"
    ) {
      const expectedBrier = (r0.p_fail - r1.external_outcome) ** 2;
      if (Math.abs(r1.brier_residual - expectedBrier) > 1e-9) {
        errors.push(`${prefix}.receipt1.brier_residual: mismatch`);
      }
    }
    const r1Env = r1.crypto_envelope;
    if (!_isPlainObject(r1Env)) {
      errors.push(`${prefix}.receipt1.crypto_envelope: missing signature envelope`);
    } else if (defaultPub) {
      const r1Pub = _resolvePinnedKey(r1Env, defaultPub, trustedKeys);
      if (!(await verifyCryptoEnvelope(r1, r1Env, r1Pub))) {
        errors.push(`${prefix}.receipt1.crypto_envelope: Ed25519 signature mismatch`);
      }
    }
  }
  return links;
}

async function _verifyBundle(bundle, pinnedPubB64) {
  const errors = [];
  const checked = {
    lease: false,
    compaction_certs: 0,
    alerts: 0,
    paired_receipts: 0,
    receipt1_links: 0,
  };

  const lease = bundle.lease;
  if (!_isPlainObject(lease)) {
    return {
      valid: false,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "bundle",
      lease_id: null,
      checked,
      errors: ["bundle.lease: missing or invalid object"],
    };
  }

  let trustedKeys = {};
  if (_isPlainObject(bundle.trusted_keys)) {
    for (const [k, v] of Object.entries(bundle.trusted_keys)) {
      if (typeof v === "string") {
        trustedKeys[k] = v;
      }
    }
  }

  let defaultPub = "";
  if (typeof pinnedPubB64 === "string" && pinnedPubB64.length > 0) {
    defaultPub = pinnedPubB64;
    trustedKeys = {};
  } else if (typeof bundle.public_key_b64 === "string" && bundle.public_key_b64.length > 0) {
    defaultPub = bundle.public_key_b64;
  } else if (_isPlainObject(lease.crypto_envelope) && typeof lease.crypto_envelope.public_key_b64 === "string") {
    defaultPub = lease.crypto_envelope.public_key_b64;
  }

  await _verifyLeaseObject(lease, defaultPub, trustedKeys, errors, "lease");
  checked.lease = true;

  const leaseId = typeof lease.lease_id === "string" ? lease.lease_id : null;
  const sessionId = typeof lease.session_id === "string" ? lease.session_id : null;
  const pinnedSha = typeof lease.pinned_sha256 === "string" ? lease.pinned_sha256 : null;

  const certs = Array.isArray(bundle.compaction_certs) ? bundle.compaction_certs : [];
  if (bundle.compaction_certs !== undefined && !Array.isArray(bundle.compaction_certs)) {
    errors.push("bundle.compaction_certs: expected array");
  }
  for (let i = 0; i < certs.length; i += 1) {
    checked.compaction_certs += 1;
    if (!_isPlainObject(certs[i])) {
      errors.push(`compaction_certs[${i}]: expected object`);
      continue;
    }
    await _verifyCompactionCert(certs[i], defaultPub, trustedKeys, errors, `compaction_certs[${i}]`, leaseId, pinnedSha);
  }

  const alerts = Array.isArray(bundle.alerts) ? bundle.alerts : [];
  if (bundle.alerts !== undefined && !Array.isArray(bundle.alerts)) {
    errors.push("bundle.alerts: expected array");
  }
  for (let i = 0; i < alerts.length; i += 1) {
    checked.alerts += 1;
    if (!_isPlainObject(alerts[i])) {
      errors.push(`alerts[${i}]: expected object`);
      continue;
    }
    if (sessionId !== null && alerts[i].session_id !== sessionId) {
      errors.push(`alerts[${i}].session_id: does not match bundle session_id`);
    }
  }

  const receipts = Array.isArray(bundle.paired_receipts) ? bundle.paired_receipts : [];
  if (bundle.paired_receipts !== undefined && !Array.isArray(bundle.paired_receipts)) {
    errors.push("bundle.paired_receipts: expected array");
  }
  for (let i = 0; i < receipts.length; i += 1) {
    checked.paired_receipts += 1;
    if (!_isPlainObject(receipts[i])) {
      errors.push(`paired_receipts[${i}]: expected object`);
      continue;
    }
    checked.receipt1_links += await _verifyPairedReceiptEntry(
      receipts[i],
      defaultPub,
      trustedKeys,
      errors,
      `paired_receipts[${i}]`,
      leaseId,
    );
  }

  return {
    valid: errors.length === 0,
    schema_version: "mlock.verify_result.v0.1",
    artifact_type: "bundle",
    lease_id: leaseId,
    checked,
    errors,
  };
}

async function _verifyAuditReport(report, pinnedPubB64) {
  const errors = [];
  const schema = report.schema;
  const isPairedSummary = schema === PAIRED_SUMMARY_SCHEMA;
  const artifactType = isPairedSummary ? "paired_receipts_summary" : "audit_report";

  const requiredKeys = isPairedSummary
    ? ["summary", "update3_gates", "scope_and_non_leakage"]
    : ["privacy_posture", "trace_summary", "detectors", "scope_and_non_leakage"];
  for (const key of requiredKeys) {
    if (!_isPlainObject(report[key])) {
      errors.push(`${key}: missing or invalid object`);
    }
  }

  let shaOk = false;
  const claimedSha = report.content_sha256;
  if (typeof claimedSha !== "string" || !HEX64_RE.test(claimedSha)) {
    errors.push("content_sha256: missing or invalid 64-hex digest");
  } else {
    const body = {};
    for (const key of Object.keys(report)) {
      if (key !== "content_sha256" && key !== "crypto_envelope") {
        body[key] = report[key];
      }
    }
    const computedSha = await sha256Hex(canonicalJcs(body));
    if (computedSha !== claimedSha) {
      errors.push(`content_sha256: mismatch (expected ${claimedSha}, computed ${computedSha})`);
    } else {
      shaOk = true;
    }
  }

  const env = report.crypto_envelope;
  const topPub = typeof report.public_key_b64 === "string" ? report.public_key_b64 : "";
  const envPub = _isPlainObject(env) && typeof env.public_key_b64 === "string" ? env.public_key_b64 : "";
  let defaultPub = "";
  if (typeof pinnedPubB64 === "string" && pinnedPubB64.length > 0) {
    defaultPub = pinnedPubB64;
  } else if (topPub) {
    defaultPub = topPub;
  } else if (envPub) {
    defaultPub = envPub;
  }

  if (topPub && envPub && topPub !== envPub) {
    errors.push("public_key_b64: does not match crypto_envelope.public_key_b64");
  }

  let sigOk = false;
  if (!defaultPub) {
    errors.push("crypto_envelope: missing Ed25519 public key");
  } else if (!_isPlainObject(env)) {
    errors.push("crypto_envelope: missing signature envelope");
  } else if (!(await verifyCryptoEnvelope(report, env, defaultPub))) {
    errors.push("crypto_envelope: Ed25519 signature or payload hash mismatch");
  } else {
    sigOk = true;
  }

  const checked = {
    content_sha256: shaOk,
    crypto_envelope: sigOk,
  };

  if (isPairedSummary) {
    const samples = Array.isArray(report.sample_receipts) ? report.sample_receipts : [];
    if (report.sample_receipts !== undefined && !Array.isArray(report.sample_receipts)) {
      errors.push("sample_receipts: expected array");
    }
    let links = 0;
    for (let i = 0; i < samples.length; i += 1) {
      if (!_isPlainObject(samples[i])) {
        errors.push(`sample_receipts[${i}]: expected object`);
        continue;
      }
      links += await _verifyPairedReceiptEntry(samples[i], defaultPub, {}, errors, `sample_receipts[${i}]`);
    }
    checked.sample_receipts = samples.length;
    checked.receipt1_links = links;
  }

  return {
    valid: errors.length === 0,
    schema_version: "mlock.verify_result.v0.1",
    artifact_type: artifactType,
    audit_id: typeof report.audit_id === "string" ? report.audit_id : null,
    content_sha256: typeof claimedSha === "string" ? claimedSha : null,
    checked,
    errors,
  };
}

async function _verifyVaultProof(proofObj, pinnedPubB64) {
  const errors = [];
  const checked = {
    lossless_verified: false,
    session_hash_match: false,
    merkle_proofs: 0,
    crypto_envelope: false,
  };

  const hasSessionHashes =
    typeof proofObj.original_session_sha256 === "string" ||
    typeof proofObj.reconstructed_session_sha256 === "string";
  if (hasSessionHashes) {
    if (
      typeof proofObj.original_session_sha256 !== "string" ||
      !HEX64_RE.test(proofObj.original_session_sha256) ||
      proofObj.original_session_sha256 !== proofObj.reconstructed_session_sha256
    ) {
      errors.push("vault_proof: original_session_sha256 != reconstructed_session_sha256");
    } else {
      checked.session_hash_match = true;
    }
  }

  const isManifest =
    Array.isArray(proofObj.page_proofs) ||
    Array.isArray(proofObj.pages) ||
    Array.isArray(proofObj.proofs) ||
    hasSessionHashes ||
    "lossless_verified" in proofObj;

  if (isManifest) {
    if (proofObj.lossless_verified !== true) {
      errors.push("vault_proof.lossless_verified: expected true (fail-closed)");
    } else {
      checked.lossless_verified = true;
    }
  }

  const hasRootsArray = Array.isArray(proofObj.merkle_roots);
  const validRootsSet = new Set();
  if (hasRootsArray) {
    for (let i = 0; i < proofObj.merkle_roots.length; i += 1) {
      const r = proofObj.merkle_roots[i];
      if (typeof r !== "string" || !HEX64_RE.test(r)) {
        errors.push(`vault_proof.merkle_roots[${i}]: invalid 64-hex digest`);
      } else {
        validRootsSet.add(r);
      }
    }
  }
  const singleRoot = typeof proofObj.merkle_root === "string" ? proofObj.merkle_root : null;
  if (singleRoot !== null) {
    if (!HEX64_RE.test(singleRoot)) {
      errors.push("vault_proof.merkle_root: invalid 64-hex digest");
    } else {
      validRootsSet.add(singleRoot);
    }
  }

  if (validRootsSet.size === 0 && !(hasRootsArray && proofObj.merkle_roots.length === 0)) {
    errors.push("vault_proof.merkle_root: missing or invalid 64-hex digest");
  } else {
    const list = proofObj.page_proofs ?? proofObj.pages ?? proofObj.proofs;
    if (Array.isArray(list)) {
      for (let i = 0; i < list.length; i += 1) {
        const item = list[i];
        if (!_isPlainObject(item)) {
          errors.push(`vault_proof.page_proofs[${i}]: expected object`);
          continue;
        }
        const leaf = item.page_sha256 ?? item.leaf_sha256 ?? item.leaf_hash ?? item.sha256;
        const path = item.merkle_proof ?? item.proof;
        const itemRoot = typeof item.merkle_root === "string" ? item.merkle_root : singleRoot;
        checked.merkle_proofs += 1;
        if (typeof itemRoot !== "string" || !HEX64_RE.test(itemRoot)) {
          errors.push(`vault_proof.page_proofs[${i}].merkle_root: missing or invalid 64-hex digest`);
          continue;
        }
        if (validRootsSet.size > 0 && !validRootsSet.has(itemRoot)) {
          errors.push(`vault_proof.page_proofs[${i}].merkle_root: not present in manifest merkle_roots`);
          continue;
        }
        const ok = await verifyMerkleProof(leaf, path, itemRoot);
        if (!ok) {
          errors.push(`vault_proof.page_proofs[${i}]: Merkle inclusion proof failed`);
        }
      }
    } else if (Array.isArray(proofObj.merkle_proof) || Array.isArray(proofObj.proof)) {
      const leaf = proofObj.page_sha256 ?? proofObj.leaf_sha256 ?? proofObj.leaf_hash ?? proofObj.sha256;
      const path = proofObj.merkle_proof ?? proofObj.proof;
      const targetRoot = singleRoot ?? (hasRootsArray && proofObj.merkle_roots.length === 1 ? proofObj.merkle_roots[0] : null);
      checked.merkle_proofs = 1;
      if (targetRoot === null) {
        errors.push("vault_proof.merkle_root: missing for single proof");
      } else {
        const ok = await verifyMerkleProof(leaf, path, targetRoot);
        if (!ok) {
          errors.push("vault_proof.merkle_proof: Merkle inclusion proof failed");
        }
      }
    } else if (checked.merkle_proofs === 0 && !Array.isArray(list)) {
      errors.push("vault_proof: missing merkle_proof or page_proofs");
    }
  }
  const reportedRoot = singleRoot ?? (hasRootsArray && proofObj.merkle_roots.length > 0 ? proofObj.merkle_roots[0] : null);

  const env = proofObj.crypto_envelope;
  if (env !== undefined && env !== null) {
    if (!_isPlainObject(env)) {
      errors.push("vault_proof.crypto_envelope: invalid object");
    } else {
      const pub =
        (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
        (typeof proofObj.public_key_b64 === "string" && proofObj.public_key_b64) ||
        (typeof env.public_key_b64 === "string" && env.public_key_b64) ||
        "";
      if (!pub) {
        errors.push("vault_proof.crypto_envelope: missing Ed25519 public key");
      } else if (!(await verifyCryptoEnvelope(proofObj, env, pub))) {
        errors.push("vault_proof.crypto_envelope: Ed25519 signature or payload hash mismatch");
      } else {
        checked.crypto_envelope = true;
      }
    }
  }

  return {
    valid: errors.length === 0,
    schema_version: "mlock.verify_result.v0.1",
    artifact_type: "vault_proof",
    merkle_root: reportedRoot,
    checked,
    errors,
  };
}

async function _computeMerkleRoot(hexDigests) {
  if (!Array.isArray(hexDigests) || hexDigests.length === 0) {
    return sha256Hex(new Uint8Array(0));
  }
  let level = [];
  for (let i = 0; i < hexDigests.length; i += 1) {
    const raw = _hexToBytes(typeof hexDigests[i] === "string" ? hexDigests[i] : "");
    if (raw === null) {
      return null;
    }
    level.push(await _sha256Bytes(_concatBytes(new Uint8Array([0x00]), raw)));
  }
  while (level.length > 1) {
    if (level.length % 2 === 1) {
      level.push(level[level.length - 1]);
    }
    const next = [];
    for (let i = 0; i < level.length; i += 2) {
      next.push(await _sha256Bytes(_concatBytes(new Uint8Array([0x01]), level[i], level[i + 1])));
    }
    level = next;
  }
  return _bytesToHex(level[0]);
}

async function _verifyRepoScan(receipt, pinnedPubB64) {
  const errors = [];
  const checked = {
    file_merkle_root: false,
    content_sha256: false,
    verdict_consistent: false,
    crypto_envelope: false,
    files_inspected: 0,
    findings_total: 0,
  };

  for (const key of ["summary", "scope_and_non_leakage"]) {
    if (!_isPlainObject(receipt[key])) {
      errors.push(`${key}: missing or invalid object`);
    }
  }

  const inspected = receipt.inspected_files;
  const fileHashes = [];
  if (!Array.isArray(inspected)) {
    errors.push("inspected_files: expected array");
  } else {
    checked.files_inspected = inspected.length;
    for (let i = 0; i < inspected.length; i += 1) {
      const item = inspected[i];
      if (!_isPlainObject(item)) {
        errors.push(`inspected_files[${i}]: expected object`);
        continue;
      }
      if (typeof item.sha256 !== "string" || !HEX64_RE.test(item.sha256)) {
        errors.push(`inspected_files[${i}].sha256: invalid 64-hex digest`);
      } else {
        fileHashes.push(item.sha256);
      }
    }
  }

  const claimedRoot = receipt.file_merkle_root;
  if (typeof claimedRoot !== "string" || !HEX64_RE.test(claimedRoot)) {
    errors.push("file_merkle_root: missing or invalid 64-hex digest");
  } else if (Array.isArray(inspected) && fileHashes.length === inspected.length) {
    const computedRoot = await _computeMerkleRoot(fileHashes);
    if (computedRoot !== claimedRoot) {
      errors.push(`file_merkle_root: mismatch (expected ${claimedRoot}, computed ${computedRoot})`);
    } else {
      checked.file_merkle_root = true;
    }
  }

  const findings = receipt.findings;
  if (!Array.isArray(findings)) {
    errors.push("findings: expected array");
  } else {
    checked.findings_total = findings.length;
    if (_isPlainObject(receipt.summary)) {
      if (receipt.summary.files_inspected !== checked.files_inspected) {
        errors.push("summary.files_inspected: does not match inspected_files length");
      }
      if (receipt.summary.findings_total !== checked.findings_total) {
        errors.push("summary.findings_total: does not match findings length");
      }
    }
    const hasHighOrCrit = findings.some(
      (f) => _isPlainObject(f) && (f.severity === "CRITICAL" || f.severity === "HIGH"),
    );
    const verdict = receipt.verdict;
    const exitCode = receipt.exit_code;
    if (hasHighOrCrit) {
      if (verdict === "BLOCK" && exitCode === 3) {
        checked.verdict_consistent = true;
      } else {
        errors.push("verdict/exit_code: HIGH or CRITICAL finding requires BLOCK and exit_code=3");
      }
    } else if (findings.length === 0) {
      if (verdict === "CLEAN" && exitCode === 0) {
        checked.verdict_consistent = true;
      } else {
        errors.push("verdict/exit_code: zero findings require CLEAN and exit_code=0");
      }
    } else if (verdict === "REVIEW" && (exitCode === 0 || exitCode === 2)) {
      checked.verdict_consistent = true;
    } else {
      errors.push("verdict/exit_code: MEDIUM/LOW findings require REVIEW and exit_code in (0, 2)");
    }
  }

  const claimedSha = receipt.content_sha256;
  if (typeof claimedSha !== "string" || !HEX64_RE.test(claimedSha)) {
    errors.push("content_sha256: missing or invalid 64-hex digest");
  } else {
    const body = {};
    for (const key of Object.keys(receipt)) {
      if (key !== "content_sha256" && key !== "crypto_envelope" && key !== "public_key_b64") {
        body[key] = receipt[key];
      }
    }
    const computedSha = await sha256Hex(canonicalJcs(body));
    if (computedSha !== claimedSha) {
      errors.push(`content_sha256: mismatch (expected ${claimedSha}, computed ${computedSha})`);
    } else {
      checked.content_sha256 = true;
    }
  }

  const env = receipt.crypto_envelope;
  const topPub = typeof receipt.public_key_b64 === "string" ? receipt.public_key_b64 : "";
  if (env !== undefined && env !== null) {
    if (!_isPlainObject(env)) {
      errors.push("crypto_envelope: expected object or null");
    } else {
      const envPub = typeof env.public_key_b64 === "string" ? env.public_key_b64 : "";
      const defaultPub =
        (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
        topPub ||
        envPub ||
        "";
      if (topPub && envPub && topPub !== envPub) {
        errors.push("public_key_b64: does not match crypto_envelope.public_key_b64");
      }
      if (!defaultPub) {
        errors.push("crypto_envelope: missing Ed25519 public key");
      } else if (!(await verifyCryptoEnvelope(receipt, env, defaultPub))) {
        errors.push("crypto_envelope: Ed25519 signature or payload hash mismatch");
      } else {
        checked.crypto_envelope = true;
      }
    }
  } else if (typeof pinnedPubB64 === "string" && pinnedPubB64.length > 0) {
    errors.push("crypto_envelope: missing signature envelope for pinned pubkey");
  }

  return {
    valid: errors.length === 0,
    schema_version: "mlock.verify_result.v0.1",
    artifact_type: "repo_scan",
    scan_id: typeof receipt.scan_id === "string" ? receipt.scan_id : null,
    verdict: typeof receipt.verdict === "string" ? receipt.verdict : null,
    content_sha256: typeof claimedSha === "string" ? claimedSha : null,
    file_merkle_root: typeof claimedRoot === "string" ? claimedRoot : null,
    checked,
    errors,
  };
}

/**
 * Verify any supported mlock-lease JSON artifact offline.
 *
 * Supports: demo_bundle.json, mlock.audit_report.v0.1,
 * metaventions.paired_receipts_summary.v0.1, mlock.lease.v0.1,
 * mlock.compaction_cert.v0.1, metaventions.paired_receipt.v0.1,
 * mlock.vault_proof.v0.1, mlock.repo_scan.v0.1, and mlock.refusal.v0.1.
 */
export async function verifyMlockArtifact(artifact, options = {}) {
  const pinnedPubB64 = options.pinnedPubB64 ?? null;
  if (!_isPlainObject(artifact)) {
    return {
      valid: false,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "unknown",
      checked: {},
      errors: ["artifact must be a JSON object"],
    };
  }

  const schema = artifact.schema ?? artifact.schema_version;

  if (schema === AUDIT_REPORT_SCHEMA || schema === PAIRED_SUMMARY_SCHEMA) {
    return _verifyAuditReport(artifact, pinnedPubB64);
  }
  if (schema === VAULT_PROOF_SCHEMA) {
    return _verifyVaultProof(artifact, pinnedPubB64);
  }
  if (schema === REPO_SCAN_SCHEMA) {
    return _verifyRepoScan(artifact, pinnedPubB64);
  }
  if (schema === LEASE_SCHEMA) {
    const errors = [];
    const pub =
      (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
      (_isPlainObject(artifact.crypto_envelope) ? artifact.crypto_envelope.public_key_b64 : "") ||
      "";
    await _verifyLeaseObject(artifact, pub, {}, errors, "lease");
    return {
      valid: errors.length === 0,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "lease",
      lease_id: typeof artifact.lease_id === "string" ? artifact.lease_id : null,
      checked: { lease: true },
      errors,
    };
  }
  if (schema === COMPACTION_CERT_SCHEMA) {
    const errors = [];
    const pub =
      (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
      (_isPlainObject(artifact.crypto_envelope) ? artifact.crypto_envelope.public_key_b64 : "") ||
      "";
    await _verifyCompactionCert(artifact, pub, {}, errors, "compaction_cert");
    return {
      valid: errors.length === 0,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "compaction_cert",
      checked: { compaction_certs: 1 },
      errors,
    };
  }
  if (schema === PAIRED_RECEIPT_SCHEMA) {
    const errors = [];
    const pub =
      (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
      (_isPlainObject(artifact.crypto_envelope) ? artifact.crypto_envelope.public_key_b64 : "") ||
      "";
    const links = await _verifyPairedReceiptEntry(artifact, pub, {}, errors, "paired_receipt");
    return {
      valid: errors.length === 0,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "paired_receipt",
      checked: { paired_receipts: 1, receipt1_links: links },
      errors,
    };
  }
  if (schema === REFUSAL_SCHEMA) {
    const errors = [];
    const env = artifact.crypto_envelope;
    const pub =
      (typeof pinnedPubB64 === "string" && pinnedPubB64) ||
      (_isPlainObject(env) ? env.public_key_b64 : "") ||
      "";
    if (!pub || !_isPlainObject(env)) {
      errors.push("refusal.crypto_envelope: missing Ed25519 envelope or public key");
    } else if (!(await verifyCryptoEnvelope(artifact, env, pub))) {
      errors.push("refusal.crypto_envelope: Ed25519 signature or payload hash mismatch");
    }
    return {
      valid: errors.length === 0,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "refusal",
      checked: { crypto_envelope: errors.length === 0 },
      errors,
    };
  }
  if (_isPlainObject(artifact.lease)) {
    return _verifyBundle(artifact, pinnedPubB64);
  }

  return {
    valid: false,
    schema_version: "mlock.verify_result.v0.1",
    artifact_type: "unknown",
    checked: {},
    errors: [`Unsupported or unrecognized artifact schema: ${String(schema ?? "none")}`],
  };
}

async function _runCli() {
  const fs = await import("node:fs");
  const args = process.argv.slice(2);
  let targetPath = null;
  let pubkey = null;
  let jsonMode = false;
  let quiet = false;

  for (let i = 0; i < args.length; i += 1) {
    const tok = args[i];
    if (tok === "--pubkey" && i + 1 < args.length) {
      pubkey = args[i + 1];
      i += 1;
    } else if (tok === "--json") {
      jsonMode = true;
    } else if (tok === "--quiet") {
      quiet = true;
    } else if (!tok.startsWith("-") && targetPath === null) {
      targetPath = tok;
    }
  }

  if (targetPath === null) {
    console.error("Usage: node mlock/verify.mjs <artifact.json> [--pubkey <b64>] [--json] [--quiet]");
    process.exitCode = 1;
    return;
  }

  let parsed;
  try {
    const text = fs.readFileSync(targetPath, "utf8");
    parsed = JSON.parse(text);
  } catch (exc) {
    const failResult = {
      valid: false,
      schema_version: "mlock.verify_result.v0.1",
      artifact_type: "unknown",
      checked: {},
      errors: [`failed to load artifact: ${exc.message}`],
    };
    if (jsonMode) {
      console.log(JSON.stringify(failResult, null, 2));
    } else {
      console.log(`FAIL: ${failResult.errors[0]}`);
    }
    process.exitCode = 1;
    return;
  }

  const result = await verifyMlockArtifact(parsed, { pinnedPubB64: pubkey });
  if (jsonMode) {
    if (!(quiet && result.valid)) {
      console.log(JSON.stringify(result, null, 2));
    }
  } else if (result.valid) {
    if (!quiet) {
      const atype = result.artifact_type;
      if (atype === "audit_report" || atype === "paired_receipts_summary") {
        console.log(`VERIFIED ${atype} audit_id=${result.audit_id} sha256=${result.content_sha256}`);
      } else if (atype === "bundle") {
        const c = result.checked;
        console.log(
          `VERIFIED bundle lease=${result.lease_id} certs=${c.compaction_certs} alerts=${c.alerts} receipts=${c.paired_receipts} links=${c.receipt1_links}`,
        );
      } else if (atype === "vault_proof") {
        console.log(
          `VERIFIED vault_proof merkle_root=${result.merkle_root} proofs=${result.checked.merkle_proofs}`,
        );
      } else if (atype === "repo_scan") {
        console.log(
          `VERIFIED repo_scan scan_id=${result.scan_id} verdict=${result.verdict} files=${result.checked.files_inspected} findings=${result.checked.findings_total} signed=${result.checked.crypto_envelope}`,
        );
      } else {
        console.log(`VERIFIED ${atype}`);
      }
    }
  } else {
    console.log(`FAIL artifact=${result.artifact_type} errors=${result.errors.length}`);
    for (const err of result.errors) {
      console.log(`  - ${err}`);
    }
  }
  process.exitCode = result.valid ? 0 : 1;
}

if (_isNodeRuntime() && Array.isArray(process.argv) && process.argv[1]) {
  const [{ realpathSync }, { resolve }, { fileURLToPath }] = await Promise.all([
    import("node:fs"),
    import("node:path"),
    import("node:url"),
  ]);
  const _canonicalPath = (p) => {
    const resolved = resolve(p);
    try {
      return realpathSync(resolved);
    } catch {
      return resolved;
    }
  };
  if (_canonicalPath(fileURLToPath(import.meta.url)) === _canonicalPath(process.argv[1])) {
    await _runCli();
  }
}
