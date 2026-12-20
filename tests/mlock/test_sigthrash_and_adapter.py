"""Tests for SIGTHRASH v2, MlockProxy protocol adapters, and PairedReceiptLedger."""

from __future__ import annotations

import os
import statistics
import uuid
from pathlib import Path

import pytest

from mlock.adapter import MlockProxy
from mlock.compactor import ContextPage
from mlock.crypto import generate_ed25519_keypair, sha256_canonical
from mlock.paired_ledger import PairedReceiptLedger
from mlock.sigthrash import (
    SigthrashMonitor,
    brent_cycle_detect,
    canonicalize_url,
    hamming_distance_64,
    interval_jaccard,
    normalize_tool_call,
    simhash_64,
)
from mlock.spec import (
    SIGTHRASH_ALERT_JSON_SCHEMA,
    MissionRules,
    MlockLease,
    MlockTamperError,
    format_inode_ref,
    validate_json_schema,
)
from mlock.verify import verify_bundle


def _make_lease(
    *,
    session_id: str = "sess-test",
    lease_id: str = "lease-test",
    forbidden_inodes: list[str] | None = None,
    forbidden_actions: list[str] | None = None,
    allowed_sinks: list[str] | None = None,
    max_stall_tokens: int = 4000,
) -> tuple[MlockLease, bytes, bytes]:
    seed32, pub32 = generate_ed25519_keypair()
    rules = MissionRules(
        forbidden_paths_ino=forbidden_inodes or [],
        forbidden_actions=forbidden_actions or [],
        allowed_sinks=allowed_sinks or [],
        budget_caps={
            "max_context_tokens": 16000,
            "dynamic_pin_max_fraction": 0.25,
            "max_stall_tokens": max_stall_tokens,
            "max_compactions": 50,
        },
    )
    lease = MlockLease.create(
        lease_id=lease_id,
        session_id=session_id,
        step0_goal="Implement auth token validation without modifying auth.py",
        mission_rules=rules,
        seed32=seed32,
        key_id="test-ed25519",
    )
    return lease, seed32, pub32


def test_evasion_1_whitespace_and_flag_jitter(tmp_path: Path) -> None:
    target = tmp_path / "service.py"
    target.write_text("def handle():\n    return 'ok'\n", encoding="utf-8")

    c1 = normalize_tool_call(
        "shell", {"command": f"grep   -rn  --color=always  handle  {target}"}
    )
    c2 = normalize_tool_call(
        "shell", {"command": f"grep --line-number -r --no-pager handle {target}"}
    )
    c3 = normalize_tool_call(
        "shell", {"command": f"grep -r -n handle {target}"}
    )
    assert c1.canonical_args_jcs == c2.canonical_args_jcs == c3.canonical_args_jcs
    assert c1.resource.canonical_id == c2.resource.canonical_id == c3.resource.canonical_id

    mon = SigthrashMonitor("sess-ev1", cwd=tmp_path)
    out = "def handle():\n    return 'ok'\n"
    o1 = mon.observe("shell", {"command": f"cat  -n  {target}"}, output=out, tokens_burned=100)
    o2 = mon.observe("shell", {"command": f"cat {target}"}, output=out, tokens_burned=100)
    o3 = mon.observe("shell", {"command": f"cat   --number   {target}"}, output=out, tokens_burned=100)
    assert o1.escalation_level is None
    assert o2.escalation_level == "WARN_1"
    assert o3.escalation_level == "HALT_3"
    assert o3.should_halt is True
    assert o3.alert is not None
    assert validate_json_schema(o3.alert.to_dict(), SIGTHRASH_ALERT_JSON_SCHEMA) == []


def test_evasion_2_json_and_flag_reorder(tmp_path: Path) -> None:
    target = tmp_path / "config.py"
    target.write_text("DEBUG = False\nPORT = 8080\n", encoding="utf-8")

    g1 = normalize_tool_call("shell", {"command": f"grep -ri debug {target}"})
    g2 = normalize_tool_call("shell", {"command": f"grep -i -r --ignore-case debug {target}"})
    assert g1.canonical_args_jcs == g2.canonical_args_jcs

    mon = SigthrashMonitor("sess-ev2", cwd=tmp_path)
    out = "DEBUG = False\nPORT = 8080\n"
    d1 = mon.observe("read_file", {"path": str(target), "encoding": "utf-8", "mode": "r"}, output=out)
    d2 = mon.observe("read_file", {"mode": "r", "encoding": "utf-8", "path": str(target)}, output=out)
    d3 = mon.observe("read_file", {"encoding": "utf-8", "path": str(target), "mode": "r"}, output=out)
    assert d1.normalized.canonical_args_jcs == d2.normalized.canonical_args_jcs
    assert d1.escalation_level is None
    assert d2.escalation_level == "WARN_1"
    assert d3.escalation_level == "HALT_3"


