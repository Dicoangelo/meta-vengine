"""Pytest verification suite and offline benchmark checks for kernel/confidence_gate.py."""

from __future__ import annotations

import ast
import json
import math
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
KERNEL_DIR = ROOT_DIR / "kernel"
for path_str in (str(ROOT_DIR), str(KERNEL_DIR)):
    if path_str not in sys.path:
        sys.path.insert(0, path_str)

from kernel.confidence_gate import (  # noqa: E402
    ConfidenceGateConfig,
    ConfidenceGatedCascade,
    DraftTelemetry,
    StructuralAntibodyLedger,
    benjamini_hochberg_qvalues,
    bernoulli_kl,
    binomial_upper_tail_pvalue,
    logit,
    make_structural_epitope,
    run_cgdis_replay_benchmark,
    sigmoid,
)
from kernel.hsrgs import PressureField  # noqa: E402


def test_pure_stdlib_imports_only() -> None:
    """kernel/confidence_gate.py must remain 100% pure Python stdlib (+ local vector_policy)."""
    src_path = KERNEL_DIR / "confidence_gate.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    allowed_local = {"kernel", "vector_policy"}
    stdlib_names = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in stdlib_names or root in allowed_local, f"Disallowed import: {root}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root in stdlib_names or root in allowed_local, f"Disallowed import: {root}"


def test_confident_fast_accept_and_hard_escalation_triggers() -> None:
    cfg = ConfidenceGateConfig(initial_tau=0.45, risk_cap=0.72)
    cascade = ConfidenceGatedCascade(cfg)

    # 1. Confident fast draft accepted on Stage 1
    confident = DraftTelemetry(
        token_entropy=0.12,
        top1_top2_margin=0.90,
        self_consistency_agreement=0.95,
        verifier_check_pass=True,
        premortem_risk_score=0.10,
        latency_ms=32.0,
        cost_usd=0.0003,
        task_id="t-confident",
        domain="code_synthesis",
    )
    rec = cascade.evaluate(confident)
    assert rec.escalated is False
    assert rec.route_decision == "fast_accept"
    assert rec.selected_model == cfg.fast_model
    assert rec.escalation_reason == "accepted_fast_confident"
    assert rec.estimated_cost_saved_pct > 90.0
    assert rec.energy_ratio < 0.2
    assert rec.kl_interference == 0.0
    # Receipt is cleanly JSON-serializable
    encoded = json.dumps(rec.to_dict())
    assert "accepted_fast_confident" in encoded

    # 2. High live uncertainty escalates with u > tau
    uncertain = DraftTelemetry(
        token_entropy=1.80,
        top1_top2_margin=0.15,
        self_consistency_agreement=0.25,
        verifier_check_pass=True,
        premortem_risk_score=0.40,
        latency_ms=41.0,
        cost_usd=0.0003,
        task_id="t-uncertain",
    )
    rec_u = cascade.evaluate(uncertain)
    assert rec_u.escalated is True
    assert rec_u.route_decision == "escalate_frontier"
    assert rec_u.selected_model == cfg.frontier_model
    assert rec_u.uncertainty_score > rec_u.tau_threshold
    assert "uncertainty_above_tau" in rec_u.escalation_reason
    # Two-measurement CG-DIS model charges fast + frontier on escalation
    assert math.isclose(rec_u.actual_cost_usd, cfg.fast_cost_usd + cfg.frontier_cost_usd, rel_tol=1e-5)
    assert math.isclose(rec_u.actual_energy_j, cfg.fast_energy_j + cfg.frontier_energy_j, rel_tol=1e-5)

    # 3. Verifier failure forces escalation even on ultra-calm draft telemetry
    verifier_fail = DraftTelemetry(
        token_entropy=0.05,
        top1_top2_margin=0.95,
        self_consistency_agreement=1.0,
        verifier_check_pass=False,
        premortem_risk_score=0.05,
        latency_ms=28.0,
        cost_usd=0.0003,
    )
    rec_v = cascade.evaluate(verifier_fail)
    assert rec_v.escalated is True
    assert "verifier_failed" in rec_v.escalation_reason

    # 4. PreMortem risk cap forces escalation even on calm draft telemetry
    premortem_high = DraftTelemetry(
        token_entropy=0.10,
        top1_top2_margin=0.92,
        self_consistency_agreement=0.95,
        verifier_check_pass=True,
        premortem_risk_score=0.85,
        latency_ms=30.0,
        cost_usd=0.0003,
    )
    rec_pm = cascade.evaluate(premortem_high)
    assert rec_pm.escalated is True
    assert "premortem_risk_exceeded" in rec_pm.escalation_reason


