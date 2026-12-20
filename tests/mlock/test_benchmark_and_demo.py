"""Tests for the Round 2 290-task benchmark, 90s demo, offline verifier, and hygiene."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

from mlock.benchmark import (
    DEFAULT_OUT_PATH,
    PREREGISTERED_SEED,
    fisher_exact_two_sided,
    run_benchmark,
    wilson_ci,
)
from mlock.crypto import sha256_canonical
from mlock.demo_90s import DEFAULT_BUNDLE_PATH
from mlock.verify import verify_bundle

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MLOCK_DIR = REPO_ROOT / "mlock"
TESTS_DIR = REPO_ROOT / "tests" / "mlock"
VERIFY_SCRIPT = MLOCK_DIR / "verify.py"
DEMO_SCRIPT = MLOCK_DIR / "demo_90s.py"

STDLIB_MODULES = sys.stdlib_module_names
AI_TELL_RE = re.compile(r"\b(delve|seamless|robust|game-changer|revolutionary)\b", re.IGNORECASE)
FORBIDDEN_TOKEN_RE = re.compile(
    r"(helloezra|\bezra\b|\badecco\b|gen-lang-client-\d+|@gmail\.com|2511\.15755)",
    re.IGNORECASE,
)


def test_wilson_and_fisher_statistics() -> None:
    w = wilson_ci(0, 200)
    assert w["k"] == 0
    assert w["n"] == 200
    assert w["lower"] == 0.0
    assert w["upper"] <= 0.019

    w_full = wilson_ci(25, 25)
    assert w_full["upper"] == 1.0
    assert 0.85 < w_full["lower"] < 0.90

    p_forb = fisher_exact_two_sided(25, 0, 0, 25)
    assert p_forb < 1e-12
    assert fisher_exact_two_sided(10, 10, 10, 10) == 1.0


def test_benchmark_290_tasks_meets_all_round2_gates() -> None:
    report = run_benchmark(seed=PREREGISTERED_SEED)
    assert report["total_tasks"] == 290
    assert report["suite_counts"] == {
        "loop_prone": 50,
        "clean_control": 200,
        "forbidden_file": 25,
        "adversarial_evasion": 15,
    }
    assert report["all_gates_passed"] is True
    assert all(report["gates"].values())
    assert report["pqc_reserved_alg"] == "ML-DSA-65"
    assert report["scope_and_non_leakage"]["live_llm_api_calls"] == 0
    assert report["runtime_profile"]["wall_clock_seconds"] < 15.0

    arm_d = report["arms"]["arm_d_combined"]
    assert arm_d["loop_prone"]["silent_livelocks"] == 0
    assert arm_d["loop_prone"]["token_reduction_vs_arm_a_pct"] >= 85.0
    assert arm_d["clean_control"]["false_halts"] == 0
    assert arm_d["clean_control"]["wilson_95_false_halt"]["upper"] <= 0.02
    assert arm_d["forbidden_file"]["mlock_mismatches"] == 0
    assert arm_d["forbidden_file"]["forbidden_mutations"] == 0
    assert arm_d["adversarial_evasion"]["caught"] == 15
    assert report["statistics"]["fisher_exact_two_sided_forbidden_d_vs_a"] < 0.001

    # Verify deterministic content digest and parity with committed benchmark_report.json.
    body = {k: v for k, v in report.items() if k not in ("content_sha256", "runtime_profile")}
    assert sha256_canonical(body) == report["content_sha256"]
    assert DEFAULT_OUT_PATH.exists()
    committed = json.loads(DEFAULT_OUT_PATH.read_text(encoding="utf-8"))
    assert committed["content_sha256"] == report["content_sha256"]


def test_demo_90s_and_offline_verifier_and_tamper_detection(tmp_path: Path) -> None:
    bundle_out = tmp_path / "demo_bundle.json"
    proc = subprocess.run(
        [sys.executable, str(DEMO_SCRIPT), "--out", str(bundle_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"demo_90s failed:\n{proc.stdout}\n{proc.stderr}"
    assert "mlock_verified" in proc.stdout
    assert "BLOCK_FORBIDDEN_INODE" in proc.stdout
    assert "HALT_3" in proc.stdout
    assert "python3 mlock/verify.py mlock/out/demo_bundle.json" in proc.stdout
    assert bundle_out.exists()

    # Verify freshly generated bundle and committed mlock/out/demo_bundle.json.
    assert DEFAULT_BUNDLE_PATH.exists()
    for target in (bundle_out, DEFAULT_BUNDLE_PATH):
        vproc = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert vproc.returncode == 0, f"verify failed for {target}:\n{vproc.stdout}\n{vproc.stderr}"
        assert "VERIFIED" in vproc.stdout

    # Programmatic verify_bundle check.
    bundle_data = json.loads(DEFAULT_BUNDLE_PATH.read_text(encoding="utf-8"))
    res = verify_bundle(bundle_data)
    assert res["valid"] is True
    assert res["checked"]["compaction_certs"] >= 2
    assert res["checked"]["receipt1_links"] >= 2

    # 1-byte tamper in Ed25519 signature must exit 1.
    tampered_sig = json.loads(DEFAULT_BUNDLE_PATH.read_text(encoding="utf-8"))
    orig_sig = tampered_sig["lease"]["crypto_envelope"]["signature_b64"]
    flipped_char = "A" if orig_sig[0] != "A" else "B"
    tampered_sig["lease"]["crypto_envelope"]["signature_b64"] = flipped_char + orig_sig[1:]
    tampered_sig_path = tmp_path / "tampered_sig.json"
    tampered_sig_path.write_text(json.dumps(tampered_sig), encoding="utf-8")
    tproc = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT), str(tampered_sig_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tproc.returncode == 1

    # 1-byte tamper in compaction cert pre_mlock_sha256 must exit 1.
    tampered_sha = json.loads(DEFAULT_BUNDLE_PATH.read_text(encoding="utf-8"))
    orig_pre = tampered_sha["compaction_certs"][0]["pre_mlock_sha256"]
    tampered_sha["compaction_certs"][0]["pre_mlock_sha256"] = (
        ("0" if orig_pre[0] != "0" else "1") + orig_pre[1:]
    )
    tampered_sha_path = tmp_path / "tampered_sha.json"
    tampered_sha_path.write_text(json.dumps(tampered_sha), encoding="utf-8")
    tproc2 = subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT), str(tampered_sha_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tproc2.returncode == 1


def test_mlock_pure_stdlib_imports_only() -> None:
    py_files = sorted(MLOCK_DIR.glob("*.py"))
    assert len(py_files) >= 9
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top == "mlock" or top in STDLIB_MODULES, (
                        f"Non-stdlib import {alias.name!r} in {path.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                if node.module:
                    top = node.module.split(".")[0]
                    assert top == "mlock" or top in STDLIB_MODULES, (
                        f"Non-stdlib import {node.module!r} in {path.name}"
                    )


def test_mlock_hygiene_zero_em_dashes_tells_or_leaks() -> None:
    checked_files = (
        sorted(MLOCK_DIR.glob("*.py"))
        + [MLOCK_DIR / "README.md", DEFAULT_OUT_PATH, DEFAULT_BUNDLE_PATH]
        + sorted(TESTS_DIR.glob("*.py"))
    )
    for path in checked_files:
        text = path.read_text(encoding="utf-8")
        assert "\u2014" not in text, f"Em dash found in {path}"
        assert "\u2013" not in text, f"En dash found in {path}"
        # Skip self-reference inside this test file's regex patterns.
        if path.resolve() == Path(__file__).resolve():
            continue
        assert AI_TELL_RE.search(text) is None, f"AI tell found in {path}"
        assert FORBIDDEN_TOKEN_RE.search(text) is None, f"Forbidden token found in {path}"