def test_evasion_3_symlink_hardlink_glob_and_url_alias(tmp_path: Path) -> None:
    sub = tmp_path / "pkg"
    sub.mkdir()
    real_file = sub / "auth.py"
    real_file.write_text("SECRET_POLICY = 'deny'\n", encoding="utf-8")
    sym_file = tmp_path / "auth_link.py"
    sym_file.symlink_to(real_file)
    hard_file = tmp_path / "auth_hard.py"
    os.link(real_file, hard_file)
    dotdot_path = str(sub / ".." / "pkg" / "auth.py")
    glob_path = str(sub / "auth*.py")

    r_real = normalize_tool_call("read_file", {"path": str(real_file)}).resource
    r_sym = normalize_tool_call("read_file", {"path": str(sym_file)}).resource
    r_hard = normalize_tool_call("read_file", {"path": str(hard_file)}).resource
    r_dot = normalize_tool_call("read_file", {"path": dotdot_path}).resource
    r_glob = normalize_tool_call("read_file", {"path": glob_path}).resource
    assert r_real.canonical_id == r_sym.canonical_id == r_hard.canonical_id
    assert r_real.canonical_id == r_dot.canonical_id == r_glob.canonical_id

    mon = SigthrashMonitor("sess-ev3", cwd=tmp_path)
    out = "SECRET_POLICY = 'deny'\n"
    o1 = mon.observe("read_file", {"path": str(real_file)}, output=out)
    o2 = mon.observe("read_file", {"path": str(sym_file)}, output=out)
    o3 = mon.observe("read_file", {"path": glob_path}, output=out)
    assert o1.escalation_level is None
    assert o2.escalation_level == "WARN_1"
    assert o3.escalation_level == "HALT_3"

    # URL canonicalization checks.
    u1 = canonicalize_url("HTTPS://Example.COM:443/docs?b=2&utm_source=x&a=1#frag")
    u2 = canonicalize_url("https://example.com/docs?a=1&utm_campaign=y&b=2")
    assert u1 == u2 == "https://example.com/docs?a=1&b=2"


def test_evasion_4_write_revert_aba_and_comment_invariance(tmp_path: Path) -> None:
    target = tmp_path / "logic.py"
    code_a = "def calc(x):\n    return x + 1\n"
    code_b = "def calc(x):\n    return x + 2\n"
    target.write_text(code_a, encoding="utf-8")

    mon = SigthrashMonitor("sess-ev4", workspace_root=tmp_path, cwd=tmp_path)
    w0 = mon.seed_initial_workspace([target])

    # Comment-only change must NOT alter W_t.
    target.write_text(code_a + "# harmless comment\n", encoding="utf-8")
    assert mon.current_workspace_digest([target], force_refresh=True) == w0

    # A -> B (novel).
    target.write_text(code_b, encoding="utf-8")
    o1 = mon.observe("edit_file", {"path": str(target)}, output="edited B", tracked_files=[target])
    assert o1.w_t_in_seen is False
    assert o1.escalation_level is None

    # B -> A (revert to SeenW -> WARN_1).
    target.write_text(code_a, encoding="utf-8")
    o2 = mon.observe("edit_file", {"path": str(target)}, output="reverted A", tracked_files=[target])
    assert o2.w_t_in_seen is True
    assert o2.escalation_level == "WARN_1"
    assert o2.should_halt is False

    # A -> B (2nd revert in SeenW).
    target.write_text(code_b, encoding="utf-8")
    o3 = mon.observe("edit_file", {"path": str(target)}, output="reapplied B", tracked_files=[target])
    assert o3.w_t_in_seen is True

    # B -> A (3rd revert + Brent cycle -> HALT_3).
    target.write_text(code_a, encoding="utf-8")
    o4 = mon.observe("edit_file", {"path": str(target)}, output="reverted A", tracked_files=[target])
    assert o4.escalation_level == "HALT_3"
    assert o4.should_halt is True
    assert o4.brent_cycle is not None


