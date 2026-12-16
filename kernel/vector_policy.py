"""Vector Policy Pareto Routing + Score Centering for HSRGS.

Implements two 2026 frontier post-training and routing papers in pure Python stdlib:
  1. Vector Policy Optimization (arXiv:2605.22817): replaces brittle scalarization
     with multi-objective Pareto non-dominated filtering and crowding-distance
     diversity for test-time routing exploration.
  2. Score Centering (arXiv:2609.20807): mean-centers and dispersion-normalizes
     each pressure objective (cost, quality, latency) across frontier candidates
     so off-policy routing updates cannot be swamped by uncentered scale drift.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

AXES: tuple[str, str, str] = ("cost_pressure", "quality_pressure", "latency_pressure")
WEIGHT_KEYS: dict[str, str] = {
    "cost_pressure": "cost",
    "quality_pressure": "quality",
    "latency_pressure": "latency",
}


@dataclass
class VectorPolicyDecision:
    selected_model: str
    confidence: float
    pareto_front: list[str]
    dominated_pruned: list[str]
    centered_scores: dict[str, float]
    crowding_distances: dict[str, float] = field(default_factory=dict)
    axis_means: dict[str, float] = field(default_factory=dict)
    axis_stds: dict[str, float] = field(default_factory=dict)


def _axis_vector(pf: Any) -> tuple[float, float, float]:
    """Extract (cost_pressure, quality_pressure, latency_pressure) from dataclass or dict."""
    if isinstance(pf, Mapping):
        return (
            float(pf.get("cost_pressure", 0.0)),
            float(pf.get("quality_pressure", 0.0)),
            float(pf.get("latency_pressure", 0.0)),
        )
    return (
        float(getattr(pf, "cost_pressure", 0.0)),
        float(getattr(pf, "quality_pressure", 0.0)),
        float(getattr(pf, "latency_pressure", 0.0)),
    )


def dominates_pressure(vec_a: tuple[float, float, float], vec_b: tuple[float, float, float]) -> bool:
    """Return True if pressure vector A strictly Pareto-dominates B (lower is better on all axes)."""
    eps = 1e-12
    all_le = all(a <= b + eps for a, b in zip(vec_a, vec_b))
    any_lt = any(a < b - eps for a, b in zip(vec_a, vec_b))
    return all_le and any_lt


def pareto_nondominated_models(
    pressures: Mapping[str, Any],
    available_models: Sequence[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Partition eligible models into (pareto_front, dominated_pruned)."""
    allowed = set(available_models) if available_models is not None else set(pressures.keys())
    candidates = [(m, _axis_vector(p)) for m, p in pressures.items() if m in allowed]
    if not candidates:
        return [], []

    front: list[str] = []
    dominated: list[str] = []
    for m_i, v_i in candidates:
        is_dom = any(
            m_j != m_i and dominates_pressure(v_j, v_i)
            for m_j, v_j in candidates
        )
        if is_dom:
            dominated.append(m_i)
        else:
            front.append(m_i)

    return sorted(front), sorted(dominated)


def compute_crowding_distances(
    front_vectors: Mapping[str, tuple[float, float, float]],
) -> dict[str, float]:
    """Compute NSGA-II crowding distance across the 3D Pareto frontier for diversity scoring."""
    models = list(front_vectors.keys())
    n = len(models)
    if n == 0:
        return {}
    if n <= 2:
        return {m: 1.0 for m in models}

    distances: dict[str, float] = {m: 0.0 for m in models}
    for axis_idx in range(3):
        ordered = sorted(models, key=lambda m: front_vectors[m][axis_idx])
        low_val = front_vectors[ordered[0]][axis_idx]
        high_val = front_vectors[ordered[-1]][axis_idx]
        span = high_val - low_val
        # Give boundary extremes a bounded diversity bonus (1.0 per axis) instead of infinity.
        distances[ordered[0]] += 1.0
        distances[ordered[-1]] += 1.0
        if span <= 1e-12:
            continue
        for pos in range(1, n - 1):
            prev_v = front_vectors[ordered[pos - 1]][axis_idx]
            next_v = front_vectors[ordered[pos + 1]][axis_idx]
            distances[ordered[pos]] += (next_v - prev_v) / span

    # Normalize to [0, 1]
    max_d = max(distances.values()) if distances else 1.0
    if max_d > 1e-12:
        distances = {m: round(d / max_d, 4) for m, d in distances.items()}
    return distances


