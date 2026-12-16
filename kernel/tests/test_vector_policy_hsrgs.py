"""Verification tests for Vector Policy Pareto Routing + Score Centering in HSRGS."""

from __future__ import annotations

import sys
from pathlib import Path

KERNEL_DIR = Path(__file__).resolve().parent.parent
if str(KERNEL_DIR) not in sys.path:
    sys.path.insert(0, str(KERNEL_DIR))

from hsrgs import PressureField, PressureFieldSelector  # noqa: E402
from vector_policy import (  # noqa: E402
    compute_crowding_distances,
    pareto_nondominated_models,
    score_center_pressures,
    vector_policy_select,
)


def test_pareto_prunes_strictly_dominated_models() -> None:
    pressures = {
        "flash": PressureField(0.10, 0.45, 0.20, 0.295),
        "sonnet": PressureField(0.50, 0.15, 0.50, 0.325),
        "opus": PressureField(0.90, 0.05, 0.90, 0.475),
        # Strictly dominated by sonnet on all three pressure axes
        "bloated-mid": PressureField(0.75, 0.30, 0.70, 0.515),
    }
    front, dominated = pareto_nondominated_models(pressures)
    assert set(front) == {"flash", "sonnet", "opus"}
    assert dominated == ["bloated-mid"]


def test_score_centering_neutralizes_scale_domination() -> None:
    """When raw cost_pressure is 100x larger in scale, legacy scalarization picks cheap low-quality.
    Score Centering puts all three axes on zero-mean unit-dispersion scales so quality weight dominates."""
    pressures = {
        "cheap-bad": PressureField(10.0, 0.95, 0.20, 3.515),
        "balanced-good": PressureField(25.0, 0.05, 0.25, 7.575),
        "slow-ok": PressureField(20.0, 0.50, 0.90, 6.430),
    }
    weights = {"cost": 0.25, "quality": 0.60, "latency": 0.15}
    selector = PressureFieldSelector(weights=weights)

    # Legacy scalarization gets swamped by cost scale (10 vs 25) -> picks cheap-bad
    legacy_model, _ = selector.select(pressures, list(pressures.keys()), use_vector_policy=False)
    assert legacy_model == "cheap-bad"

    # Score-centered Vector Policy respects quality=0.60 weight -> picks balanced-good
    vp_model, vp_conf = selector.select(pressures, list(pressures.keys()), use_vector_policy=True)
    assert vp_model == "balanced-good"
    assert vp_conf > 0.5


def test_centered_scores_sum_to_zero_across_frontier() -> None:
    front_vecs = {
        "a": (0.1, 0.8, 0.2),
        "b": (0.4, 0.3, 0.5),
        "c": (0.9, 0.1, 0.8),
    }
    centered, means, stds = score_center_pressures(
        front_vecs, {"cost": 0.3, "quality": 0.5, "latency": 0.2}
    )
    assert abs(sum(centered.values())) < 1e-4
    assert means["cost_pressure"] > 0.0
    assert stds["quality_pressure"] > 0.0


def test_diversity_temperature_samples_only_pareto_front() -> None:
    pressures = {
        "flash": PressureField(0.10, 0.40, 0.15, 0.26),
        "sonnet": PressureField(0.45, 0.15, 0.45, 0.30),
        "opus": PressureField(0.85, 0.05, 0.85, 0.45),
        "dominated": PressureField(0.95, 0.60, 0.95, 0.775),
    }
    weights = {"cost": 0.3, "quality": 0.5, "latency": 0.2}
    sampled = set()
    for seed in range(40):
        dec = vector_policy_select(
            pressures,
            list(pressures.keys()),
            weights,
            diversity_temperature=0.8,
            seed=seed,
        )
        assert dec.selected_model != "dominated"
        assert "dominated" in dec.dominated_pruned
        sampled.add(dec.selected_model)
    # Controlled exploration visits multiple Pareto-optimal models without ever selecting dominated ones.
    assert len(sampled) >= 2


def test_crowding_distances_and_edge_cases() -> None:
    # Empty fallback
    empty_dec = vector_policy_select({}, [], {"cost": 0.3, "quality": 0.5, "latency": 0.2})
    assert empty_dec.selected_model == "sonnet"
    assert empty_dec.confidence == 0.5

    # Single model edge case
    single = {"opus": PressureField(0.8, 0.05, 1.2, 0.505)}
    one_dec = vector_policy_select(single, ["opus"], {"cost": 0.3, "quality": 0.5, "latency": 0.2})
    assert one_dec.selected_model == "opus"
    assert one_dec.confidence == 0.9
    assert one_dec.pareto_front == ["opus"]

    # Zero-variance axis handled cleanly without division by zero
    flat = {
        "m1": (0.5, 0.2, 0.5),
        "m2": (0.5, 0.4, 0.3),
    }
    centered, _, stds = score_center_pressures(flat, {"cost": 0.3, "quality": 0.5, "latency": 0.2})
    assert stds["cost_pressure"] == 0.0
    assert abs(sum(centered.values())) < 1e-6
    crowd = compute_crowding_distances(flat)
    assert crowd == {"m1": 1.0, "m2": 1.0}