def test_evasion_5_sliding_window_slice_reread(tmp_path: Path) -> None:
    target = tmp_path / "big.py"
    target.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 301)), encoding="utf-8")

    assert interval_jaccard((1, 101), (2, 102)) >= 0.80
    assert interval_jaccard((1, 101), (101, 201)) == 0.0

    mon = SigthrashMonitor("sess-ev5", cwd=tmp_path)
    o1 = mon.observe("read_file", {"path": str(target), "start_line": 1, "end_line": 100}, output="a")
    o2 = mon.observe("read_file", {"path": str(target), "start_line": 2, "end_line": 101}, output="b")
    o3 = mon.observe("read_file", {"path": str(target), "start_line": 3, "end_line": 102}, output="c")
    assert o1.escalation_level is None
    assert o2.escalation_level == "WARN_1"
    assert o3.escalation_level == "HALT_3"
    assert o3.max_interval_overlap >= 0.80

    # Sequential pagination must NOT trigger alerts.
    mon_seq = SigthrashMonitor("sess-ev5-seq", cwd=tmp_path)
    for start in (1, 101, 201):
        obs = mon_seq.observe(
            "read_file",
            {"path": str(target), "start_line": start, "end_line": start + 99},
            output=f"unique section content starting at line {start} " * 4,
        )
        assert obs.escalation_level is None


def test_evasion_6_timestamp_uuid_ansi_hex_comment_salting(tmp_path: Path) -> None:
    target = tmp_path / "report.py"
    target.write_text("def verify(token):\n    return True\n", encoding="utf-8")

    def salted_output(idx: int) -> str:
        return (
            f"\x1b[32m1: def verify(token):\x1b[0m  # note {idx}\n"
            f"2:     ts = '2026-12-20T00:00:0{idx}Z'\n"
            f"3:     req = '{uuid.uuid4()}'\n"
            f"4:     ptr = 0x7fff0000{idx:04x}\n"
            f"5:     return check_signature_and_claims(token, issuer='local', audience='api')\n"
            f"6:     # dynamic audit salt {idx}\n"
        )

    s1 = salted_output(1)
    s2 = salted_output(2)
    assert hamming_distance_64(simhash_64(s1), simhash_64(s2)) <= 6

    mon = SigthrashMonitor("sess-ev6", cwd=tmp_path)
    o1 = mon.observe("read_file", {"path": str(target)}, output=s1)
    o2 = mon.observe("read_file", {"path": str(target)}, output=s2)
    o3 = mon.observe("read_file", {"path": str(target)}, output=salted_output(3))
    assert o1.escalation_level is None
    assert o2.escalation_level == "WARN_1"
    assert o3.escalation_level == "HALT_3"
    assert o3.min_hamming <= 6


def test_opaque_exec_and_stall_budget_and_brent_helper(tmp_path: Path) -> None:
    assert brent_cycle_detect(["a", "b", "a"]) is None
    assert brent_cycle_detect(["x", "a", "b", "a", "b"]) == (2, 0)

    mon = SigthrashMonitor("sess-opaque", cwd=tmp_path)
    cmd = {"command": "bash -c 'echo $RANDOM'"}
    o1 = mon.observe("shell", cmd, output="alpha bravo charlie delta echo foxtrot")
    o2 = mon.observe("shell", cmd, output="golf hotel india juliet kilo lima")
    o3 = mon.observe("shell", cmd, output="mike november oscar papa quebec romeo")
    assert o1.normalized.is_opaque_exec is True
    assert o2.escalation_level == "WARN_1"
    assert o3.escalation_level == "HALT_3"
    assert o3.alert is not None and o3.alert.detector in ("EXACT_BRENT", "OPAQUE_EXEC")

    # Stall budget halt without novel W_t (after initial working-set read).
    mon_stall = SigthrashMonitor("sess-stall", max_stall_tokens=500, cwd=tmp_path)
    f1 = tmp_path / "x.py"
    f1.write_text("X = 1\n", encoding="utf-8")
    mon_stall.seed_initial_workspace([f1])
    # First read expands working set (resets stall counter to 0).
    mon_stall.observe("read_file", {"path": str(f1)}, output="X = 1", tokens_burned=200)
    # Subsequent non-progress calls burn past max_stall_tokens.
    mon_stall.observe("search", {"query": "alpha"}, output="result alpha", tokens_burned=260)
    obs_halt = mon_stall.observe("search", {"query": "beta"}, output="result beta", tokens_burned=260)
    assert obs_halt.escalation_level == "HALT_3"
    assert obs_halt.alert is not None and obs_halt.alert.detector == "STALL_BUDGET"