def test_darwin_thymus_exact_zero_kl_and_immune_log_odds_equation() -> None:
    """Verify exact D_KL = 0 on unseen epitopes and exact S_immune(x) math on matched epitopes."""
    cfg = ConfidenceGateConfig(initial_tau=0.45, immune_lambda=0.90)
    cascade = ConfidenceGatedCascade(cfg)

    trap_epitope = make_structural_epitope("code_synthesis", "regex_ast", "nested_group", "off_by_one")
    unseen_epitope = make_structural_epitope("code_synthesis", "json_parse", "flat_obj", "none")

    # Populate repeating failures on trap_epitope until BH-FDR activates the antibody
    for _ in range(5):
        cascade.antibody_ledger.record_outcome(trap_epitope, fast_correct=False)

    matched = cascade.antibody_ledger.match(trap_epitope)
    assert len(matched) == 1
    ab = matched[0]
    assert ab.active is True
    assert ab.q_value <= cfg.fdr_activate_alpha

    # Unseen task must experience IDENTICALLY ZERO KL interference
    unseen_draft = DraftTelemetry(
        token_entropy=0.35,
        top1_top2_margin=0.68,
        self_consistency_agreement=0.75,
        verifier_check_pass=True,
        premortem_risk_score=0.30,
        latency_ms=35.0,
        cost_usd=0.0003,
        structural_epitope=unseen_epitope,
        domain="code_synthesis",
    )
    rec_unseen = cascade.evaluate(unseen_draft, allow_canary=False)
    assert rec_unseen.matched_epitope is None
    assert rec_unseen.antibody_penalty == 0.0
    assert rec_unseen.kl_interference == 0.0
    assert rec_unseen.immune_log_odds == rec_unseen.clean_log_odds
    assert rec_unseen.uncertainty_score == rec_unseen.clean_uncertainty
    assert rec_unseen.escalated is False

    # Same calm draft telemetry on the matched failing structural epitope:
    # verify S_immune(x) = logit(p_clean) - lambda * (1 - q_i) * logit(p_anti)
    trap_draft = DraftTelemetry(
        token_entropy=0.35,
        top1_top2_margin=0.68,
        self_consistency_agreement=0.75,
        verifier_check_pass=True,
        premortem_risk_score=0.30,
        latency_ms=35.0,
        cost_usd=0.0003,
        structural_epitope=trap_epitope,
        domain="code_synthesis",
    )
    rec_trap = cascade.evaluate(trap_draft, allow_canary=False)
    u_clean = cascade.compute_clean_uncertainty(trap_draft)
    p_clean = 1.0 - u_clean
    p_anti = max(ab.posterior_failure_prob, trap_draft.premortem_risk_score)
    expected_s_immune = logit(p_clean) - cfg.immune_lambda * (1.0 - ab.q_value) * logit(p_anti)
    expected_u = 1.0 - sigmoid(expected_s_immune)

    assert rec_trap.matched_epitope == trap_epitope
    assert math.isclose(rec_trap.immune_log_odds, expected_s_immune, abs_tol=1e-5)
    assert math.isclose(rec_trap.uncertainty_score, expected_u, abs_tol=1e-5)
    assert rec_trap.kl_interference > 0.0
    assert rec_trap.escalated is True
    assert rec_trap.escalation_reason == "antibody_repulsion_above_tau"


