#!/usr/bin/env python3
"""Unit tests for WP-D2 held-out final_test benchmark helpers and replay equivalence."""
from __future__ import annotations

import numpy as np
import pytest

from calibrate_phase_b import E2_V2, NORM_ENERGY_KEY, hydro_params
from eval_horizon_ppo_v9_benchmark import (
    CTE,
    PROGRESS,
    TV,
    V9_SEED_ARMS,
    check_c02_replay_equivalence,
    heldout_base_episodes,
    holm_adjust,
    load_sealed_option_b_ab,
    summarize_v9_five_seeds,
)
import eval_robustness_ablation as robustness


def test_holm_adjust_step_down_monotonicity():
    raw = [0.001, 0.04, 0.02, 0.50]
    adj = holm_adjust(raw)
    # m=4 sorted: 0.001*4=0.004, 0.02*3=0.06, 0.04*2=0.08, 0.50*1=0.50
    assert adj == pytest.approx([0.004, 0.08, 0.06, 0.50], abs=1e-12)

    # Monotonicity clamp when rank*(m-r)*p decreases:
    raw2 = [0.01, 0.011]
    assert holm_adjust(raw2) == pytest.approx([0.02, 0.02], abs=1e-12)
    assert holm_adjust([]) == []


def test_summarize_v9_five_seeds():
    seed_docs = {}
    vals_mm = [108.0, 106.0, 105.0, 109.0, 111.0]
    for arm, cte_mm in zip(V9_SEED_ARMS, vals_mm):
        seed_docs[arm] = {
            CTE: cte_mm / 1000.0,
            PROGRESS: 44.1,
            NORM_ENERGY_KEY: 102.0,
            TV: 1.50,
            "solver_failures": 0,
        }
    c02_doc = {CTE: 0.115, PROGRESS: 44.15, NORM_ENERGY_KEY: 101.0, TV: 1.47, "solver_failures": 0}
    d12_doc = {CTE: 0.110, PROGRESS: 44.10, NORM_ENERGY_KEY: 101.5, TV: 1.48, "solver_failures": 0}
    out = summarize_v9_five_seeds(seed_docs, c02_doc, d12_doc)
    assert out["n_seeds"] == 5
    assert out["cte_mean_mm"] == pytest.approx(float(np.mean(vals_mm)), abs=1e-9)
    assert out["cte_std_mm"] == pytest.approx(float(np.std(vals_mm, ddof=1)), abs=1e-9)
    assert out["cte_min_mm"] == pytest.approx(105.0, abs=1e-9)
    assert out["cte_max_mm"] == pytest.approx(111.0, abs=1e-9)
    assert out["delta_vs_c02_mean_mm"] == pytest.approx(np.mean(vals_mm) - 115.0, abs=1e-9)
    assert out["delta_vs_d12_mean_mm"] == pytest.approx(np.mean(vals_mm) - 110.0, abs=1e-9)
    assert out["seeds_beating_c02"] == 5
    assert out["seeds_beating_d12"] == 4
    assert out["total_solver_failures"] == 0


def test_plant_switch_validation_and_execution():
    ep = heldout_base_episodes()[0]
    base_row = robustness.run_robustness_episode(
        ep, "dob_nmpc", "R0_clean", ticks=40, plant_profile="manifest", contract_path=E2_V2,
        keep_trajectory=True,
    )
    switched_row = robustness.run_robustness_episode(
        ep, "dob_nmpc", "R0_clean", ticks=40, plant_profile="manifest", contract_path=E2_V2,
        plant_switch=(20, "negative_combination"), keep_trajectory=True,
    )
    # Identical before switch tick 20, diverges after switch tick 20.
    assert np.allclose(base_row["states_end"][:20], switched_row["states_end"][:20], atol=1e-12)
    assert np.max(np.abs(base_row["states_end"][25:] - switched_row["states_end"][25:])) > 1e-3

    with pytest.raises(ValueError, match="plant switch must occur inside the episode"):
        robustness.run_robustness_episode(
            ep, "dob_nmpc", "R0_clean", ticks=40, plant_profile="manifest", contract_path=E2_V2,
            plant_switch=(40, "negative_combination"),
        )


def test_c02_replay_equivalence_matches_sealed_option_b():
    sealed = load_sealed_option_b_ab()
    base_eps = [{**ep, "seed_offset": 0} for ep in heldout_base_episodes()[:1]]
    hydro = hydro_params(robustness._read_json(E2_V2))
    res = check_c02_replay_equivalence(sealed, hydro, base_eps, workers=6)
    assert res["passed"] is True
    assert res["cases_checked"] == 18
    assert res["max_cte_diff_m"] <= 1e-9
    assert res["max_prog_diff_m"] <= 1e-9