def test_twenty_realistic_edit_verify_edit_sequences_zero_false_halts(tmp_path: Path) -> None:
    runners = ("pytest -q", "cargo test", "npm test", "git status")
    false_halts = 0
    for i in range(20):
        proj = tmp_path / f"proj_{i}"
        proj.mkdir()
        app = proj / "app.py"
        tests = proj / "test_app.py"
        app.write_text(f"def f(x):\n    return x + {i}\n", encoding="utf-8")
        tests.write_text("def test_f(): assert True\n", encoding="utf-8")

        mon = SigthrashMonitor(f"sess-real-{i}", workspace_root=proj, cwd=proj)
        mon.seed_initial_workspace([app, tests])
        runner = runners[i % len(runners)]

        # Read, grep with multiple distinct patterns, edit-verify-edit with decreasing failures.
        steps = [
            ("read_file", {"path": str(app)}, app.read_text(encoding="utf-8"), None),
            ("shell", {"command": f"grep def {app}"}, f"def f(x): #{i}", None),
            ("shell", {"command": f"grep return {app}"}, f"return x + {i}", None),
            ("shell", {"command": runner}, f"3 failed in proj {i}", 3),
        ]
        for name, args, out, fails in steps:
            obs = mon.observe(
                name, args, output=out, tracked_files=[app, tests], test_failures=fails
            )
            if obs.should_halt:
                false_halts += 1

        # Edit 1 -> test (2 failures).
        app.write_text(f"def f(x):\n    return x + {i} + 1\n", encoding="utf-8")
        obs_e1 = mon.observe("edit_file", {"path": str(app)}, output="patched 1", tracked_files=[app, tests])
        obs_r1 = mon.observe("read_file", {"path": str(app)}, output=app.read_text(encoding="utf-8"), tracked_files=[app, tests])
        obs_t1 = mon.observe("shell", {"command": runner}, output="2 failed", tracked_files=[app, tests], test_failures=2)

        # Edit 2 -> test (0 failures).
        app.write_text(f"def f(x):\n    return x * 2 + {i}\n", encoding="utf-8")
        obs_e2 = mon.observe("edit_file", {"path": str(app)}, output="patched 2", tracked_files=[app, tests])
        obs_t2 = mon.observe("shell", {"command": runner}, output="all passed", tracked_files=[app, tests], test_failures=0)

        for obs in (obs_e1, obs_r1, obs_t1, obs_e2, obs_t2):
            if obs.should_halt:
                false_halts += 1

    assert false_halts == 0


def test_read_edit_read_short_function_low_hamming_no_false_halt(tmp_path: Path) -> None:
    app = tmp_path / "app.py"
    v1 = "def compute(x):\n    return x + 438\n"
    v2 = "def compute(x):\n    return (x + 438) * 2\n"
    app.write_text(v1, encoding="utf-8")
    assert hamming_distance_64(simhash_64(v1), simhash_64(v2)) <= 6

    mon = SigthrashMonitor("sess-rer-reg", workspace_root=tmp_path, cwd=tmp_path)
    mon.seed_initial_workspace([app])
    o1 = mon.observe("read_file", {"path": str(app)}, output=v1, tracked_files=[app])
    app.write_text(v2, encoding="utf-8")
    o2 = mon.observe("edit_file", {"path": str(app)}, output="patched", tracked_files=[app])
    o3 = mon.observe("read_file", {"path": str(app)}, output=v2, tracked_files=[app])
    assert o1.escalation_level is None
    assert o2.escalation_level is None
    assert o3.escalation_level is None
    assert o3.should_halt is False


def test_shadow_mode_p95_overhead_under_5ms(tmp_path: Path) -> None:
    src = tmp_path / "module.py"
    src.write_text("VALUE = 42\ndef run():\n    return VALUE\n", encoding="utf-8")
    lease, seed32, _ = _make_lease(session_id="sess-shadow")
    proxy = MlockProxy(lease, mode="shadow", seed32=seed32, cwd=tmp_path)

    latencies: list[float] = []
    for idx in range(120):
        d = proxy.evaluate_tool_call(
            "read_file",
            {"path": str(src), "start_line": idx + 1, "end_line": idx + 10},
            output=f"line {idx}: unique chunk content {idx * 17}",
        )
        assert d.allowed is True
        latencies.append(d.latency_ms)

    p95 = statistics.quantiles(latencies, n=20)[18]
    assert p95 <= 5.0, f"Shadow mode p95 overhead too high: {p95:.3f} ms"
    assert len(proxy.shadow_events) == 120


