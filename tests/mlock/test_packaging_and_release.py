"""Packaging, VPC sidecar, npm verifier, and SHA256SUMS release tests for mlock-lease v0.3.0."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import mlock

REPO_ROOT = Path(__file__).resolve().parents[2]
MLOCK_DIR = REPO_ROOT / "mlock"
NPM_DIR = MLOCK_DIR / "npm"
OUT_DIR = MLOCK_DIR / "out"
DOCKERFILE = MLOCK_DIR / "Dockerfile"
COMPOSE_FILE = MLOCK_DIR / "docker-compose.yml"
VERIFY_MJS = MLOCK_DIR / "verify.mjs"
NPM_VERIFY_MJS = NPM_DIR / "verify.mjs"
NPM_PACKAGE_JSON = NPM_DIR / "package.json"
NPM_README = NPM_DIR / "README.md"
SHA256SUMS = OUT_DIR / "SHA256SUMS"

PINNED_ARTIFACTS = (
    "benchmark_report.json",
    "demo_bundle.json",
    "live_audit_report.html",
    "live_audit_report.json",
    "multi_harness_audit.json",
    "paired_receipts_summary.json",
    "repo_scan_demo_receipt.json",
    "universal_lossless_bundle.json",
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_dockerfile_hardened_zero_bloat() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in text
    assert "10001" in text
    assert re.search(r"^USER\s+10001(?::10001)?$", text, flags=re.MULTILINE)
    assert "curl" not in text.lower()
    assert "apt-get" not in text.lower()
    assert "COPY pyproject.toml LICENSE ./" in text
    assert "COPY mlock ./mlock" in text
    assert "pip install --no-cache-dir --no-deps ." in text
    assert "EXPOSE 8787" in text
    assert "HEALTHCHECK" in text
    assert "urllib.request.urlopen('http://127.0.0.1:8787/_mlock/health'" in text
    assert 'ENTRYPOINT ["mlock"]' in text
    assert 'CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--mode", "shadow", "--vault-db", "/data/vault.db"]' in text


def test_docker_compose_hardened_sidecar() -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "ANTHROPIC_BASE_URL" in text
    assert "OPENAI_BASE_URL" in text

    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(text)
    svc = data["services"]["mlock-sidecar"]

    assert svc["read_only"] is True
    assert "/tmp" in svc["tmpfs"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert "ALL" in svc["cap_drop"]
    assert "mlock_vault_data:/data" in svc["volumes"]
    assert "mlock_vault_data" in data["volumes"]

    env = svc["environment"]
    assert "MLOCK_PORT" in env
    assert "MLOCK_MODE" in env
    assert "MLOCK_UPSTREAM" in env

    cmd = svc["command"]
    assert "serve" in cmd
    assert "/data/vault.db" in cmd


def test_npm_package_metadata_and_byte_identical_verifier() -> None:
    pkg = json.loads(NPM_PACKAGE_JSON.read_text(encoding="utf-8"))
    assert pkg["name"] == "@metaventions/mlock-verify"
    assert pkg["version"] == mlock.__version__
    assert pkg["type"] == "module"
    assert pkg["license"] == "MIT"
    assert pkg["dependencies"] == {}
    assert pkg["engines"] == {"node": ">=20.0.0"}
    assert pkg["bin"] == {"mlock-verify": "./verify.mjs"}
    assert pkg["exports"] == {".": "./verify.mjs"}
    assert pkg["files"] == ["verify.mjs", "README.md"]

    root_bytes = VERIFY_MJS.read_bytes()
    npm_bytes = NPM_VERIFY_MJS.read_bytes()
    assert root_bytes == npm_bytes
    assert root_bytes.startswith(b"#!/usr/bin/env node\n")
    assert os.access(VERIFY_MJS, os.X_OK)
    assert os.access(NPM_VERIFY_MJS, os.X_OK)


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime required")
def test_npm_verifier_cli_and_tamper_detection(tmp_path: Path) -> None:
    bundle = OUT_DIR / "universal_lossless_bundle.json"

    r_ok = subprocess.run(
        ["node", str(NPM_VERIFY_MJS), str(bundle)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert "VERIFIED vault_proof" in r_ok.stdout

    # Direct execution via #!/usr/bin/env node shebang.
    r_exec = subprocess.run(
        [str(NPM_VERIFY_MJS), str(bundle), "--quiet"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_exec.returncode == 0, r_exec.stdout + r_exec.stderr

    # 1-byte tamper must fail closed with exit 1.
    obj = json.loads(bundle.read_text(encoding="utf-8"))
    obj["merkle_roots"][0] = ("0" if obj["merkle_roots"][0][0] != "0" else "1") + obj["merkle_roots"][0][1:]
    tampered = tmp_path / "tampered_bundle.json"
    tampered.write_text(json.dumps(obj), encoding="utf-8")

    r_bad = subprocess.run(
        ["node", str(NPM_VERIFY_MJS), str(tampered)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_bad.returncode == 1
    assert "FAIL" in r_bad.stdout


def test_sha256sums_covers_all_eight_artifacts() -> None:
    lines = [line.strip() for line in SHA256SUMS.read_text(encoding="utf-8").splitlines() if line.strip()]
    seen: dict[str, str] = {}
    for line in lines:
        match = re.fullmatch(r"([0-9a-f]{64})  ([^\s/]+)", line)
        assert match is not None, f"Invalid SHA256SUMS line: {line!r}"
        digest, name = match.groups()
        assert name not in seen, f"Duplicate entry in SHA256SUMS: {name}"
        seen[name] = digest

    assert tuple(sorted(seen.keys())) == PINNED_ARTIFACTS
    for name in PINNED_ARTIFACTS:
        actual = _sha256_file(OUT_DIR / name)
        assert seen[name] == actual, f"SHA-256 mismatch for {name}: expected {seen[name]}, got {actual}"


def test_zero_em_dashes_in_release_files() -> None:
    targets = (
        DOCKERFILE,
        COMPOSE_FILE,
        NPM_PACKAGE_JSON,
        NPM_README,
        NPM_VERIFY_MJS,
        VERIFY_MJS,
        MLOCK_DIR / "README.md",
        SHA256SUMS,
        Path(__file__),
    )
    for path in targets:
        assert "\u2014" not in path.read_text(encoding="utf-8"), f"em dash found in {path}"
