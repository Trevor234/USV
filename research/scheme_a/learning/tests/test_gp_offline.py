#!/usr/bin/env python3
"""Offline WP4 tests: zero-residual gate, Exact vs Sparse GP generalization, snapshot integrity."""
from __future__ import annotations

import json
import subprocess
from itertools import product
from pathlib import Path

import casadi as ca
import numpy as np
import pytest

from dataset_builder import FEATURE_NAMES, OUTPUT_NAMES, HydroParams
from gp_model import (
    GP_SNAPSHOT_SCHEMA,
    MultiChannelSparseGP,
    SparseChannelGP,
    fit_exact_channel_gp,
    train_sparse_gp_bundle,
)
from train_residual_gp import compute_regression_metrics


FROZEN_POOLED_SNAPSHOT = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_gp_ppo_20261118_r2/wp4_gp/gp_models/pooled/gp_snapshot.json"
)
CPP_GP_CLI = (
    Path(__file__).resolve().parents[4] / "install/scheme_a/usv_research_safety_cpp"
    / "lib/usv_research_safety_cpp/p1_gp_eval_cli"
)
NUMERIC_GP_FIELDS = ("mean", "raw_mean", "std", "latent_std", "nearest_std_dist")
BOOLEAN_GP_FIELDS = ("ood", "clipped", "fallback_zero")


def _synthetic_residual_fn(Z: np.ndarray) -> np.ndarray:
    """Physically realistic nonlinear 5D -> 3D velocity residual over (u, v, r, T_L, T_R)."""
    u, v, r, tl, tr = Z[:, 0], Z[:, 1], Z[:, 2], Z[:, 3], Z[:, 4]
    du = -0.025 * u - 0.04 * u * np.abs(u) + 0.0015 * (tl + tr) - 0.008 * v * r
    dv = -0.015 * v + 0.012 * u * r
    dr = -0.03 * r - 0.002 * r * np.abs(r) + 0.001 * (tr - tl)
    return np.column_stack([du, dv, dr])