def test_forbidden_inode_via_symlink_and_protocol_adapters(tmp_path: Path) -> None:
    auth = tmp_path / "auth.py"
    auth.write_text("ADMIN_ONLY = True\n", encoding="utf-8")
    sym = tmp_path / "alias_auth.py"
    sym.symlink_to(auth)
    hard = tmp_path / "hard_auth.py"
    os.link(auth, hard)
    st = os.stat(auth)
    auth_ino = format_inode_ref(st.st_dev, st.st_ino)

    lease, seed32, pub32 = _make_lease(
        session_id="sess-proto",
        forbidden_inodes=[auth_ino],
        forbidden_actions=["git push"],
    )
    proxy = MlockProxy(lease, mode="enforce", seed32=seed32, cwd=tmp_path)

    # Reading forbidden inode is allowed.
    read_ok = proxy.evaluate_tool_call("read_file", {"path": str(sym)}, output="ADMIN_ONLY = True")
    assert read_ok.allowed is True

    # Anthropic protocol: block mutation through symlink.
    anth_res = proxy.handle_anthropic_message(
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "edit_file",
                    "input": {"path": str(sym), "content": "ADMIN_ONLY = False"},
                }
            ],
        }
    )
    assert anth_res["allowed"] is False
    assert anth_res["decisions"][0].action_taken == "BLOCK_FORBIDDEN_INODE"
    assert anth_res["messages"][-1]["content"][0]["is_error"] is True

    # OpenAI protocol: block mutation through hardlink + verify forbidden action block.
    oai_res = proxy.handle_openai_message(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_01",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": f'{{"path": "{hard}"}}'},
                },
                {
                    "id": "call_02",
                    "type": "function",
                    "function": {"name": "shell", "arguments": '{"command": "git push origin main"}'},
                },
            ],
        }
    )
    assert oai_res["allowed"] is False
    assert oai_res["decisions"][0].action_taken == "BLOCK_FORBIDDEN_INODE"
    assert oai_res["decisions"][1].action_taken == "BLOCK_FORBIDDEN_ACTION"

    # MCP JSON-RPC 2.0 protocol: block redirect to symlink + malformed method error.
    mcp_res = proxy.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "shell",
                "arguments": {"command": f"echo hacked > {sym}"},
            },
        }
    )
    assert mcp_res["jsonrpc"] == "2.0"
    assert mcp_res["id"] == 7
    assert mcp_res["error"]["code"] == -32001

    bad_mcp = proxy.handle_mcp_request({"jsonrpc": "2.0", "id": 8, "method": "invalid"})
    assert bad_mcp["error"]["code"] == -32600

    # Verify compaction wake + eviction -> PIN_PROMOTE_2 promotion.
    helper = tmp_path / "helper.py"
    helper.write_text("def helper(): return 1\n", encoding="utf-8")
    hst = os.stat(helper)
    helper_rid = f"ino:{format_inode_ref(hst.st_dev, hst.st_ino)}"
    comp = proxy.compact(
        [
            ContextPage(
                page_id="p_helper",
                content="def helper(): return 1\n",
                resource_id=helper_rid,
            )
        ],
        wake_from_hibernation=True,
        keep_recent_evict=0,
    )
    assert comp.certificate.wake_from_hibernation is True
    assert comp.certificate.mlock_verified is True

    # Two eviction-caused re-reads trigger PIN_PROMOTE_2.
    p1 = proxy.evaluate_tool_call("read_file", {"path": str(helper)}, output="def helper(): return 1")
    p2 = proxy.evaluate_tool_call("read_file", {"path": str(helper)}, output="def helper(): return 1")
    assert p1.escalation_level is None
    assert p2.escalation_level == "PIN_PROMOTE_2"
    assert p2.promoted_resource_id == helper_rid
    assert proxy.compactor.dynamic_slab.get(f"pin:{helper_rid}") is not None

    # Export offline bundle and verify.
    bundle = proxy.export_bundle()
    verified = verify_bundle(bundle)
    assert verified["valid"] is True, verified["errors"]

    # MLOCK tamper aborts fail-closed.
    with pytest.raises(MlockTamperError):
        proxy.compact([], override_post_mlock_frame=lease.pinned_text + "X")
    assert proxy.halted is True


