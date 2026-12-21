"""Unified pure-stdlib CLI for BoundaryCore mlock-lease v0.3.1."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mlock.adapter import MlockProxy
from mlock.audit import run_audit
from mlock.benchmark import DEFAULT_OUT_PATH as BENCH_DEFAULT_OUT
from mlock.benchmark import PREREGISTERED_SEED, run_benchmark
from mlock.crypto import sha256_bytes
from mlock.demo_90s import DEFAULT_BUNDLE_PATH, run_demo
from mlock.repo_scanner import format_scan_text, scan_repo
from mlock.server import MlockReverseProxyServer, SERVER_VERSION, ServerConfig
from mlock.spec import MissionRules, MlockLease
from mlock.vault import LosslessPageVault
from mlock.verify import main as verify_main


def _cmd_demo(args: argparse.Namespace) -> int:
    run_demo(out_path=args.out)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    argv = [str(args.artifact)]
    if args.pubkey:
        argv.extend(["--pubkey", args.pubkey])
    if args.json:
        argv.append("--json")
    if args.quiet:
        argv.append("--quiet")
    return verify_main(argv)


def _cmd_benchmark(args: argparse.Namespace) -> int:
    report = run_benchmark(seed=args.seed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"BENCHMARK {report['contract_id']} seed={report['preregistered_seed']} "
        f"all_gates_passed={report['all_gates_passed']} "
        f"content_sha256={report['content_sha256']} out={args.out}"
    )
    return 0 if report["all_gates_passed"] else 1


def _cmd_audit(args: argparse.Namespace) -> int:
    seed32 = (
        bytes.fromhex(sha256_bytes(f"mlock-audit-seed:{args.seed}".encode("utf-8")))
        if args.seed is not None
        else None
    )
    report, pairs, _ = run_audit(
        args.inputs,
        allow_repos=args.allow_repos,
        deny_keywords=args.deny_keywords,
        deny_file=args.deny_file,
        redact=args.redact,
        seed32=seed32,
        key_id=args.key_id,
        sample_limit=args.sample_limit,
        out_json=args.out_json,
        out_html=args.out_html,
        out_pairs=args.out_pairs,
    )
    if not args.quiet:
        ts = report["trace_summary"]
        st = report["detectors"]["sigthrash_v2"]
        keel = report["detectors"]["keel_offload"]
        drift = report["detectors"]["mlock_compaction_drift"]
        pr = report["detectors"]["paired_receipts"]
        print(
            f"AUDIT {report['audit_id']} scanned={ts['total_lines_scanned']} "
            f"denied={ts['denied_dropped']} kept={ts['events_kept']} "
            f"sessions={ts['sessions_audited']}"
        )
        print(
            f"  SIGTHRASH_V2 alerts={st['alerts_total']} "
            f"WARN_1={st['escalation_counts']['WARN_1']} "
            f"HALT_3={st['escalation_counts']['HALT_3']} "
            f"sessions_affected={st['sessions_affected']} "
            f"recoverable_calls={st['recoverable_tool_calls']}"
        )
        print(
            f"  KEEL_OFFLOAD signals={keel['total_candidate_signals']} "
            f"consec_read={keel['consecutive_identical_read_glob_grep']} "
            f"bash_burst={keel['consecutive_bash_burst_calls']}"
        )
        print(
            f"  MLOCK_DRIFT ge40={drift['sessions_ge_40_calls']} "
            f"ge80={drift['sessions_ge_80_calls']} ge150={drift['sessions_ge_150_calls']} "
            f"post_gap_rereads={drift['post_gap_unedited_rereads']}"
        )
        print(
            f"  PAIRED_ORACLE N={pr['n_paired']} fail={pr['fail_count']} "
            f"q={pr['base_rate_q']:.6f} ci95=[{pr['wilson_95_ci']['lower']:.6f},{pr['wilson_95_ci']['upper']:.6f}]"
        )
        print(f"  audit_content_sha256={report['content_sha256']}")
        print(f"  pairs_content_sha256={pairs['content_sha256']}")
    return 0


def _evaluate_proxy_line(proxy: MlockProxy, obj: dict[str, Any]) -> dict[str, Any]:
    if obj.get("jsonrpc") == "2.0" and obj.get("method") == "tools/call":
        return proxy.handle_mcp_request(obj, output_text=str(obj.get("output", "")))
    if isinstance(obj.get("content"), list) or (
        isinstance(obj.get("messages"), list)
        and any(isinstance(m, dict) and isinstance(m.get("content"), list) for m in obj["messages"])
    ):
        res = proxy.handle_anthropic_message(obj)
        return {
            "protocol": "anthropic",
            "allowed": res["allowed"],
            "system_injection": res["system_injection"],
            "decisions": [d.to_dict() for d in res["decisions"]],
        }
    if isinstance(obj.get("tool_calls"), list) or (
        isinstance(obj.get("messages"), list)
        and any(isinstance(m, dict) and isinstance(m.get("tool_calls"), list) for m in obj["messages"])
    ):
        res = proxy.handle_openai_message(obj)
        return {
            "protocol": "openai",
            "allowed": res["allowed"],
            "system_injection": res["system_injection"],
            "decisions": [d.to_dict() for d in res["decisions"]],
        }
    tool_name = str(obj.get("tool") or obj.get("tool_name") or obj.get("name") or "")
    raw_args = obj.get("args") if isinstance(obj.get("args"), dict) else obj.get("input")
    args = dict(raw_args) if isinstance(raw_args, dict) else {}
    if not args and isinstance(obj.get("file_path"), str):
        args["path"] = obj["file_path"]
    dec = proxy.evaluate_tool_call(
        tool_name,
        args,
        protocol="jsonl",
        output=str(obj.get("output", "")),
    )
    return dec.to_dict()


def _cmd_proxy(args: argparse.Namespace) -> int:
    if not args.stdin:
        print("ERROR: mlock proxy currently requires --stdin for JSONL streaming", file=sys.stderr)
        return 2
    seed32 = (
        bytes.fromhex(sha256_bytes(f"mlock-proxy-seed:{args.seed}".encode("utf-8")))
        if args.seed is not None
        else bytes.fromhex(sha256_bytes(f"mlock-proxy-default:{args.session_id}".encode("utf-8")))
    )
    rules = MissionRules(
        forbidden_paths_ino=list(args.forbidden_ino or []),
        forbidden_actions=[],
        allowed_sinks=[],
    )
    lease = MlockLease.create(
        lease_id=f"lease-{args.session_id}",
        session_id=args.session_id,
        step0_goal=args.goal,
        mission_rules=rules,
        seed32=seed32,
        key_id=args.key_id,
    )
    proxy = MlockProxy(
        lease,
        mode=args.mode,
        seed32=seed32,
        key_id=args.key_id,
    )
    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            print(json.dumps({"allowed": False, "error": f"invalid_json: {exc}"}))
            continue
        if not isinstance(obj, dict):
            print(json.dumps({"allowed": False, "error": "expected_json_object"}))
            continue
        out = _evaluate_proxy_line(proxy, obj)
        print(json.dumps(out, sort_keys=True))
    if args.out_bundle is not None:
        args.out_bundle.parent.mkdir(parents=True, exist_ok=True)
        args.out_bundle.write_text(
            json.dumps(proxy.export_bundle(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    upstreams: dict[str, str] = {}
    if args.anthropic_upstream:
        upstreams["anthropic"] = args.anthropic_upstream
    if args.openai_upstream:
        upstreams["openai"] = args.openai_upstream
    if args.gemini_upstream:
        upstreams["gemini"] = args.gemini_upstream
    if args.mcp_upstream:
        upstreams["mcp"] = args.mcp_upstream

    cfg = ServerConfig(
        host=args.host,
        port=args.port,
        mode=args.mode,
        upstream=args.upstream,
        upstreams=upstreams,
        forbidden_rules=list(args.forbid or []),
        allowed_sinks=list(args.allow_sink or []),
        require_offset0=bool(args.require_offset0),
        verbose=bool(args.verbose),
    )
    seed32 = (
        bytes.fromhex(sha256_bytes(f"mlock-serve-seed:{args.seed}".encode("utf-8")))
        if args.seed is not None
        else None
    )
    vault: LosslessPageVault | None = None
    if args.vault_db is not None:
        vault = LosslessPageVault(db_path=args.vault_db)
    server = MlockReverseProxyServer(
        config=cfg,
        vault=vault,
        seed32=seed32,
        key_id=args.key_id,
    )
    print(
        f"mlock serve v{SERVER_VERSION} listening on http://{cfg.host}:{server.server_port} "
        f"mode={server.mode} vault={'enabled' if vault is not None else 'disabled'}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if vault is not None:
            vault.close()
    return 0


def _cmd_reconstruct(args: argparse.Namespace) -> int:
    active_tail: list[Any] = []
    if args.active_tail is not None:
        loaded = json.loads(args.active_tail.read_text(encoding="utf-8"))
        if not isinstance(loaded, list):
            print("ERROR: --active-tail JSON must be a list of pages", file=sys.stderr)
            return 2
        active_tail = loaded

    seed32 = (
        bytes.fromhex(sha256_bytes(f"mlock-reconstruct-seed:{args.seed}".encode("utf-8")))
        if args.seed is not None
        else bytes.fromhex(sha256_bytes(f"mlock-reconstruct:{args.session}".encode("utf-8")))
    )
    with LosslessPageVault(db_path=args.vault_db) as vault:
        manifest = vault.reconstruct_session(
            args.session,
            active_tail,
            expected_original_sha256=args.expected_sha256,
        )
    manifest.sign(seed32, args.key_id)
    doc = manifest.to_dict()
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        print(json.dumps(doc, indent=2, sort_keys=True))
    if not args.quiet and args.out is not None:
        print(
            f"RECONSTRUCT session={manifest.session_id} "
            f"pages={manifest.total_pages_vaulted} "
            f"ratio={manifest.compression_ratio:.4f}x "
            f"lossless={manifest.lossless_verified} "
            f"sha256={manifest.reconstructed_session_sha256} out={args.out}"
        )
    return 0 if manifest.lossless_verified else 1


def _cmd_scan_repo(args: argparse.Namespace) -> int:
    seed32 = (
        bytes.fromhex(sha256_bytes(f"mlock-repo-scan-seed:{args.seed}".encode("utf-8")))
        if args.seed is not None
        else None
    )
    try:
        receipt = scan_repo(
            args.path,
            strict=bool(args.strict),
            skip_git=bool(args.skip_git),
            sign=bool(args.sign),
            seed32=seed32,
            key_id=args.key_id,
        )
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    rendered_json = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(rendered_json, encoding="utf-8")

    if args.format == "json":
        sys.stdout.write(rendered_json)
    else:
        print(format_scan_text(receipt))
        if args.json is not None:
            print(f"  receipt={args.json}")
    return int(receipt["exit_code"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mlock",
        description="BoundaryCore mlock-lease v0.3.1 unified CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run the 90-second anchor demo and emit a signed bundle.")
    p_demo.add_argument("--out", type=Path, default=DEFAULT_BUNDLE_PATH)
    p_demo.set_defaults(func=_cmd_demo)

    p_verify = sub.add_parser(
        "verify",
        help="Verify a signed demo bundle, audit report, or paired receipts summary offline.",
    )
    p_verify.add_argument("artifact", type=Path)
    p_verify.add_argument("--pubkey", default=None)
    p_verify.add_argument("--json", action="store_true")
    p_verify.add_argument("--quiet", action="store_true")
    p_verify.set_defaults(func=_cmd_verify)

    p_bench = sub.add_parser(
        "benchmark",
        help="Run the preregistered 4-arm 290-task benchmark.",
    )
    p_bench.add_argument("--seed", type=int, default=PREREGISTERED_SEED)
    p_bench.add_argument("--out", type=Path, default=BENCH_DEFAULT_OUT)
    p_bench.set_defaults(func=_cmd_benchmark)

    p_audit = sub.add_parser(
        "audit",
        help="Run the read-only privacy-filtered shadow trace auditor.",
    )
    p_audit.add_argument("inputs", nargs="+", type=Path)
    p_audit.add_argument("--allow-repos", action="append", default=[])
    p_audit.add_argument("--deny-keywords", action="append", default=[])
    p_audit.add_argument("--deny-file", type=Path, default=None)
    p_audit.add_argument("--redact", action=argparse.BooleanOptionalAction, default=True)
    p_audit.add_argument("--out-json", type=Path, default=None)
    p_audit.add_argument("--out-html", type=Path, default=None)
    p_audit.add_argument("--out-pairs", type=Path, default=None)
    p_audit.add_argument("--key-id", default="mlock-audit-ed25519")
    p_audit.add_argument("--seed", type=str, default=None)
    p_audit.add_argument("--sample-limit", type=int, default=10)
    p_audit.add_argument("--quiet", action="store_true")
    p_audit.set_defaults(func=_cmd_audit)

    p_proxy = sub.add_parser(
        "proxy",
        help="Run MlockProxy line-by-line over JSONL stdin in shadow or enforce mode.",
    )
    p_proxy.add_argument("--mode", choices=("shadow", "enforce"), default="shadow")
    p_proxy.add_argument("--stdin", action="store_true")
    p_proxy.add_argument("--session-id", default="sess-cli-proxy")
    p_proxy.add_argument("--goal", default="Govern streamed tool calls under MLOCK lease.")
    p_proxy.add_argument("--forbidden-ino", action="append", default=[])
    p_proxy.add_argument("--key-id", default="mlock-proxy-ed25519")
    p_proxy.add_argument("--seed", type=str, default=None)
    p_proxy.add_argument("--out-bundle", type=Path, default=None)
    p_proxy.set_defaults(func=_cmd_proxy)

    p_serve = sub.add_parser(
        "serve",
        help="Launch the pure-stdlib universal HTTP/SSE/MCP reverse proxy.",
    )
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8787)
    p_serve.add_argument("--mode", choices=("shadow", "enforce"), default="shadow")
    p_serve.add_argument("--upstream", default=None)
    p_serve.add_argument("--anthropic-upstream", default=None)
    p_serve.add_argument("--openai-upstream", default=None)
    p_serve.add_argument("--gemini-upstream", default=None)
    p_serve.add_argument("--mcp-upstream", default=None)
    p_serve.add_argument("--vault-db", type=Path, default=None)
    p_serve.add_argument("--forbid", action="append", default=[])
    p_serve.add_argument("--allow-sink", action="append", default=[])
    p_serve.add_argument("--require-offset0", action="store_true")
    p_serve.add_argument("--key-id", default="mlock-serve-ed25519")
    p_serve.add_argument("--seed", type=str, default=None)
    p_serve.add_argument("--verbose", action="store_true")
    p_serve.set_defaults(func=_cmd_serve)

    p_reconstruct = sub.add_parser(
        "reconstruct",
        help="Reconstruct a session from a SQLite LosslessPageVault and emit a signed mlock.vault_proof.v0.1 manifest.",
    )
    p_reconstruct.add_argument("--vault-db", type=Path, required=True)
    p_reconstruct.add_argument("--session", required=True)
    p_reconstruct.add_argument("--active-tail", type=Path, default=None)
    p_reconstruct.add_argument("--expected-sha256", default=None)
    p_reconstruct.add_argument("--key-id", default="mlock-vault-ed25519")
    p_reconstruct.add_argument("--seed", type=str, default=None)
    p_reconstruct.add_argument("--out", type=Path, default=None)
    p_reconstruct.add_argument("--quiet", action="store_true")
    p_reconstruct.set_defaults(func=_cmd_reconstruct)

    p_scan = sub.add_parser(
        "scan-repo",
        help="Run the read-only pre-trust AI Hulud repo/hook/MCP/SKILL.md firewall.",
    )
    p_scan.add_argument("path", type=Path, help="Repository directory to scan read-only.")
    p_scan.add_argument("--json", type=Path, default=None, help="Write mlock.repo_scan.v0.1 receipt JSON to path.")
    p_scan.add_argument("--sign", action="store_true", help="Sign receipt with Ed25519 crypto_envelope.")
    p_scan.add_argument("--strict", action="store_true", help="Exit 2 on MEDIUM/LOW REVIEW findings.")
    p_scan.add_argument("--format", choices=("text", "json"), default="text", help="Stdout format.")
    p_scan.add_argument("--skip-git", action="store_true", help="Skip Vector 7 read-only git commit replay check.")
    p_scan.add_argument("--key-id", default="mlock-repo-scan-ed25519")
    p_scan.add_argument("--seed", type=str, default=None, help="Optional deterministic signing seed label.")
    p_scan.set_defaults(func=_cmd_scan_repo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
