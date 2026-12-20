"""Tests for mlock-lease v0.2.0 packaging, read-only shadow trace auditor, and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from mlock import __version__
from mlock.audit import render_audit_html, run_audit
from mlock.verify import verify_artifact, verify_audit_report

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OUT_DIR = REPO_ROOT / "mlock" / "out"
LIVE_AUDIT_JSON = OUT_DIR / "live_audit_report.json"
LIVE_AUDIT_HTML = OUT_DIR / "live_audit_report.html"
LIVE_PAIRS_JSON = OUT_DIR / "paired_receipts_summary.json"
DEMO_BUNDLE_JSON = OUT_DIR / "demo_bundle.json"


def _write_jsonl(path: Path, rows: list[dict[str, object] | str]) -> Path:
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_version_and_pyproject_zero_dependencies() -> None:
    assert __version__ == "0.3.0"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "mlock-lease"' in pyproject
    assert 'version = "0.3.0"' in pyproject
    assert "dependencies = []" in pyproject
    assert 'mlock = "mlock.cli:main"' in pyproject


def test_audit_ingests_all_three_formats_and_detectors(tmp_path: Path) -> None:
    # 1. Claude Code tool-events.jsonl (with integer 0/1 success + loop + post-gap reread)
    claude_rows: list[dict[str, object]] = []
    ts = 1778400000
    for i in range(4):
        claude_rows.append(
            {
                "cwd": "/Users/alice/projects/alpha-core",
                "tool": "Read",
                "file_path": "/Users/alice/projects/alpha-core/src/mod.py",
                "session_id": "raw-session-claude-1",
                "success": 1,
                "error_marker": "",
                "ts": ts + i,
            }
        )
    # 12 unrelated reads to cross compaction gap >= 10, then re-read mod.py unchanged
    for i in range(12):
        claude_rows.append(
            {
                "cwd": "/Users/alice/projects/alpha-core",
                "tool": "Read",
                "file_path": f"/Users/alice/projects/alpha-core/src/other_{i}.py",
                "session_id": "raw-session-claude-1",
                "success": 1,
                "ts": ts + 10 + i,
            }
        )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Read",
            "file_path": "/Users/alice/projects/alpha-core/src/mod.py",
            "session_id": "raw-session-claude-1",
            "success": 1,
            "ts": ts + 30,
        }
    )
    # Failed edit excluded from pairing, successful edit paired to failing Bash
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Edit",
            "file_path": "/Users/alice/projects/alpha-core/src/mod.py",
            "session_id": "raw-session-claude-1",
            "success": 0,
            "error_marker": "Error: old_string not found",
            "ts": ts + 31,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Edit",
            "file_path": "/Users/alice/projects/alpha-core/src/mod.py",
            "session_id": "raw-session-claude-1",
            "success": 1,
            "ts": ts + 32,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Bash",
            "file_path": "",
            "session_id": "raw-session-claude-1",
            "success": 0,
            "error_marker": "failed",
            "ts": ts + 33,
        }
    )
    # Successful edit paired to passing Bash burst
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Write",
            "file_path": "/Users/alice/projects/alpha-core/src/task-123.py",
            "session_id": "raw-session-claude-1",
            "success": 1,
            "ts": ts + 34,
        }
    )
    for j in range(3):
        claude_rows.append(
            {
                "cwd": "/Users/alice/projects/alpha-core",
                "tool": "Bash",
                "file_path": "",
                "session_id": "raw-session-claude-1",
                "success": 1,
                "ts": ts + 35 + j,
            }
        )
    # Ensure denied keywords and secrets are dropped strictly while task-123 stays
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/acme-corp",
            "tool": "Read",
            "file_path": "/Users/alice/projects/acme-corp/secret.py",
            "session_id": "raw-denied-1",
            "success": 1,
            "ts": ts + 40,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Bash",
            "file_path": "/Users/alice/projects/alpha-core/sk-test123456",
            "session_id": "raw-secret-1",
            "success": 1,
            "ts": ts + 41,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Bash",
            "file_path": "ghp_abcdef1234567890",
            "session_id": "raw-secret-2",
            "success": 1,
            "ts": ts + 42,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Bash",
            "file_path": "Bearer mysecretvalue123",
            "session_id": "raw-secret-3",
            "success": 1,
            "ts": ts + 43,
        }
    )
    claude_rows.append(
        {
            "cwd": "/Users/alice/projects/alpha-core",
            "tool": "Read",
            "file_path": "/Users/alice/projects/alpha-core/contact-alice@example.org",
            "session_id": "raw-email-1",
            "success": 1,
            "ts": ts + 44,
        }
    )
    f_claude = _write_jsonl(tmp_path / "claude.jsonl", claude_rows)

    # 2. OpenAI / Anthropic / MCP JSON-RPC stream
    rpc_rows: list[dict[str, object]] = [
        {
            "session_id": "raw-rpc-1",
            "cwd": "/Users/alice/projects/alpha-core",
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": "/Users/alice/projects/alpha-core/a.py"}},
            "ts": ts + 50,
        },
        {
            "session_id": "raw-rpc-1",
            "cwd": "/Users/alice/projects/alpha-core",
            "content": [
                {"type": "tool_use", "id": "tu1", "name": "edit_file", "input": {"path": "/Users/alice/projects/alpha-core/a.py"}},
                {"type": "tool_result", "tool_use_id": "tu1", "is_error": False},
            ],
            "ts": ts + 51,
        },
        {
            "session_id": "raw-rpc-1",
            "cwd": "/Users/alice/projects/alpha-core",
            "tool_calls": [
                {"id": "oc1", "function": {"name": "bash", "arguments": json.dumps({"command": "ruff check ."})}},
                {"id": "oc2", "function": {"name": "bash", "arguments": json.dumps({"command": "ruff check ."})}},
            ],
            "success": True,
            "ts": ts + 52,
        },
    ]
    f_rpc = _write_jsonl(tmp_path / "rpc.jsonl", rpc_rows)

    # 3. Antigravity transcript.jsonl with measured tokens and exit_code
    agy_rows: list[dict[str, object]] = [
        {
            "session_id": "raw-agy-1",
            "cwd": "/Users/alice/projects/alpha-core",
            "tool_calls": [{"name": "write_file", "args": {"path": "/Users/alice/projects/alpha-core/b.py"}}],
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_tokens": 500,
            "exit_code": 0,
            "ts": "2026-12-01T10:00:00Z",
        },
        {
            "session_id": "raw-agy-1",
            "cwd": "/Users/alice/projects/alpha-core",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
            "input_tokens": 800,
            "output_tokens": 200,
            "cache_read_tokens": 400,
            "exit_code": 1,
            "ts": "2026-12-01T10:00:05Z",
        },
    ]
    f_agy = _write_jsonl(tmp_path / "agy.jsonl", agy_rows)

    out_json = tmp_path / "audit.json"
    out_html = tmp_path / "audit.html"
    out_pairs = tmp_path / "pairs.json"
    report, pairs, html_text = run_audit(
        [f_claude, f_rpc, f_agy],
        allow_repos=["alpha-core"],
        deny_keywords=["acme-corp"],
        redact=True,
        seed32=bytes(range(32)),
        out_json=out_json,
        out_html=out_html,
        out_pairs=out_pairs,
    )

    assert report["schema"] == "mlock.audit_report.v0.1"
    assert report["trace_summary"]["denied_dropped"] == 4
    assert report["trace_summary"]["input_formats"]["claude_tool_events"] >= 1
    assert report["trace_summary"]["input_formats"]["mcp_jsonrpc"] == 1
    assert report["trace_summary"]["input_formats"]["anthropic_messages"] == 1
    assert report["trace_summary"]["input_formats"]["openai_tool_calls"] == 2
    assert report["trace_summary"]["input_formats"]["antigravity_transcript"] == 2

    st = report["detectors"]["sigthrash_v2"]
    assert st["escalation_counts"]["WARN_1"] >= 1
    assert st["escalation_counts"]["HALT_3"] >= 1
    assert st["structural_loop_alerts"] >= 2
    assert st["token_source"] == "mixed_measured_and_estimated"
    assert st["measured_tokens_total"] == 3400

    keel = report["detectors"]["keel_offload"]
    assert keel["consecutive_identical_read_glob_grep"] >= 3
    assert keel["consecutive_bash_burst_calls"] >= 1
    assert keel["explicit_mechanical_cmd_cycles"] >= 1

    drift = report["detectors"]["mlock_compaction_drift"]
    assert drift["post_gap_unedited_rereads"] >= 1
    assert drift["worst_reread_gap_calls"] >= 10

    pr = report["detectors"]["paired_receipts"]
    assert pr["is_circular_self_label"] is False
    assert pr["n_failed_edits_excluded"] == 1
    assert pr["n_paired"] == 4
    assert pr["fail_count"] == 2
    assert pr["pass_count"] == 2
    assert pr["base_rate_q"] == 0.5
    assert pr["update3_gates"]["pilot_min_n"] == 500
    assert pr["update3_gates"]["public_min_n"] == 1000
    assert pr["update3_gates"]["ready_for_internal_pilot"] is False
    assert len(pairs["sample_receipts"]) == 4

    # Privacy isolation: zero raw paths, emails, session ids, secrets, or deny terms leaked.
    for artifact in (json.dumps(report), json.dumps(pairs), html_text):
        for forbidden in (
            "/Users/",
            "alice",
            "acme-corp",
            "raw-session-claude-1",
            "example.org",
            "sk-test123456",
            "ghp_abcdef1234567890",
            "mysecretvalue123",
            "\u2014",
            "\u2013",
        ):
            assert forbidden not in artifact, f"Leaked {forbidden!r} in output artifact"

    # Self-contained Black Amethyst HTML with no external links.
    assert "#05070D" in html_text
    assert "#8B5CF6" in html_text
    assert "#22D3EE" in html_text
    assert "@media print" in html_text
    assert "http://" not in html_text
    assert "https://" not in html_text
    assert "<svg" in html_text

    # Offline verification passes on both report and pairs summary, fails on 1-byte tamper.
    assert verify_audit_report(report)["valid"] is True
    assert verify_audit_report(pairs)["valid"] is True
    assert verify_artifact(report)["valid"] is True

    tampered = json.loads(json.dumps(report))
    tampered["trace_summary"]["events_kept"] += 1
    assert verify_audit_report(tampered)["valid"] is False

    # --no-redact leaves raw session ids visible for debugging mode.
    unredacted, _, _ = run_audit([f_claude], allow_repos=["alpha-core"], deny_keywords=["acme-corp"], redact=False)
    assert unredacted["privacy_posture"]["redacted"] is False
    assert unredacted["privacy_posture"]["raw_host_paths_emitted"] is True


def test_html_renderer_escapes_untrusted_labels() -> None:
    report = {
        "audit_id": "<script>alert(1)</script>",
        "version": "0.2.0",
        "generated_at_utc": "2026-12-20T00:00:00Z",
        "content_sha256": "0" * 64,
        "privacy_posture": {"redacted": True, "allow_repos": ["<b>repo</b>"], "deny_keywords_count": 1, "deny_policy_sha256": "a" * 64, "secret_prefix_filter": True},
        "trace_summary": {"total_lines_scanned": 1, "denied_dropped": 0, "events_kept": 1, "sessions_audited": 1, "repo_counts": {}, "top_tools": [], "date_range_utc": {}, "input_formats": {}},
        "detectors": {"sigthrash_v2": {"escalation_counts": {}, "top_thrashing_tool_classes": []}, "keel_offload": {}, "mlock_compaction_drift": {"session_call_distribution": {}}, "paired_receipts": {"wilson_95_ci": {}, "update3_gates": {}, "by_repo": {}}},
        "scope_and_non_leakage": {},
        "crypto_envelope": {"key_id": "k", "pqc_reserved_alg": "ML-DSA-65"},
    }
    rendered = render_audit_html(report)
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "<b>repo</b>" not in rendered


def test_cli_verify_proxy_demo_benchmark(tmp_path: Path) -> None:
    # Verify committed artifacts (demo bundle, live audit report, paired summary)
    for target in (DEMO_BUNDLE_JSON, LIVE_AUDIT_JSON, LIVE_PAIRS_JSON):
        assert target.exists(), f"Missing committed artifact {target}"
        proc = subprocess.run(
            [sys.executable, "-m", "mlock", "verify", str(target)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"verify failed for {target}: {proc.stdout} {proc.stderr}"
        assert "VERIFIED" in proc.stdout

        qproc = subprocess.run(
            [sys.executable, "-m", "mlock", "verify", str(target), "--quiet"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert qproc.returncode == 0
        assert qproc.stdout == ""

    # 1-byte tamper in live_audit_report.json must exit 1
    tampered_path = tmp_path / "tampered_audit.json"
    bad = json.loads(LIVE_AUDIT_JSON.read_text(encoding="utf-8"))
    bad["detectors"]["paired_receipts"]["fail_count"] += 1
    tampered_path.write_text(json.dumps(bad), encoding="utf-8")
    tproc = subprocess.run(
        [sys.executable, "-m", "mlock", "verify", str(tampered_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert tproc.returncode == 1

    # CLI demo
    demo_out = tmp_path / "cli_demo.json"
    dproc = subprocess.run(
        [sys.executable, "-m", "mlock", "demo", "--out", str(demo_out)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert dproc.returncode == 0
    assert demo_out.exists()

    # CLI benchmark
    bench_out = tmp_path / "cli_bench.json"
    bproc = subprocess.run(
        [sys.executable, "-m", "mlock", "benchmark", "--seed", "42", "--out", str(bench_out)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bproc.returncode == 0
    assert "all_gates_passed=True" in bproc.stdout

    # CLI proxy --stdin in shadow and enforce modes
    stdin_lines = "\n".join(
        [
            json.dumps({"tool": "read_file", "args": {"path": "/tmp/x.py"}}),
            json.dumps({"tool": "read_file", "args": {"path": "/tmp/x.py"}}),
            json.dumps({"tool": "read_file", "args": {"path": "/tmp/x.py"}}),
        ]
    ) + "\n"
    sproc = subprocess.run(
        [sys.executable, "-m", "mlock", "proxy", "--mode", "shadow", "--stdin"],
        cwd=str(REPO_ROOT),
        input=stdin_lines,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sproc.returncode == 0
    s_decisions = [json.loads(line) for line in sproc.stdout.strip().splitlines()]
    assert len(s_decisions) == 3
    assert all(d["allowed"] is True for d in s_decisions)

    bundle_out = tmp_path / "proxy_bundle.json"
    eproc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mlock",
            "proxy",
            "--mode",
            "enforce",
            "--stdin",
            "--out-bundle",
            str(bundle_out),
        ],
        cwd=str(REPO_ROOT),
        input=stdin_lines,
        capture_output=True,
        text=True,
        check=False,
    )
    assert eproc.returncode == 0
    e_decisions = [json.loads(line) for line in eproc.stdout.strip().splitlines()]
    assert e_decisions[-1]["allowed"] is False
    assert e_decisions[-1]["action_taken"] == "HALT_3"
    assert bundle_out.exists()
    assert verify_artifact(json.loads(bundle_out.read_text(encoding="utf-8")))["valid"] is True

    # Ensure committed HTML exists and contains no external links
    assert LIVE_AUDIT_HTML.exists()
    live_html = LIVE_AUDIT_HTML.read_text(encoding="utf-8")
    assert "http://" not in live_html
    assert "https://" not in live_html