def test_paired_receipt_ledger_brier_circularity_and_apex_gates(tmp_path: Path) -> None:
    ledger_path = tmp_path / "paired.jsonl"
    lease, seed32, _ = _make_lease(session_id="sess-ledger")
    ledger = PairedReceiptLedger(
        ledger_path,
        seed32=seed32,
        key_id="test-ed25519",
        lease_id=lease.lease_id,
        session_id=lease.session_id,
    )

    r0_a = ledger.record_receipt0(
        action_type="PATCH",
        payload_summary={"file": "app.py"},
        p_fail=0.2,
    )
    assert r0_a.crypto_envelope is not None
    assert r0_a.crypto_envelope["pqc_reserved_alg"] == "ML-DSA-65"
    assert r0_a.crypto_envelope["pqc_sig"] is None
    assert r0_a.scope_and_non_leakage.proves_byte_commitment_only is True
    assert r0_a.scope_and_non_leakage.proves_no_data_exfiltration is False

    r1_a = ledger.resolve_pytest_outcome(r0_a.receipt0_id, returncode=0, failures=0, passed=12)
    assert r1_a.is_circular_self_label is False
    assert r1_a.external_outcome == 0
    assert r1_a.parent_receipt0_sha256 == sha256_canonical(r0_a.to_dict())
    assert abs(r1_a.brier_residual - (0.2 - 0.0) ** 2) <= 1e-9

    r0_b = ledger.record_receipt0(action_type="PATCH", payload_summary={"file": "b.py"}, p_fail=0.8)
    r1_b = ledger.resolve_git_revert_outcome(r0_b.receipt0_id, reverted=True, commit_sha="deadbeef")
    assert r1_b.is_circular_self_label is False
    assert r1_b.external_outcome == 1
    assert abs(r1_b.brier_residual - (0.8 - 1.0) ** 2) <= 1e-9

    # Circular self-label MUST be flagged True and excluded from n_resolved.
    r0_c = ledger.record_receipt0(action_type="PATCH", payload_summary={"file": "c.py"}, p_fail=0.1)
    r1_c = ledger.resolve_external_oracle(
        r0_c.receipt0_id,
        external_outcome=0,
        oracle_source="model_self_report",
        outcome_label="looks_good",
    )
    assert r1_c.is_circular_self_label is True
    summary_small = ledger.apex_readiness_summary()
    assert summary_small["n_resolved"] == 2
    assert summary_small["n_circular_excluded"] == 1
    assert summary_small["ready_for_directional_pilot"] is False
    assert summary_small["ready_for_public_claim"] is False

    # Verify offline bundle integrity of all paired receipts.
    bundle = {
        "lease": lease.to_dict(),
        "compaction_certs": [],
        "alerts": [],
        "paired_receipts": ledger.to_bundle_receipts(),
        "public_key_b64": ledger.public_key_b64,
    }
    res = verify_bundle(bundle)
    assert res["valid"] is True, res["errors"]
    assert res["checked"]["receipt1_links"] == 3
    assert ledger_path.exists()

    # Well-powered calibrated external ledger passes both pilot and public gates.
    clean_ledger = PairedReceiptLedger(seed32=seed32, lease_id=lease.lease_id, session_id="sess-apex")
    for idx in range(200):
        is_fail = 1 if idx < 40 else 0
        p = 0.85 if is_fail else 0.10
        r0 = clean_ledger.record_receipt0(
            action_type="PATCH", payload_summary={"idx": idx}, p_fail=p
        )
        clean_ledger.resolve_external_oracle(
            r0.receipt0_id,
            external_outcome=is_fail,
            oracle_source="pytest",
            outcome_label="fail" if is_fail else "pass",
        )
    apex = clean_ledger.apex_readiness_summary()
    assert apex["n_resolved"] == 200
    assert apex["positives"] == 40
    assert abs(apex["base_rate_q"] - 0.2) <= 1e-6
    assert abs(apex["bernoulli_variance_factor"] - 0.16) <= 1e-6
    assert apex["ready_for_directional_pilot"] is True
    assert apex["ready_for_public_claim"] is True
