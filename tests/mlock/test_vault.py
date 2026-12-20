"""Tests for pure-stdlib LosslessPageVault and CompactionInterceptor integration."""

from __future__ import annotations

import ast
import copy
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from mlock.compactor import CompactionInterceptor, ContextPage, DynamicPinSlab
from mlock.crypto import b64_encode, generate_ed25519_keypair, merkle_root, sha256_bytes
from mlock.spec import (
    COMPACTION_CERT_JSON_SCHEMA,
    MissionRules,
    MlockLease,
    MlockTamperError,
    validate_json_schema,
)
from mlock.vault import (
    COMPRESSION_ALG,
    PAGE_PROOF_JSON_SCHEMA,
    VAULT_PROOF_JSON_SCHEMA,
    VAULT_PROOF_SCHEMA_VERSION,
    LosslessPageVault,
    PageIntegrityError,
    build_merkle_proof,
    canonical_jcs_bytes,
    compute_session_sha256,
    format_batch_summary_pointer,
    format_fault_pointer,
    parse_fault_pointer,
    verify_merkle_proof,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MLOCK_DIR = REPO_ROOT / "mlock"


def _make_mixed_turn(idx: int) -> dict[str, Any]:
    """Generate realistic mixed unicode, JSON, and Python code turn payloads."""
    code_block = (
        f"def handler_{idx}(items: list[dict[str, object]]) -> dict[str, object]:\n"
        f"    \"\"\"Process batch {idx} with deterministic invariant checks.\"\"\"\n"
        f"    filtered = [x for x in items if x.get('status') == 'ok' and x.get('seq', -1) >= {idx}]\n"
        f"    return {{\n"
        f"        'batch_id': 'batch-{idx:04d}',\n"
        f"        'count': len(filtered),\n"
        f"        'trace_tag': 'mlock-vault-turn-{idx:04d}',\n"
        f"        'notes': 'alpha beta gamma delta epsilon zeta eta theta iota kappa ' * 12,\n"
        f"    }}\n"
    )
    return {
        "turn": idx,
        "role": "tool" if idx % 3 == 0 else ("assistant" if idx % 2 == 0 else "user"),
        "unicode": f"cafe\u0301 \u65e5\u672c\u8a9e \u03b1\u03b2\u03b3 \U0001f512 turn={idx}",
        "meta": {
            "session": "sess-mixed-120",
            "nested": {"ok": True, "score": round((idx % 17) / 17.0, 6), "tags": ["fs", "vault", f"t{idx % 5}"]},
        },
        "content": code_block + ("x" * 240),
    }


def _make_text_page_content(idx: int) -> str:
    return (
        f"### Turn {idx:04d} tool_output\n"
        f"unicode: cafe\u0301 \u6771\u4eac \U0001f6e1\n"
        f"```python\n"
        f"def verify_step_{idx}(payload):\n"
        f"    assert payload['seq'] == {idx}\n"
        f"    return {{'ok': True, 'digest': '{sha256_bytes(f'step-{idx}'.encode())}'}}\n"
        f"```\n"
        + ("log=verified boundary invariant preserved offset=0; " * 30)
    )


def test_vault_files_use_pure_stdlib_and_clean_copy() -> None:
    core_targets = [
        MLOCK_DIR / "vault.py",
        MLOCK_DIR / "compactor.py",
    ]
    all_targets = [*core_targets, Path(__file__).resolve()]
    stdlib = sys.stdlib_module_names
    banned = ["\u2014", "del" + "ve", "seam" + "less", "rob" + "ust"]

    for path in core_targets:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib or top == "mlock", f"Non-stdlib import {top} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib or top == "mlock", f"Non-stdlib import {top} in {path.name}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("Popen", "run"), f"Subprocess call in {path.name}"

    for path in all_targets:
        text = path.read_text(encoding="utf-8")
        lower = text.lower()
        for token in banned:
            assert token not in (text if token == "\u2014" else lower), f"Banned token {token!r} in {path.name}"


def test_merkle_proof_matches_crypto_merkle_root_and_rejects_tamper() -> None:
    for count in (1, 2, 3, 4, 5, 7, 16, 17):
        leaves = [sha256_bytes(f"leaf-{count}-{i}".encode()) for i in range(count)]
        root = merkle_root(leaves)
        for idx, leaf in enumerate(leaves):
            proof = build_merkle_proof(leaves, idx)
            assert verify_merkle_proof(leaf, proof, root) is True
            # Tampered leaf hash must fail.
            bad_leaf = ("0" if leaf[0] != "0" else "1") + leaf[1:]
            assert verify_merkle_proof(bad_leaf, proof, root) is False
            # Tampered expected root must fail.
            bad_root = ("0" if root[0] != "0" else "1") + root[1:]
            assert verify_merkle_proof(leaf, proof, bad_root) is False
            # Tampered sibling hash and side must fail.
            if proof:
                bad_proof = copy.deepcopy(proof)
                sib = bad_proof[0]["hash"]
                bad_proof[0]["hash"] = ("a" if sib[0] != "a" else "b") + sib[1:]
                assert verify_merkle_proof(leaf, bad_proof, root) is False

                bad_side = copy.deepcopy(proof)
                bad_side[0]["side"] = "left" if bad_side[0]["side"] == "right" else "right"
                is_self_dup = count % 2 == 1 and idx == count - 1
                if not is_self_dup:
                    assert verify_merkle_proof(leaf, bad_side, root) is False
                # Truncated proof must fail.
                assert verify_merkle_proof(leaf, proof[:-1], root) is False

    with pytest.raises(ValueError):
        build_merkle_proof([], 0)
    with pytest.raises(IndexError):
        build_merkle_proof([sha256_bytes(b"only")], 1)

    single = sha256_bytes(b"single")
    assert verify_merkle_proof(single.upper(), [], merkle_root([single])) is False
    assert verify_merkle_proof(single[:63] + " ", [], merkle_root([single])) is False


def test_fault_pointer_format_and_parse() -> None:
    digest = sha256_bytes(b"hello-world")
    ptr = format_fault_pointer(digest, 3, 7, 2048, 512)
    assert ptr == f"[MLOCK_PAGE:{digest[:12]}|seq=3|idx=7|bytes=2048|tokens=512]"
    parsed = parse_fault_pointer(ptr)
    assert parsed == {
        "sha256_prefix": digest[:12],
        "compaction_seq": 3,
        "page_index": 7,
        "raw_bytes": 2048,
        "token_estimate": 512,
    }
    summary = format_batch_summary_pointer(3, 50, 42, digest, 81920, 20480)
    assert summary.startswith(f"[MLOCK_PAGE_SUMMARY|seq=3|count=50|omitted=42|merkle={digest[:12]}|")
    with pytest.raises(ValueError):
        parse_fault_pointer("[MLOCK_PAGE:BAD]")


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_lossless_page_vault_multi_compaction_120_turns(tmp_path: Path, backend: str) -> None:
    db_path = (tmp_path / "vault.sqlite3") if backend == "sqlite" else None
    seed, pub = generate_ed25519_keypair()
    pub_b64 = b64_encode(pub)

    turns = [_make_mixed_turn(i) for i in range(120)]
    # Inject duplicate payloads to exercise CAS deduplication while preserving sequence order.
    duplicate_payload = copy.deepcopy(turns[5])
    turns[25] = copy.deepcopy(duplicate_payload)
    turns[65] = copy.deepcopy(duplicate_payload)
    original_sha = compute_session_sha256(turns)

    session_id = f"sess-{backend}-120"
    with LosslessPageVault(db_path=db_path) as vault:
        if db_path is not None:
            mode = sqlite3.connect(str(db_path)).execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"

        res0 = vault.page_out(session_id, 0, turns[0:25])
        res1 = vault.page_out(session_id, 1, turns[25:55])
        res2 = vault.page_out(session_id, 2, turns[55:85])
        res3 = vault.page_out(session_id, 3, turns[85:105])
        active_tail = turns[105:120]

        # Idempotent repeat of exact batch is accepted without altering data.
        res0_repeat = vault.page_out(session_id, 0, turns[0:25])
        assert res0_repeat.merkle_root == res0.merkle_root
        assert res0_repeat.unique_new_bytes == 0

        # Conflicting batch for existing (session_id, compaction_seq) fails closed.
        with pytest.raises(ValueError):
            vault.page_out(session_id, 0, turns[1:26])

        # CAS deduplicated the identical duplicate turn records.
        assert any(rec.deduplicated for rec in res1.records)
        assert any(rec.deduplicated for rec in res2.records)
        assert len(res0.page_proofs) == 25
        assert res0.page_proofs[0]["compression_alg"] == COMPRESSION_ALG
        assert res0.page_proofs[0]["schema_version"] == VAULT_PROOF_SCHEMA_VERSION
        assert validate_json_schema(res0.page_proofs[0], PAGE_PROOF_JSON_SCHEMA) == []

        # Single page_in verifies exact canonical bytes + Merkle inclusion proof.
        target_proof = res3.page_proofs[4]
        restored_bytes = vault.page_in(target_proof["page_sha256"], proof=target_proof)
        assert restored_bytes == canonical_jcs_bytes(turns[89])

        rec = vault.reconstruct_session(
            session_id,
            active_tail,
            expected_original_sha256=original_sha,
        )
        assert rec.lossless_verified is True
        assert rec.original_session_sha256 == original_sha
        assert rec.reconstructed_session_sha256 == original_sha
        assert rec.reconstructed_pages == turns
        assert rec.total_pages_vaulted == 105
        assert rec.unique_pages_stored == 103
        assert rec.merkle_roots == [res0.merkle_root, res1.merkle_root, res2.merkle_root, res3.merkle_root]
        assert rec.compression_ratio > 1.5
        assert rec.active_token_reduction_pct >= 70.0

        manifest = rec.to_dict()
        assert validate_json_schema(manifest, VAULT_PROOF_JSON_SCHEMA) == []

        rec.sign(seed, "vault-key-1")
        assert rec.verify_signature(pub_b64) is True
        saved_vault_id = vault.vault_id

    if db_path is not None:
        # Cross-restart persistence check from disk.
        with LosslessPageVault(db_path=db_path) as reopened:
            assert reopened.vault_id == saved_vault_id
            rec2 = reopened.reconstruct_session(
                session_id,
                active_tail,
                expected_original_sha256=original_sha,
            )
            assert rec2.lossless_verified is True
            assert rec2.reconstructed_session_sha256 == original_sha
            assert reopened.stats(session_id)["total_pages_vaulted"] == 105


def test_tamper_rejection_sqlite_bitflip_and_merkle_proof(tmp_path: Path) -> None:
    db_path = tmp_path / "tamper.sqlite3"
    pages = [_make_mixed_turn(i) for i in range(12)]
    original_sha = compute_session_sha256(pages)

    with LosslessPageVault(db_path=db_path) as vault:
        res = vault.page_out("sess-tamper", 0, pages[:8])
        target_proof = res.page_proofs[3]
        target_sha = target_proof["page_sha256"]

        # 1-char tamper in Merkle proof sibling hash raises PageIntegrityError.
        bad_proof = copy.deepcopy(target_proof)
        sib = bad_proof["merkle_proof"][0]["hash"]
        bad_proof["merkle_proof"][0]["hash"] = ("f" if sib[0] != "f" else "0") + sib[1:]
        with pytest.raises(PageIntegrityError):
            vault.page_in(target_sha, proof=bad_proof)

        # Wrong expected_original_sha256 fails closed with manifest attached.
        with pytest.raises(PageIntegrityError) as mismatch_exc:
            vault.reconstruct_session(
                "sess-tamper",
                pages[8:],
                expected_original_sha256="0" * 64,
            )
        assert mismatch_exc.value.manifest is not None
        assert mismatch_exc.value.manifest.lossless_verified is False
        assert mismatch_exc.value.manifest.reconstructed_session_sha256 == original_sha

        # Unknown / malformed page hashes fail closed.
        with pytest.raises(PageIntegrityError):
            vault.page_in("a" * 64)
        with pytest.raises(PageIntegrityError):
            vault.page_in("NOT_A_SHA256")

    # Flip 1 bit directly inside SQLite compressed_blob.
    raw_conn = sqlite3.connect(str(db_path))
    blob = bytes(
        raw_conn.execute(
            "SELECT compressed_blob FROM pages WHERE page_sha256 = ?",
            (target_sha,),
        ).fetchone()[0]
    )
    flipped = bytearray(blob)
    flipped[len(flipped) // 2] ^= 0x01
    with raw_conn:
        raw_conn.execute(
            "UPDATE pages SET compressed_blob = ? WHERE page_sha256 = ?",
            (bytes(flipped), target_sha),
        )
    raw_conn.close()

    with LosslessPageVault(db_path=db_path) as reopened:
        with pytest.raises(PageIntegrityError):
            reopened.page_in(target_sha)
        with pytest.raises(PageIntegrityError):
            reopened.reconstruct_session(
                "sess-tamper",
                pages[8:],
                expected_original_sha256=original_sha,
            )

    # Restore blob and corrupt stored merkle_proof_json; replay must still fail closed.
    raw_conn = sqlite3.connect(str(db_path))
    tampered_steps = copy.deepcopy(target_proof["merkle_proof"])
    s0 = tampered_steps[0]["hash"]
    tampered_steps[0]["hash"] = ("c" if s0[0] != "c" else "d") + s0[1:]
    with raw_conn:
        raw_conn.execute(
            "UPDATE pages SET compressed_blob = ? WHERE page_sha256 = ?",
            (blob, target_sha),
        )
        raw_conn.execute(
            "UPDATE batch_entries SET merkle_proof_json = ? WHERE session_id = ? AND page_index = 3",
            (json.dumps(tampered_steps), "sess-tamper"),
        )
    raw_conn.close()

    with LosslessPageVault(db_path=db_path) as reopened:
        with pytest.raises(PageIntegrityError):
            reopened.reconstruct_session(
                "sess-tamper",
                pages[8:],
                expected_original_sha256=original_sha,
            )


def test_compactor_interceptor_with_vault_end_to_end(tmp_path: Path) -> None:
    seed, pub = generate_ed25519_keypair()
    pub_b64 = b64_encode(pub)
    db_path = tmp_path / "compactor_vault.sqlite3"
    cert_log = tmp_path / "certs.jsonl"

    lease = MlockLease.create(
        lease_id="lease-vault-e2e",
        session_id="sess-vault-e2e",
        step0_goal="Preserve offset-0 frame while vaulting evicted history losslessly",
        mission_rules=MissionRules(forbidden_paths_ino=["1:42"], forbidden_actions=["write_auth"]),
        seed32=seed,
        key_id="k-vault",
    )
    slab = DynamicPinSlab(max_context_tokens=1200, dynamic_pin_max_fraction=0.25, min_age_compactions=2)
    assert slab.max_tokens == 300

    with LosslessPageVault(db_path=db_path) as vault:
        interceptor = CompactionInterceptor(
            lease,
            seed,
            "k-vault",
            dynamic_slab=slab,
            cert_log_path=cert_log,
            vault=vault,
        )

        # Build 3 consecutive compactions spanning 105 turns + 2 dynamic pins (pin1 ages & evicts in compaction 2).
        pin_old = ContextPage(
            page_id="pin-old",
            content="dynamic constraint old: keep API v2 pagination cursor stable\n" + ("c1 " * 120),
            role="dynamic_pin",
            pinned=True,
            sig_set=frozenset({"cursor", "v2", "stable"}),
            delta_erank=0.5,
        )
        pin_hot = ContextPage(
            page_id="pin-hot",
            content="dynamic constraint hot: preserve schema invariants\n" + ("c2 " * 120),
            role="dynamic_pin",
            pinned=True,
            sig_set=frozenset({"schema", "invariant", "preserve"}),
            dep_centrality=10.0,
            recent_reread_freq=10.0,
        )
        pin_new = ContextPage(
            page_id="pin-new",
            content="dynamic constraint new: enforce strict timeout bounds\n" + ("c3 " * 200),
            role="dynamic_pin",
            pinned=True,
            sig_set=frozenset({"timeout", "strict", "bounds"}),
            delta_erank=1.0,
        )

        evict_b0 = [ContextPage(page_id=f"e-{i}", content=_make_text_page_content(i), role="evict") for i in range(40)]
        evict_b1 = [ContextPage(page_id=f"e-{i}", content=_make_text_page_content(i), role="evict") for i in range(40, 75)]
        evict_b2 = [ContextPage(page_id=f"e-{i}", content=_make_text_page_content(i), role="evict") for i in range(75, 105)]

        # Compaction 0: pins pin_old + pin_hot, vaults evict_b0[:-2].
        r0 = interceptor.compact([pin_old, pin_hot, *evict_b0], workspace_state_digest="ws-0", keep_recent_evict=2)
        assert r0.vault_result is not None
        assert r0.certificate.evicted_segment_merkle_root == r0.vault_result.merkle_root
        assert r0.certificate.verify_signature(pub_b64) is True
        assert validate_json_schema(r0.certificate.to_dict(), COMPACTION_CERT_JSON_SCHEMA) == []
        assert r0.assembled_context.startswith(lease.pinned_text)
        assert "[MLOCK_VAULT_POINTERS]" in r0.assembled_context
        assert "[MLOCK_PAGE:" in r0.assembled_context or "[MLOCK_PAGE_SUMMARY|" in r0.assembled_context
        assert r0.certificate.tokens_after < r0.certificate.tokens_before
        assert (1.0 - r0.certificate.tokens_after / r0.certificate.tokens_before) >= 0.70

        # Compaction 1: carries retained_pages + evict_b1 (pins still age=1 -> retained).
        r1 = interceptor.compact(r0.retained_pages + evict_b1, workspace_state_digest="ws-1", keep_recent_evict=2)
        assert r1.vault_result is not None
        assert r1.certificate.evicted_segment_merkle_root == r1.vault_result.merkle_root
        assert r1.certificate.dynamic_pins_retained == 2
        assert r1.assembled_context.startswith(lease.pinned_text)
        assert (1.0 - r1.certificate.tokens_after / r1.certificate.tokens_before) >= 0.70

        # Compaction 2: pin_new triggers utility eviction of aged pin_old into the vault!
        r2 = interceptor.compact(
            r1.retained_pages + [pin_new] + evict_b2,
            workspace_state_digest="ws-2",
            keep_recent_evict=2,
        )
        assert r2.vault_result is not None
        assert r2.certificate.evicted_segment_merkle_root == r2.vault_result.merkle_root
        assert r2.certificate.dynamic_pins_evicted == 1
        assert r2.assembled_context.startswith(lease.pinned_text)
        assert (1.0 - r2.certificate.tokens_after / r2.certificate.tokens_before) >= 0.70

        # Check every vaulted page's Merkle proof verifies against its CompactionCertificate root.
        for res in (r0, r1, r2):
            assert res.vault_result is not None
            for proof in res.vault_result.page_proofs:
                assert proof["merkle_root"] == res.certificate.evicted_segment_merkle_root
                assert verify_merkle_proof(
                    proof["page_sha256"],
                    proof["merkle_proof"],
                    res.certificate.evicted_segment_merkle_root,
                )

        # Fault one evicted page back in and confirm byte-for-byte fidelity.
        sample_page = evict_b0[10]
        sample_sha = sample_page.digest()
        restored = interceptor.fault_page_in(sample_sha)
        assert restored == sample_page.content.encode("utf-8")

        # Tampered offset-0 frame aborts fail-closed without polluting vault batches.
        batches_before = len(vault.list_batches(lease.session_id))
        with pytest.raises(MlockTamperError):
            interceptor.compact(
                r2.retained_pages,
                workspace_state_digest="ws-bad",
                override_post_mlock_frame=lease.pinned_text[:-1] + "Z",
            )
        assert len(vault.list_batches(lease.session_id)) == batches_before

        # Full history reconstruction matches exact evicted order + active tail with 0 bytes lost.
        expected_contents = [p.content for p in (r0.evicted_pages + r1.evicted_pages + r2.evicted_pages + r2.retained_pages)]
        expected_sha = compute_session_sha256(expected_contents)
        manifest = interceptor.reconstruct_full_history(
            r2.retained_pages,
            expected_original_sha256=expected_sha,
        )
        assert manifest.lossless_verified is True
        assert manifest.reconstructed_session_sha256 == expected_sha
        assert manifest.reconstructed_pages == expected_contents
        assert manifest.active_token_reduction_pct >= 70.0
        assert validate_json_schema(manifest.to_dict(), VAULT_PROOF_JSON_SCHEMA) == []