def test_autoimmune_freeze_protection_canary_probe_and_retirement() -> None:
    """Rolling BH-FDR + 5% exploratory canary probe must auto-retire healed antibodies."""
    cfg = ConfidenceGateConfig(
        initial_tau=0.45,
        immune_lambda=1.10,
        canary_probe_rate=0.05,
        antibody_window=12,
        seed=7,
    )
    cascade = ConfidenceGatedCascade(cfg)
    epitope = make_structural_epitope("tool_orchestration", "sql_gen", "join_v2", "alias_bug")

    # Phase 1: epitope fails consistently -> antibody activates
    for _ in range(5):
        cascade.antibody_ledger.record_outcome(epitope, fast_correct=False)
    assert cascade.antibody_ledger.active_count == 1
    assert cascade.antibody_ledger.retired_count == 0

    # Phase 2: upstream API/model heals (fast drafts now pass cleanly).
    # Simulate 250 calm requests; 5% canary probes observe passes and retire the stale antibody.
    calm_healed = DraftTelemetry(
        token_entropy=0.25,
        top1_top2_margin=0.76,
        self_consistency_agreement=0.84,
        verifier_check_pass=None,
        premortem_risk_score=0.22,
        latency_ms=33.0,
        cost_usd=0.0003,
        structural_epitope=epitope,
        domain="tool_orchestration",
    )
    canary_hits = 0
    for _ in range(250):
        rec = cascade.evaluate(calm_healed, allow_canary=True)
        if rec.canary_probed:
            canary_hits += 1
            assert rec.escalation_reason == "accepted_canary_probe"
            cascade.update_calibration(calm_healed, fast_correct=True, receipt=rec)
        elif not rec.escalated:
            # Once retired, normal fast accepts also continue flowing cleanly
            cascade.update_calibration(calm_healed, fast_correct=True, receipt=rec)

    assert canary_hits >= 1
    assert cascade.antibody_ledger.active_count == 0
    assert cascade.antibody_ledger.retired_count == 1
    assert cascade.antibody_ledger.records[epitope].retire_count >= 1
    # After retirement, unseen-like zero interference is restored
    post_rec = cascade.evaluate(calm_healed, allow_canary=False)
    assert post_rec.escalated is False
    assert post_rec.kl_interference == 0.0


def test_bh_fdr_and_statistical_primitives() -> None:
    qvals = benjamini_hochberg_qvalues([0.001, 0.04, 0.03, 0.50])
    assert qvals[0] <= qvals[2] <= qvals[1] <= qvals[3]
    assert qvals[0] == 0.004
    assert qvals[3] == 0.5
    assert bernoulli_kl(0.8, 0.8) == 0.0
    assert bernoulli_kl(0.2, 0.8) > 0.0
    # 5/5 failures under p0=0.18 has exact p = 0.18**5
    assert math.isclose(binomial_upper_tail_pvalue(5, 5, 0.18), 0.18**5, rel_tol=1e-6)
    ledger = StructuralAntibodyLedger(null_failure_rate=0.18)
    assert ledger.match(None) == []


def test_split_conformal_calibration_and_hysteresis() -> None:
    cfg = ConfidenceGateConfig(
        target_parity=0.98,
        initial_tau=0.60,
        min_calibration_samples=20,
        hysteresis_band=0.02,
    )
    cascade = ConfidenceGatedCascade(cfg)

    # 95 confident correct drafts + 5 failures around u ~ 0.42
    observations: list[tuple[DraftTelemetry, bool]] = []
    for i in range(95):
        observations.append(
            (
                DraftTelemetry(
                    token_entropy=0.18,
                    top1_top2_margin=0.84,
                    self_consistency_agreement=0.90,
                    verifier_check_pass=True,
                    premortem_risk_score=0.15,
                    task_id=f"ok-{i}",
                ),
                True,
            )
        )
    for i in range(5):
        observations.append(
            (
                DraftTelemetry(
                    token_entropy=0.75 + 0.05 * i,
                    top1_top2_margin=0.45,
                    self_consistency_agreement=0.55,
                    verifier_check_pass=True,
                    premortem_risk_score=0.40,
                    task_id=f"fail-{i}",
                ),
                False,
            )
        )

    calibrated_tau = cascade.calibrate_offline(observations)
    # Conformal budget allows at most floor(0.02 * 101) = 2 uncaught failures
    uncaught_misses = sum(
        1
        for tel, ok in observations
        if (not ok and cascade.compute_clean_uncertainty(tel) <= calibrated_tau)
    )
    assert uncaught_misses <= 2
    assert cfg.tau_min <= calibrated_tau < 0.60