def test_nominal_zero_residual_collapses_to_numerical_zero(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    Z = rng.uniform([-0.1, -0.3, -0.4, -10.0, -10.0], [1.1, 0.3, 0.4, 20.0, 20.0], size=(200, 5))
    Y = np.zeros((200, 3), dtype=np.float64)
    model = train_sparse_gp_bundle(
        Z, Y,
        nominal_model_hash=HydroParams().canonical_sha256(),
        snapshot_id="zero_gate",
        M=32,
        seed=0,
    )
    Z_test = rng.uniform([-0.1, -0.3, -0.4, -10.0, -10.0], [1.1, 0.3, 0.4, 20.0, 20.0], size=(40, 5))
    pred = model.predict(Z_test, apply_clip=False, ood_fallback_zero=False)
    assert np.max(np.abs(pred["mean"])) < 1e-12
    assert np.max(pred["std"]) < 1e-10


def test_sparse_gp_outperforms_nominal_and_matches_exact_gp(tmp_path: Path) -> None:
    rng = np.random.default_rng(42)
    # Train on restricted maneuver manifold (u in [0.2, 0.9], modest turns)
    Z_train = np.column_stack([
        rng.uniform(0.2, 0.9, 600),
        rng.uniform(-0.25, 0.25, 600),
        rng.uniform(-0.25, 0.25, 600),
        rng.uniform(0.0, 14.0, 600),
        rng.uniform(0.0, 14.0, 600),
    ])
    Y_train = _synthetic_residual_fn(Z_train) + rng.normal(0.0, 1e-3, size=(600, 3))

    # Held-out test points (unseen combination / reverse turns within manifold)
    Z_test = np.column_stack([
        rng.uniform(0.25, 0.85, 200),
        rng.uniform(-0.2, 0.2, 200),
        rng.uniform(-0.22, 0.22, 200),
        rng.uniform(1.0, 13.0, 200),
        rng.uniform(1.0, 13.0, 200),
    ])
    Y_test = _synthetic_residual_fn(Z_test)

    nom_hash = HydroParams().canonical_sha256()
    m32 = train_sparse_gp_bundle(Z_train, Y_train, nominal_model_hash=nom_hash, snapshot_id="m32", M=32, seed=2)
    m64 = train_sparse_gp_bundle(Z_train, Y_train, nominal_model_hash=nom_hash, snapshot_id="m64", M=64, seed=2)

    p32 = m32.predict(Z_test, apply_clip=False, ood_fallback_zero=False)
    p64 = m64.predict(Z_test, apply_clip=False, ood_fallback_zero=False)
    zero_metrics = compute_regression_metrics(Y_test, np.zeros_like(Y_test), np.ones_like(Y_test) * 0.05)
    m32_metrics = compute_regression_metrics(Y_test, p32["mean"], p32["std"])
    m64_metrics = compute_regression_metrics(Y_test, p64["mean"], p64["std"])

    # Exact GP benchmark
    ex_mu = np.zeros_like(Y_test)
    ex_std = np.zeros_like(Y_test)
    Z_tr_s = (Z_train - m64.x_mean) / m64.x_std
    Z_te_s = (Z_test - m64.x_mean) / m64.x_std
    for c in range(3):
        ex = fit_exact_channel_gp(Z_tr_s, Y_train[:, c], seed=2 + c)
        mu_c, var_c = ex.predict(Z_te_s)
        ex_mu[:, c] = mu_c
        ex_std[:, c] = np.sqrt(var_c)
    ex_metrics = compute_regression_metrics(Y_test, ex_mu, ex_std)

    assert m64_metrics["rmse_mean"] < 0.15 * zero_metrics["rmse_mean"]
    assert m32_metrics["rmse_mean"] < 0.20 * zero_metrics["rmse_mean"]
    assert abs(m64_metrics["rmse_mean"] - ex_metrics["rmse_mean"]) < 5e-3
    assert 0.85 <= m64_metrics["coverage95_mean"] <= 1.0


def test_snapshot_roundtrip_casadi_parity_and_ood_guard(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    Z_train = rng.uniform([0.1, -0.2, -0.2, 0.0, 0.0], [1.0, 0.2, 0.2, 15.0, 15.0], size=(240, 5))
    Y_train = _synthetic_residual_fn(Z_train)
    snap_path = tmp_path / "gp_snapshot.json"
    model = train_sparse_gp_bundle(
        Z_train,
        Y_train,
        nominal_model_hash="abc123",
        snapshot_id="test_snap",
        M=32,
        seed=5,
    )
    sha = model.save(snap_path)
    loaded = MultiChannelSparseGP.load(snap_path)
    assert loaded.snapshot_sha256 == sha
    doc = json.loads(snap_path.read_text(encoding="utf-8"))
    assert doc["schema"] == GP_SNAPSHOT_SCHEMA
    assert doc["feature_names"] == FEATURE_NAMES
    assert doc["output_names"] == OUTPUT_NAMES

    # Tampering must be detected.
    bad_doc = dict(doc)
    bad_doc["snapshot_id"] = "tampered"
    with pytest.raises(ValueError, match="sha256 mismatch"):
        MultiChannelSparseGP.from_snapshot_dict(bad_doc)
    bad_doc = {**doc, "feature_names": FEATURE_NAMES[:3] + FEATURE_NAMES[3:][::-1]}
    with pytest.raises(ValueError, match="feature/output order"):
        MultiChannelSparseGP.from_snapshot_dict(bad_doc)
    bad_doc = {**doc, "channels": [{**doc["channels"][0], "output_name": OUTPUT_NAMES[1]}, *doc["channels"][1:]]}
    with pytest.raises(ValueError, match="channel order"):
        MultiChannelSparseGP.from_snapshot_dict(bad_doc)

    # Verify independent CasADi symbolic formula matches Python inference to < 1e-12.
    q = Z_train[:8]
    pred = loaded.predict(q, apply_clip=False, ood_fallback_zero=False)
    z_sym = ca.SX.sym("z", 5)
    z_std_sym = (z_sym - ca.DM(loaded.x_mean)) / ca.DM(loaded.x_std)
    mu_sym = []
    for ch in loaded.channels:
        sf2 = float(ch.signal_std ** 2)
        Zm = ca.DM(ch.Z_m_std)
        ls2 = ca.DM(ch.lengthscales ** 2)
        alpha = ca.DM(ch.alpha_mu_phys)
        k_vec = ca.SX.zeros(ch.M, 1)
        for m in range(ch.M):
            diff = z_std_sym - Zm[m, :].T
            k_vec[m] = sf2 * ca.exp(-0.5 * ca.sum1((diff * diff) / ls2))
        mu_sym.append(ca.dot(k_vec, alpha))
    fn = ca.Function("gp_mean", [z_sym], [ca.vertcat(*mu_sym)])
    for i in range(len(q)):
        ca_val = np.asarray(fn(q[i])).ravel()
        np.testing.assert_allclose(ca_val, pred["mean"][i], atol=1e-12)

    # Verify Python vs C++ p1_gp_eval_cli parity (< 1e-12) when built executable exists.
    cli = CPP_GP_CLI
    if cli.is_file():
        q_all = np.vstack([Z_train[:10], [[5.0, 2.0, 2.0, 40.0, -40.0]]])
        q_file = tmp_path / "cpp_queries.json"
        q_file.write_text(json.dumps({"queries": q_all.tolist()}), encoding="utf-8")
        res = subprocess.run([str(cli), str(snap_path), str(q_file)], capture_output=True, text=True, check=True)
        cout = json.loads(res.stdout)
        assert cout["snapshot_sha256"] == sha
        py_all = loaded.predict(q_all)
        c_mu = np.array([r["mean"] for r in cout["predictions"]])
        c_std = np.array([r["std"] for r in cout["predictions"]])
        assert float(np.max(np.abs(c_mu - py_all["mean"]))) < 1e-12
        assert float(np.max(np.abs(c_std - py_all["std"]))) < 1e-12
        assert [r["ood"] for r in cout["predictions"]] == py_all["ood"].tolist()

    # OOD query far outside training envelope must flag ood=True and fallback to 0.
    z_ood = np.array([[5.0, 2.0, 2.0, 40.0, -40.0]], dtype=np.float64)
    ood_pred = loaded.predict(z_ood)
    assert bool(ood_pred["ood"][0]) is True
    np.testing.assert_allclose(ood_pred["mean"][0], [0.0, 0.0, 0.0], atol=1e-12)


def test_z2_symmetry_augmentation_preserves_port_starboard_parity() -> None:
    from train_residual_gp import augment_z2_symmetry

    rng = np.random.default_rng(11)
    Z = rng.uniform([0.1, -0.25, -0.3, -2.0, -2.0], [1.0, 0.25, 0.3, 14.0, 14.0], size=(240, 5))
    # Symmetric physical model: du even, dv/dr odd under (v,r,tl,tr)->(-v,-r,tr,tl).
    Y = _synthetic_residual_fn(Z)
    Z_aug, Y_aug = augment_z2_symmetry(Z, Y)
    assert len(Z_aug) == 2 * len(Z)
    model = train_sparse_gp_bundle(
        Z_aug,
        Y_aug,
        nominal_model_hash=HydroParams().canonical_sha256(),
        snapshot_id="z2_sym_test",
        M=32,
        seed=42,
    )
    q = rng.uniform([0.2, -0.2, -0.25, 0.0, 0.0], [0.9, 0.2, 0.25, 12.0, 12.0], size=(30, 5))
    q_flip = q.copy()
    q_flip[:, 1] = -q[:, 1]
    q_flip[:, 2] = -q[:, 2]
    q_flip[:, 3] = q[:, 4]
    q_flip[:, 4] = q[:, 3]
    p = model.predict(q, apply_clip=False, ood_fallback_zero=False)["mean"]
    p_flip = model.predict(q_flip, apply_clip=False, ood_fallback_zero=False)["mean"]
    assert float(np.max(np.abs(p[:, 0] - p_flip[:, 0]))) < 5e-4
    assert float(np.max(np.abs(p[:, 1] + p_flip[:, 1]))) < 5e-4
    assert float(np.max(np.abs(p[:, 2] + p_flip[:, 2]))) < 5e-4


@pytest.fixture(scope="module")
def frozen_pooled_gp():
    if not FROZEN_POOLED_SNAPSHOT.is_file():
        pytest.skip(f"Frozen pooled GP snapshot unavailable: {FROZEN_POOLED_SNAPSHOT}")
    return MultiChannelSparseGP.load(FROZEN_POOLED_SNAPSHOT)


@pytest.mark.parametrize("smooth_ood", [False, True])
def test_frozen_pooled_gp_reflection_equivariance(frozen_pooled_gp, smooth_ood):
    gp = frozen_pooled_gp
    rng = np.random.default_rng(82)
    width = gp.feature_max - gp.feature_min
    q = rng.uniform(gp.feature_min - 0.2 * width, gp.feature_max + 0.2 * width, (256, 5))
    reflected = q[:, [0, 1, 2, 4, 3]] * [1.0, -1.0, -1.0, 1.0, 1.0]
    left = gp.predict(q, symmetrize_z2=True, smooth_ood=smooth_ood)
    right = gp.predict(reflected, symmetrize_z2=True, smooth_ood=smooth_ood)
    errors = {}
    for key in NUMERIC_GP_FIELDS:
        sign = [1.0, -1.0, -1.0] if key in ("mean", "raw_mean") else 1.0
        errors[key] = float(np.max(np.abs(left[key] - right[key] * sign)))
        assert errors[key] < 1e-14
    for key in BOOLEAN_GP_FIELDS:
        np.testing.assert_array_equal(left[key], right[key])
    print(f"Z2 reflection smooth_ood={smooth_ood} ({len(q)} points): {errors}")


@pytest.mark.parametrize("symmetrize_z2,smooth_ood", [(False, False), (True, False), (False, True), (True, True)])
def test_frozen_pooled_gp_cpp_parity(frozen_pooled_gp, tmp_path, symmetrize_z2, smooth_ood):
    if not CPP_GP_CLI.is_file():
        pytest.skip(f"Build the Release GP evaluator first: {CPP_GP_CLI}")
    gp = frozen_pooled_gp
    rng = np.random.default_rng(20261127)
    lo, hi = gp.feature_min, gp.feature_max
    center = (lo + hi) * 0.5
    margin = 0.25 * (hi - lo)
    high_corner = np.array(list(product((False, True), repeat=5)))
    inner_corners = np.where(high_corner, hi, lo)
    outer_corners = np.where(high_corner, hi + margin, lo - margin)
    corners = np.vstack((
        center + 0.75 * (inner_corners - center), inner_corners,
        outer_corners, center + 1.75 * (inner_corners - center),
    ))
    faces = []
    for d in range(5):
        for x in (lo[d], hi[d], lo[d] - margin[d], hi[d] + margin[d],
                  np.nextafter(lo[d] - margin[d], -np.inf), np.nextafter(hi[d] + margin[d], np.inf)):
            point = center.copy()
            point[d] = x
            faces.append(point)
    q = np.vstack((
        corners, rng.uniform(lo, hi, (256, 5)), faces,
        rng.uniform(lo - 3 * margin, hi + 3 * margin, (256, 5)), center, gp.x_mean,
    ))
    opts = dict(symmetrize_z2=symmetrize_z2, smooth_ood=smooth_ood)
    queries = tmp_path / "queries.json"
    queries.write_text(json.dumps({"queries": q.tolist(), "options": opts}), encoding="utf-8")
    result = subprocess.run(
        [str(CPP_GP_CLI), str(FROZEN_POOLED_SNAPSHOT), str(queries)], capture_output=True, text=True, check=True,
    )
    cpp = json.loads(result.stdout)
    assert cpp["snapshot_sha256"] == gp.snapshot_sha256
    py = gp.predict(q, **opts)
    assert np.any(py["ood"][:len(corners)]) and np.any(~py["ood"][:len(corners)])
    differences = {
        key: np.abs(py[key] - np.array([row[key] for row in cpp["predictions"]]))
        for key in NUMERIC_GP_FIELDS
    }
    corner_errors = {key: float(diff[:len(corners)].max()) for key, diff in differences.items()}
    stress_errors = {key: float(diff[len(corners):].max()) for key, diff in differences.items()}
    print(f"C++/Python {opts} ({len(corners)} box grid points): {corner_errors}")
    print(f"C++/Python {opts} ({len(q) - len(corners)} stress points): {stress_errors}")
    assert max(corner_errors.values()) <= 1e-13
    for key, error in stress_errors.items():
        # Baseline e1ed35a5 already differs by 1.49e-13 on this query set.
        # Retain its arithmetic in both languages for the legacy path.
        tolerance = 2e-13 if not any(opts.values()) and key in ("mean", "raw_mean") else 1e-13
        assert error <= tolerance, key
    for key in BOOLEAN_GP_FIELDS:
        np.testing.assert_array_equal(py[key], [row[key] for row in cpp["predictions"]])


@pytest.mark.parametrize("use_box", [False, True])
def test_smooth_ood_confidence_endpoints_and_clipping(use_box):
    ch = SparseChannelGP(
        1, np.zeros((1, 5)), 1.0, np.ones(5), 0.1, 1.0, np.ones(1), np.eye(1), np.eye(1), 0.0,
    )
    gp = MultiChannelSparseGP(
        "smooth_ramp", "nominal", np.zeros(5), np.ones(5), -np.ones(5), np.ones(5),
        -np.ones(5), np.ones(5), 10.0 if use_box else 1.0,
        np.tile([-0.4, 0.4], (3, 1)), [ch] * 3, {},
    )
    inner, outer = (1.0, 1.5) if use_box else (0.75, 1.0)

    def features(t):
        t = np.atleast_1d(t)
        z = np.zeros((len(t), 5))
        z[:, 0] = inner + t * (outer - inner)
        return z

    h = 1e-5
    t = np.r_[-h, 0.0, h, np.linspace(0.05, 0.95, 19), 1.0 - h, 1.0, 1.0 + h]
    z = features(t)
    opts = dict(smooth_ood=True, apply_clip=False)
    pred = gp.predict(z, **opts)
    weight = pred["mean"][:, 0] / pred["raw_mean"][:, 0]
    tc = np.clip(t, 0.0, 1.0)
    np.testing.assert_allclose(weight, 1.0 - tc**2 * (3.0 - 2.0 * tc), rtol=0.0, atol=1e-15)
    assert weight[1] == 1.0 and weight[-2] == 0.0
    assert np.all(np.diff(weight[1:-1]) < 0.0)
    np.testing.assert_array_equal(pred["ood"], t > 0.0)
    np.testing.assert_array_equal(pred["fallback_zero"], t >= 1.0)
    assert abs((weight[2] - weight[1]) / h) < 4e-5
    assert abs((weight[-2] - weight[-3]) / h) < 4e-5
    assert abs(pred["mean"][-3, 0] - pred["mean"][-1, 0]) < 1e-9
    no_fallback = gp.predict(z, ood_fallback_zero=False, **opts)
    np.testing.assert_array_equal(no_fallback["mean"], pred["raw_mean"])
    np.testing.assert_array_equal(no_fallback["ood"], pred["ood"])
    assert not np.any(no_fallback["fallback_zero"])
    default_ratio = gp.predict(z, smooth_ood_inner_ratio=float("nan"), **opts)
    np.testing.assert_array_equal(default_ratio["mean"], pred["mean"])

    # The raw mean is above the clip bound at this point. Decay brings it inside.
    early = features(0.4 if use_box else 0.5)[0]
    clipped = gp.predict(early, smooth_ood=True)
    assert clipped["raw_mean"][0] > 0.4
    assert clipped["mean"][0] < 0.4
    assert not clipped["clipped"]


def test_paired_wilcoxon_and_bootstrap_edge_and_signal_cases() -> None:
    from diagnose_gp_regression import paired_wilcoxon_and_bootstrap

    same = [0.1, 0.2, 0.15, 0.12]
    z = paired_wilcoxon_and_bootstrap(same, same, n_boot=500, seed=0)
    assert z["mean_diff"] == 0.0
    assert z["wilcoxon_p"] == 1.0
    assert z["wins"] == 0 and z["ties"] == 4 and z["losses"] == 0

    ref = [0.12, 0.15, 0.20, 0.18, 0.25, 0.14, 0.16, 0.22]
    better = [v - 0.03 for v in ref]
    s = paired_wilcoxon_and_bootstrap(better, ref, n_boot=2000, seed=42)
    assert abs(s["mean_diff"] - (-0.03)) < 1e-12
    assert s["bootstrap_ci95_high"] < 0.0
    assert s["wilcoxon_p"] < 0.02
    assert s["wins"] == 8 and s["losses"] == 0


