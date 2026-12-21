"""Integration tests for mlock-lease v0.3.0 wiring, CLI subcommands, and cross-runtime proofs."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import mlock
from mlock import (
    LosslessPageVault,
    MlockReverseProxyServer,
    __version__,
    normalize_universal_action,
    verify_artifact,
    verify_refusal,
    verify_vault_proof,
)
from mlock.audit import run_audit
from mlock.crypto import sha256_bytes
from mlock.server import ServerConfig
from mlock.spec import MissionRules, MlockLease

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
OUT_DIR = REPO_ROOT / "mlock" / "out"
UNIVERSAL_BUNDLE = OUT_DIR / "universal_lossless_bundle.json"
MULTI_HARNESS_AUDIT = OUT_DIR / "multi_harness_audit.json"
LIVE_AUDIT_JSON = OUT_DIR / "live_audit_report.json"
DEMO_BUNDLE_JSON = OUT_DIR / "demo_bundle.json"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_v03_exports_and_packaging() -> None:
    assert __version__ == "0.3.1"
    assert mlock.VAULT_PROOF_SCHEMA_VERSION == "mlock.vault_proof.v0.1"
    assert mlock.REPO_SCAN_SCHEMA_VERSION == "mlock.repo_scan.v0.1"
    assert mlock.REFUSAL_SCHEMA_VERSION == "mlock.refusal.v0.1"
    assert len(mlock.UNIVERSAL_SCHEMES) == 8
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.3.1"' in pyproject
    assert "dependencies = []" in pyproject
    assert "[tool.setuptools.package-data]" in pyproject
    assert 'mlock = ["verify.mjs"]' in pyproject


def test_cli_serve_with_vault_db_and_reconstruct(tmp_path: Path) -> None:
    db_path = tmp_path / "vault.sqlite3"
    session_id = "sess-cli-reconstruct"
    pages = [
        {"turn": 0, "scheme": "fs://", "path": "src/app.py", "data": "x" * 120},
        {"turn": 1, "scheme": "trade://", "symbol": "NVDA", "bid": 125.0},
        {"turn": 2, "scheme": "sql://", "query": "SELECT 1", "rows": [1, 2, 3]},
    ]
    with LosslessPageVault(db_path=db_path, vault_id="vault-cli-test") as vault:
        ev = vault.page_out(session_id, 0, pages)
        page_sha = ev.page_hashes[0]

    # 1. mlock reconstruct emits a signed mlock.vault_proof.v0.1 manifest
    proof_out = tmp_path / "proof.json"
    rproc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mlock",
            "reconstruct",
            "--vault-db",
            str(db_path),
            "--session",
            session_id,
            "--seed",
            "42",
            "--out",
            str(proof_out),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert rproc.returncode == 0, f"reconstruct failed: {rproc.stdout} {rproc.stderr}"
    assert "lossless=True" in rproc.stdout
    proof_doc = json.loads(proof_out.read_text(encoding="utf-8"))
    assert proof_doc["schema_version"] == "mlock.vault_proof.v0.1"
    assert proof_doc["proof_type"] == "SESSION_MANIFEST"
    assert proof_doc["lossless_verified"] is True
    assert proof_doc["crypto_envelope"] is not None

    # Verify in Python AND Node
    assert verify_vault_proof(proof_doc)["valid"] is True
    assert verify_artifact(proof_doc)["valid"] is True
    py_v = subprocess.run(
        [sys.executable, "-m", "mlock", "verify", str(proof_out)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert py_v.returncode == 0, py_v.stdout + py_v.stderr
    assert "VERIFIED vault_proof" in py_v.stdout

    node_v = subprocess.run(
        ["node", "mlock/verify.mjs", str(proof_out)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert node_v.returncode == 0, node_v.stdout + node_v.stderr
    assert "VERIFIED vault_proof" in node_v.stdout

    # Standalone PAGE_PROOF verification
    page_proof = proof_doc["page_proofs"][0]
    assert verify_vault_proof(page_proof)["valid"] is True
    assert verify_artifact(page_proof)["valid"] is True

    # 2. mlock serve launches with --vault-db and serves /_mlock/health and /_mlock/vault/page-in
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mlock",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--mode",
            "shadow",
            "--vault-db",
            str(db_path),
            "--seed",
            "42",
        ],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        health = None
        for _ in range(40):
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/_mlock/health", timeout=1.0
                ) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    break
            except Exception:
                time.sleep(0.05)
        assert health is not None, "mlock serve did not become ready"
        assert health["version"] == "0.3.0"
        assert health["mode"] == "shadow"

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/_mlock/vault/page-in",
            data=json.dumps({"page_sha256": page_sha}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            page_resp = json.loads(resp.read().decode("utf-8"))
        assert page_resp["page_sha256"] == page_sha
        assert page_resp["verified"] is True
        assert "src/app.py" in page_resp["content_utf8"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3.0)


def test_verify_refusal_python_and_node(tmp_path: Path) -> None:
    seed32 = bytes.fromhex(sha256_bytes(b"mlock-refusal-test-seed"))
    rules = MissionRules(forbidden_actions=["trade://order/*"])
    lease = MlockLease.create(
        lease_id="lease-refusal-test",
        session_id="sess-refusal-test",
        step0_goal="Block live orders.",
        mission_rules=rules,
        seed32=seed32,
        key_id="k-refusal",
    )
    server = MlockReverseProxyServer(
        config=ServerConfig(host="127.0.0.1", port=0, mode="enforce", forbidden_rules=["trade://order/*"]),
        lease=lease,
        seed32=seed32,
        key_id="k-refusal",
    )
    try:
        action = normalize_universal_action("place_order", {"symbol": "NVDA", "qty": 100})
        refusal = server.build_refusal_envelope(
            protocol="mcp",
            tool_name="place_order",
            action_taken="FORBIDDEN_ACTION",
            reason="Blocked trade://order/NVDA",
            receipt0_id="r0-test-1",
            action=action,
        )
    finally:
        server.server_close()

    assert verify_refusal(refusal)["valid"] is True
    assert verify_artifact(refusal)["valid"] is True

    refusal_path = tmp_path / "refusal.json"
    refusal_path.write_text(json.dumps(refusal, sort_keys=True) + "\n", encoding="utf-8")
    assert subprocess.run(
        [sys.executable, "-m", "mlock", "verify", str(refusal_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    ).returncode == 0
    assert subprocess.run(
        ["node", "mlock/verify.mjs", str(refusal_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    ).returncode == 0

    tampered = dict(refusal)
    tampered["reason"] = "Tampered reason"
    assert verify_refusal(tampered)["valid"] is False
    bad_path = tmp_path / "refusal_bad.json"
    bad_path.write_text(json.dumps(tampered, sort_keys=True) + "\n", encoding="utf-8")
    assert subprocess.run(
        [sys.executable, "-m", "mlock", "verify", str(bad_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    ).returncode == 1
    assert subprocess.run(
        ["node", "mlock/verify.mjs", str(bad_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    ).returncode == 1


def test_audit_autodetects_all_7_formats_and_8_schemes(tmp_path: Path) -> None:
    rows = [
        # 1. claude_tool_events (fs://)
        {"cwd": "/tmp/ws/demo-repo", "tool": "Read", "file_path": "/tmp/ws/demo-repo/a.py", "session_id": "s1", "success": 1, "ts": 1778400000},
        # 2. claude_transcript (shell://)
        {"session_id": "s2", "type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls -la"}}]}},
        # 3. antigravity_transcript (sql://)
        {"session_id": "s3", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "sql_query", "args": {"query": "SELECT * FROM demo_repo.events"}}], "input_tokens": 100, "output_tokens": 20, "exit_code": 0},
        # 4. openai_api (trade://)
        {"session_id": "s4", "tool_calls": [{"id": "c1", "function": {"name": "get_quote", "arguments": json.dumps({"symbol": "NVDA"})}}]},
        # 5. anthropic_api (http://)
        {"session_id": "s5", "content": [{"type": "tool_use", "id": "a1", "name": "http_get", "input": {"url": "https://api.example.com/v1/status"}}]},
        # 6. otel_genai (browser://)
        {"gen_ai.system": "openai", "gen_ai.tool.name": "browser_navigate", "gen_ai.tool.call.arguments": json.dumps({"url": "https://shop.example.com/cart"}), "gen_ai.conversation.id": "s6", "gen_ai.usage.input_tokens": 50},
        # 7. mcp_jsonrpc (mcp://)
        {"session_id": "s7", "jsonrpc": "2.0", "method": "tools/call", "params": {"name": "mcp_ledger_read", "arguments": {"server": "ledger", "tool": "read"}}},
        # 8. generic_jsonl (generic://)
        {"session_id": "s8", "tool": "custom_reflect", "args": {"note": "check"}},
    ]
    trace_file = tmp_path / "all_formats.jsonl"
    trace_file.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report, _, html_text = run_audit([trace_file], redact=True, seed32=bytes(range(32)))
    assert report["version"] == "0.3.0"
    formats = report["trace_summary"]["formats_detected"]
    for expected_fmt in (
        "claude_tool_events",
        "claude_transcript",
        "antigravity_transcript",
        "openai_api",
        "anthropic_api",
        "otel_genai",
        "mcp_jsonrpc",
        "generic_jsonl",
    ):
        assert formats.get(expected_fmt) == 1, f"Missing format {expected_fmt}: {formats}"

    schemes = report["trace_summary"]["schemes_observed"]
    for expected_scheme in ("fs://", "shell://", "http://", "sql://", "trade://", "browser://", "mcp://", "generic://"):
        assert schemes.get(expected_scheme, 0) >= 1, f"Missing scheme {expected_scheme}: {schemes}"

    assert "http://" not in html_text
    assert "https://" not in html_text
    assert verify_artifact(report)["valid"] is True


def test_flagship_v03_artifacts_cross_language_and_zero_leak(tmp_path: Path) -> None:
    assert UNIVERSAL_BUNDLE.exists()
    assert MULTI_HARNESS_AUDIT.exists()
    assert LIVE_AUDIT_JSON.exists()
    assert DEMO_BUNDLE_JSON.exists()

    ulb = json.loads(UNIVERSAL_BUNDLE.read_text(encoding="utf-8"))
    assert ulb["schema_version"] == "mlock.vault_proof.v0.1"
    assert ulb["lossless_verified"] is True
    assert ulb["original_session_sha256"] == ulb["reconstructed_session_sha256"]
    assert ulb["compression_ratio"] > 2.0
    assert ulb["active_token_reduction_pct"] >= 80.0
    assert len(ulb["merkle_roots"]) == 3
    assert len(ulb["page_proofs"]) == ulb["total_pages_vaulted"]

    mha = json.loads(MULTI_HARNESS_AUDIT.read_text(encoding="utf-8"))
    assert mha["schema"] == "mlock.audit_report.v0.1"
    assert mha["trace_summary"]["formats_detected"]["claude_tool_events"] > 0
    assert mha["trace_summary"]["formats_detected"]["antigravity_transcript"] > 0
    assert len(mha["trace_summary"]["schemes_observed"]) >= 3

    import importlib.util

    bd_path = Path(__file__).resolve().parent / "test_benchmark_and_demo.py"
    spec = importlib.util.spec_from_file_location("test_benchmark_and_demo", bd_path)
    assert spec is not None and spec.loader is not None
    bd_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bd_mod)
    forbidden_re = bd_mod.FORBIDDEN_TOKEN_RE

    banned = (
        "/Users/",
        "dicoangelo",
        "sk-",
        "ghp_",
        "AIza",
        "\u2014",
        "\u2013",
    )
    for art in (UNIVERSAL_BUNDLE, MULTI_HARNESS_AUDIT):
        raw_text = art.read_text(encoding="utf-8")
        assert forbidden_re.search(raw_text) is None, f"Forbidden token in {art.name}"
        low = raw_text.lower()
        for token in banned:
            assert token.lower() not in low, f"Leaked {token!r} in {art.name}"

        assert subprocess.run(
            [sys.executable, "-m", "mlock", "verify", str(art)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        ).returncode == 0
        assert subprocess.run(
            ["node", "mlock/verify.mjs", str(art)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        ).returncode == 0

    # Tamper checks must exit 1 in both runtimes
    bad_ulb = json.loads(json.dumps(ulb))
    bad_ulb["total_raw_bytes"] += 1
    bad_ulb_path = tmp_path / "bad_ulb.json"
    bad_ulb_path.write_text(json.dumps(bad_ulb) + "\n", encoding="utf-8")

    bad_mha = json.loads(json.dumps(mha))
    bad_mha["trace_summary"]["events_kept"] += 1
    bad_mha_path = tmp_path / "bad_mha.json"
    bad_mha_path.write_text(json.dumps(bad_mha) + "\n", encoding="utf-8")

    for bad_path in (bad_ulb_path, bad_mha_path):
        assert subprocess.run(
            [sys.executable, "-m", "mlock", "verify", str(bad_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        ).returncode == 1
        assert subprocess.run(
            ["node", "mlock/verify.mjs", str(bad_path)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            check=False,
        ).returncode == 1