def test_vector_policy_pareto_opt_in_integration() -> None:
    """ConfidenceGatedCascade upgrades VectorPolicy Pareto routing without touching vector_policy.py."""
    pressures = {
        "flash": PressureField(0.08, 0.48, 0.15, 0.294),
        "sonnet": PressureField(0.48, 0.16, 0.45, 0.314),
        "opus": PressureField(0.92, 0.04, 0.88, 0.472),
        # Strictly dominated by sonnet on all 3 axes -> must be pruned on BOTH stages
        "bloated-mid": PressureField(0.78, 0.32, 0.72, 0.538),
    }
    models = list(pressures.keys())
    cascade = ConfidenceGatedCascade(ConfidenceGateConfig(initial_tau=0.45))

    confident = DraftTelemetry(
        token_entropy=0.15,
        top1_top2_margin=0.88,
        self_consistency_agreement=0.92,
        verifier_check_pass=True,
        premortem_risk_score=0.12,
    )
    rec_fast, fast_dec, frontier_dec = cascade.route_with_vector_policy(
        pressures, models, confident
    )
    assert fast_dec.selected_model == "flash"
    assert frontier_dec.selected_model == "opus"
    assert "bloated-mid" in fast_dec.dominated_pruned
    assert "bloated-mid" in frontier_dec.dominated_pruned
    assert rec_fast.escalated is False
    assert rec_fast.selected_model == "flash"

    # Uncertain draft escalates to Pareto frontier model ("opus")
    uncertain = DraftTelemetry(
        token_entropy=1.70,
        top1_top2_margin=0.12,
        self_consistency_agreement=0.30,
        verifier_check_pass=False,
        premortem_risk_score=0.60,
    )
    rec_esc, _, _ = cascade.route_with_vector_policy(pressures, models, uncertain)
    assert rec_esc.escalated is True
    assert rec_esc.selected_model == "opus"


def test_cgdis_500_task_replay_benchmark_deterministic_and_verified() -> None:
    """Deterministic 500-task CG-DIS replay reproduces all empirical claims cleanly."""
    report_a = run_cgdis_replay_benchmark(seed=42, n_tasks=500)
    report_b = run_cgdis_replay_benchmark(seed=42, n_tasks=500)
    assert report_a.to_dict() == report_b.to_dict()

    af = report_a.get_policy("always_frontier")
    rand = report_a.get_policy("random_50_50")
    prompt = report_a.get_policy("static_prompt_only")
    cg = report_a.get_policy("confidence_gated_cascade")

    # Always-Frontier reference
    assert af.frontier_parity_pct == 100.0
    assert af.cost_ratio == 1.0
    assert af.energy_ratio == 1.0

    # CG-DIS core claim: prompt surface features barely beat random (<1 pt lift)
    assert abs(report_a.prompt_failure_corr) < 0.15
    assert prompt.lift_vs_random_pts < 0.6

    # ConfidenceGatedCascade preserves >=98% frontier parity at 3.0x-4.6x lower cost & energy
    assert 98.0 <= cg.frontier_parity_pct <= 100.0
    assert 3.0 <= cg.cost_savings_factor <= 4.6
    assert 3.0 <= cg.energy_savings_factor <= 4.6
    assert cg.accuracy_pct - prompt.accuracy_pct >= 3.0
    assert cg.accuracy_pct - rand.accuracy_pct >= 3.0

    # Darwin-Thymus guarantees
    assert report_a.active_antibodies >= 1
    assert report_a.unseen_kl_interference == 0.0

    # Ablation: Darwin-Thymus antibodies improve efficiency without sacrificing parity
    no_ab_report = run_cgdis_replay_benchmark(
        seed=42, n_tasks=500, config=ConfidenceGateConfig(seed=42, immune_lambda=0.0)
    )
    cg_no_ab = no_ab_report.get_policy("confidence_gated_cascade")
    assert cg.frontier_parity_pct >= cg_no_ab.frontier_parity_pct
    assert cg.cost_savings_factor > cg_no_ab.cost_savings_factor

    # Tau sweep curve is monotonically non-increasing in escalation rate
    esc_rates = [pt.escalation_rate_pct for pt in report_a.tau_sweep_curve]
    assert esc_rates == sorted(esc_rates, reverse=True)
    assert len(report_a.format_markdown_table().splitlines()) == 6


def test_zero_em_dash_hygiene() -> None:
    """Enforce zero em dashes in both production module and test suite."""
    em_dash = "\u2014"
    for path in (KERNEL_DIR / "confidence_gate.py", Path(__file__)):
        text = path.read_text(encoding="utf-8")
        assert em_dash not in text, f"Em dash found in {path}"