def score_center_pressures(
    front_vectors: Mapping[str, tuple[float, float, float]],
    weights: Mapping[str, float],
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    """Score Centering (arXiv:2609.20807) across Pareto-frontier pressure axes.

    Centers each pressure axis to zero mean and unit dispersion across the frontier
    so a single large-magnitude axis (e.g. raw cost) cannot drown out quality or latency.
    Lower centered score means lower combined pressure (better model).
    """
    models = list(front_vectors.keys())
    if not models:
        return {}, {}, {}
    if len(models) == 1:
        only = models[0]
        return (
            {only: 0.0},
            {ax: front_vectors[only][i] for i, ax in enumerate(AXES)},
            {ax: 0.0 for ax in AXES},
        )

    axis_means: dict[str, float] = {}
    axis_stds: dict[str, float] = {}
    z_by_axis: list[dict[str, float]] = []

    for idx, ax in enumerate(AXES):
        vals = [front_vectors[m][idx] for m in models]
        mean = sum(vals) / float(len(vals))
        var = sum((v - mean) ** 2 for v in vals) / float(len(vals))
        std = math.sqrt(var)
        axis_means[ax] = round(mean, 6)
        axis_stds[ax] = round(std, 6)
        if std > 1e-12:
            z_by_axis.append({m: (front_vectors[m][idx] - mean) / std for m in models})
        else:
            z_by_axis.append({m: 0.0 for m in models})

    w_cost = float(weights.get("cost", 0.3))
    w_qual = float(weights.get("quality", 0.5))
    w_lat = float(weights.get("latency", 0.2))
    w_sum = w_cost + w_qual + w_lat
    if w_sum <= 1e-12:
        w_cost, w_qual, w_lat, w_sum = 0.3, 0.5, 0.2, 1.0
    norm_w = (w_cost / w_sum, w_qual / w_sum, w_lat / w_sum)

    centered: dict[str, float] = {}
    for m in models:
        score = (
            norm_w[0] * z_by_axis[0][m]
            + norm_w[1] * z_by_axis[1][m]
            + norm_w[2] * z_by_axis[2][m]
        )
        centered[m] = round(score, 6)

    return centered, axis_means, axis_stds


def vector_policy_select(
    pressures: Mapping[str, Any],
    available_models: Sequence[str],
    weights: Mapping[str, float],
    *,
    diversity_bonus: float = 0.0,
    diversity_temperature: float = 0.0,
    seed: int | None = None,
) -> VectorPolicyDecision:
    """Select a model via Pareto non-dominated filtering + Score Centering + optional diversity.

    Strictly guarantees dominated models are never selected. When diversity_temperature == 0,
    selection is fully deterministic (minimum centered pressure minus diversity_bonus * crowding).
    When diversity_temperature > 0, samples softmax(-effective_score / T) strictly across the
    Pareto frontier to preserve test-time exploration diversity (arXiv:2605.22817).
    """
    front, dominated = pareto_nondominated_models(pressures, available_models)
    if not front:
        return VectorPolicyDecision(
            selected_model="sonnet",
            confidence=0.5,
            pareto_front=[],
            dominated_pruned=dominated,
            centered_scores={},
        )

    front_vectors = {m: _axis_vector(pressures[m]) for m in front}
    centered, axis_means, axis_stds = score_center_pressures(front_vectors, weights)
    crowding = compute_crowding_distances(front_vectors)

    # Effective pressure: lower is better (crowding reduces pressure slightly when diversity_bonus > 0).
    effective = {
        m: centered[m] - max(0.0, float(diversity_bonus)) * crowding.get(m, 0.0)
        for m in front
    }
    ranked = sorted(front, key=lambda m: (effective[m], m))

    if diversity_temperature > 1e-9 and len(ranked) > 1:
        temp = float(diversity_temperature)
        min_eff = effective[ranked[0]]
        logits = [-(effective[m] - min_eff) / temp for m in ranked]
        max_l = max(logits)
        exps = [math.exp(val - max_l) for val in logits]
        total_e = sum(exps)
        probs = [e / total_e for e in exps]
        rng = random.Random(seed)
        r = rng.random()
        cum = 0.0
        chosen = ranked[0]
        for m, p in zip(ranked, probs):
            cum += p
            if r <= cum:
                chosen = m
                break
    else:
        chosen = ranked[0]

    if len(ranked) > 1:
        best_val = effective[ranked[0]]
        second_val = effective[ranked[1]]
        gap = max(0.0, second_val - best_val)
        confidence = min(1.0, max(0.25, 0.5 + gap * 0.5))
    else:
        confidence = 0.9

    return VectorPolicyDecision(
        selected_model=chosen,
        confidence=round(confidence, 2),
        pareto_front=front,
        dominated_pruned=dominated,
        centered_scores=centered,
        crowding_distances=crowding,
        axis_means=axis_means,
        axis_stds=axis_stds,
    )
