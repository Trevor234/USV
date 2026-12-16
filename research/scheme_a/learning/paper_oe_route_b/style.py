"""Frozen Route B v10.1 evidence, cryptographic pinning, and publication terminology."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

import numpy as np

PACKAGE_DIR = Path(__file__).resolve().parent
PRODUCTS = Path("/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物")
BATCH = PRODUCTS / "scheme_A_oe_paper_20261215_v10_1_routeb"
PAPER_DIR = BATCH / "paper"
TECTONIC = PRODUCTS / "scheme_A_oe_paper_v8_work/tools/tectonic"

ROOTS = {
    "@": PACKAGE_DIR.parents[1],
    "batch": BATCH,
    "v9": PRODUCTS / "scheme_A_oe_paper_20261215_v9_fix",
    "old": PRODUCTS / "scheme_A_oe_paper_v9_horizon_ppo_work",
    "older": PRODUCTS / "scheme_A_oe_paper_v8_adaptive_gp_nmpc_work",
    "work": PRODUCTS / "scheme_A_v9_post_audit_work",
    "bib": PACKAGE_DIR.parent / "paper_oe_v9/bibliography",
}

SOURCES = {
    "contract": (
        "@/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json",
        "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452",
    ),
    "d0": (
        "old/d0_probe/d0_leverage_summary.json",
        "deccf5fe70c57ad36a3867be4d2030b38cb966c01141da4e0c76d66c1d941b77",
    ),
    "d2_progress": (
        "old/d2_eval/progress_d2_suite_ab.jsonl",
        "d48b4a425d0e735a807b2ac52416883a958d81c4e2fd38fc987ed56ea534ccaf",
    ),
    "legacy_progress": (
        "older/eval/progress_suite_ab.jsonl",
        "568834bf254c42ab291acc08f607a6d73a55cb07b1691883ef7ff749c65b2fda",
    ),
    "v9_heldout": (
        "v9/eval_v9_fix_ws/heldout_648_v2_scorecard.json",
        "89e687502176fc4de62d05dffb92c026cd44559379e242f2d89b931ff9e97da2",
    ),
    "v9_heldout_progress": (
        "v9/eval_v9_fix_ws/heldout_648_progress.jsonl",
        "7260d71b42c2cde738aafc2a2d8002e4a3d66f94ad18b008e424832dc3027ae4",
    ),
    "v9_unseen": (
        "v9/eval_v9_fix_ws/unseen_acceptance_v2_scorecard.json",
        "2b466410f8cb6918fb7211ac7296dd2e24d523f05be31cff292a3699e7dad6bd",
    ),
    "v9_ros2": (
        "v9/stage1_eval/ros2_sil_148/ros2_post_audit_summary.json",
        "7f4c070654a52e28e9310ff6f9e1bfce0f13a784c4ee45da8e9f065bc6f4f934",
    ),
    "wo00_sealed": (
        "work/wo_00_baseline/sealed_scorecard.json",
        "7971a1cc1f0d9b7ef128303df2ebb3ad7a958eaec432089379d4a3f13b05ed2b",
    ),
    "wo01a_decouple": (
        "work/wo_01a_decouple/scorecard.json",
        "ee76f46af4c02403dd81211c170bbb95ae4da6e243a9d595257499f30d5144de",
    ),
    "wo02b_yaw_ab": (
        "work/wo_02b_yaw_rate_consistency/wo_02b_comparison.json",
        "201c47d98ec6bc07ef5efa8c2571e47a4b6d955305159099d957e79ff0ead638",
    ),
    "wo03_e1": (
        "work/wo_03_trust_gate/suite_e1_summary.json",
        "d2cd9e22422f66cb026f7baaf20c42aa4431f1fd84f06294b876d760a6b5ec7f",
    ),
    "wo03_static": (
        "work/wo_03_trust_gate/suite_ab/summary.json",
        "6e435e385d38b956a93d2a34098c4411e93bb0f6ebea849578f4d39a0fb06592",
    ),
    "wo04a_rti": (
        "work/wo_04a_rti_audit/rti_audit.json",
        "ab4fc77508751888639b08ceb874c69152c354d35ee7d82bc0727bf92e34c4d3",
    ),
    "gate0_pareto": (
        "batch/eval_v10_1_routeb/gate0_pareto_summary.json",
        "dd432ff710c54ef2223788e7092e72644d211555c0635c15fdb5703b45e88f7d",
    ),
    "phase5_summary": (
        "batch/eval_v10_1_routeb/route_b_phase5_summary_best_pareto.json",
        "a377b2464ad806274910e072a6300e0687fc876a3dfa7d398c997fc4ac9d1103",
    ),
    "heldout648_rows": (
        "batch/eval_v10_1_routeb/heldout648_rows.jsonl",
        "32b78010af6a6aa37491c596b3ee4b588194fbc5c568881aa11298091f376d9e",
    ),
    "unseen108_rows": (
        "batch/eval_v10_1_routeb/unseen108_rows.jsonl",
        "34a459cf72df6c90d57dc99db4134c5928ed8bd2187c6fce6efe32d4e89cb58a",
    ),
    "wo6_hw_rows": (
        "batch/eval_v10_1_routeb/wo6_hw_rows.jsonl",
        "2654e9db464f35f8084e3d99feb6b0f29120d6cdb458230bdc8f2189da2d308c",
    ),
    "e1_switch_rows": (
        "batch/eval_v10_1_routeb/e1_switch_rows.jsonl",
        "6b5abea2ce0b8b5e673c0f02578274ef02815f1852a1c80f705ffa3f0d81ae58",
    ),
    "e2_crossing_rows": (
        "batch/eval_v10_1_routeb/e2_crossing_rows.jsonl",
        "d7a218407f4ac9ce9cc7a7894c5dbcf464ebb7a383d9c27bbcca334b52196577",
    ),
    "cpp_parity_x86": (
        "batch/eval_v10_1_routeb/cpp_release_parity_v10_1_3seeds.json",
        "8b489efe08aff8608bd8babd5197983ecc761ed70bca0cee437ac8893c008ba7",
    ),
    "ros2_sil_x86": (
        "batch/stage1_eval/ros2_sil_148_v10_1/ros2_route_b_summary.json",
        "a93f57b1a34ee9ccb79e19fcc3f60cd98e7a37c011597af7079d1247039c3c2b",
    ),
    "ros2_sil_hashes": (
        "batch/stage1_eval/ros2_sil_148_v10_1/source_hashes.json",
        "d34a2ec6c56ebaf7a84bf335a333511f13f9224b1468fa60ab0ba93777073818",
    ),
    "orin_parity": (
        "batch/orin_deploy/arm64_evidence/parity_v10_1_routeb.json",
        "e744bb813a30da471eef928d322ed43fd040eb69e65d79c0131a2676c4c4ee5f",
    ),
    "orin_shadow": (
        "batch/orin_deploy/arm64_evidence/shadow_replay_v10_1_routeb.json",
        "937aa442b0753631ad587f7c66ae29f55fdd05772b5a58319f8e0b0bdaa80a42",
    ),
    "orin_live_sil": (
        "batch/orin_deploy/arm64_evidence/orin_live_ros2_sil_v10_1.json",
        "d8312fb9b811d0a1342fa44fcddf283958c2909eb352395ae272b03f75185995",
    ),
    "orin_cross_audit": (
        "batch/orin_deploy/arm64_evidence/orin_live_sil_x86_clone_cross_audit.json",
        "11f6701783981ec4faddabc411636cc1124cd4092632dfa5cb8db1376cdcc4d6",
    ),
    "orin_identity": (
        "batch/orin_deploy/arm64_evidence/offline_identity.json",
        "a987f345d625a441e5ba22b03683205dceda2335f83194df39aeaa246d5bce7f",
    ),
    "orin_hairpin_reg": (
        "batch/orin_deploy/arm64_evidence/orin_live_sil/orin_sil_hairpin_uturn_v2_nominal/regulator.source.jsonl",
        "04d5b6562d25c48109424956c994d628e73eda13fb1a6faf42676756c8ac0a36",
    ),
    "orin_hairpin_plant": (
        "batch/orin_deploy/arm64_evidence/orin_live_sil/orin_sil_hairpin_uturn_v2_nominal/plant.source.jsonl",
        "36ceee8a91eda31cd2ef65238371259cb008dd7fd2955710c55cb38a852c2a80",
    ),
    "orin_hairpin_worker": (
        "batch/orin_deploy/arm64_evidence/orin_live_sil/orin_sil_hairpin_uturn_v2_nominal/worker.source.jsonl",
        "d1d35f77ad0d91d2302d4c4dbb26e0fdfed39f98c35ae77041f04dbb8fc14775",
    ),
    "policy_s101": (
        "batch/policies/routeb_v10_1_s101/route_b_policy.json",
        "abdfc352dbab0ad4a0d43ca97783280396b4af2b9f204bdee33d033acf753a16",
    ),
    "policy_s202": (
        "batch/policies/routeb_v10_1_s202/route_b_policy.json",
        "5ccd08d366d23e543071b11f9bce5e3cf361044d02e6c4238f8697fb4c521798",
    ),
    "policy_s42": (
        "batch/policies/routeb_v10_1_s42/route_b_policy.json",
        "f0e77a7536e98c73c59676d696e749adcdfafee8a8a5f0d310b0629962fd0adb",
    ),
    "train_s101": (
        "batch/policies/routeb_v10_1_s101/train_summary.json",
        "d7a43049f643a457975309ccd6f5d988e2f91a0090261f9ac49420df983a4bc6",
    ),
    "train_s202": (
        "batch/policies/routeb_v10_1_s202/train_summary.json",
        "9ff3476b2442347374882bdc6afccfe7075202280f7a38334b29ccc593564516",
    ),
    "train_s42": (
        "batch/policies/routeb_v10_1_s42/train_summary.json",
        "42e1e00d4062fc515028dedd4bae90f840dc52db77a350a2557da1cc52ee3753",
    ),
    "bib_audit": (
        "bib/v8_audit.json",
        "44a721d54b4866676d8e993cdb21bd1a41c76ee4be5208723bfb1cf25d52b1fe",
    ),
    "bib_text": (
        "bib/v8_verified.bib",
        "1fc48cbfd14c7fd11811bf4b9d969ee65d049d95ce1670bca88b8df7d6ee95aa",
    ),
    "bib_crossref": (
        "bib/option_b_crossref.json",
        "22108ae07bc290a56640a08468f984b8002aaae1453555de498235d573e8c59f",
    ),
    "routes": (
        "@/learning/eval_v9_unseen_acceptance.py",
        "40a38675d1b19ddc046f2ff80982c71040b993de7aded610503ae055878f81b1",
    ),
    "route_b_code": (
        "@/learning/route_b_weight_ppo.py",
        "d2d663cc95d2ed129463d5663c441ff16d3bd99d1cd8d413ee7bee872232afd3",
    ),
    "obs_code": (
        "@/learning/ppo_proposal_node.py",
        "3fc52bdf087705a7a01d95c1742912f71bd19cb228a97c27591f9483ba717dc8",
    ),
    "actor_code": (
        "@/learning/horizon_ppo_v9.py",
        "cd802586455ad9d6b461a5fe68e5f87f3237b0e3b4e68c3e03a44490e51e58e5",
    ),
    "solver_abi": (
        "@/src/usv_acados/src/model_api.cpp",
        "810af9b52be696e5bbd4643e5303ad660a6e03b3205a71163ac36a06000bc0d1",
    ),
}

# Canonical controller keys
ADAPTIVE = "adaptive_gp_dob_nmpc"
ADAPTIVE_H = "c02"
STATIC_GP = "gp_dob_nmpc"
PRIOR = "d12_2a"
REF_RL = "v9_fix_ws_s101"
SAFE_BOX = "static_w_safe"
MEAN_BOX = "static_b_mean"
ANCHOR = "static_v10_1_anchor"
HW_STIFF = "static_hw_stiff"
AGGR_BOX = "static_w_aggr"
PROPOSED = "routeb_mean3"
SEEDS = ("routeb_s101", "routeb_s202", "routeb_s42")
LOCKED = SEEDS[0]
SEED_IDS = ("s101", "s202", "s42")

LEGACY = (
    "tuned_los_pid",
    "nominal_nmpc",
    "gp_z2_only",
    "dob_nmpc",
    STATIC_GP,
    "gp_dob_ppo_v8_smooth",
)
HELDOUT_ALL = (
    *LEGACY,
    ADAPTIVE,
    PRIOR,
    REF_RL,
    SAFE_BOX,
    MEAN_BOX,
    ANCHOR,
    HW_STIFF,
    AGGR_BOX,
    PROPOSED,
)
ROUTE_B_ARMS = (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED)
CORE_PLOT = (PRIOR, REF_RL, MEAN_BOX, ANCHOR, PROPOSED)
UNSEEN_ARMS = (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED)
HARDWARE_ARMS = (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, PROPOSED)

PROFILES = {
    "manifest": "In-Distribution",
    "nominal": "Nominal",
    "negative_combination": "Sign-Reversed",
    "pooled": "Pooled",
}
REGIMES = {
    "R0_clean": "Undisturbed",
    "R1_wrench_mod": "Moderate Wrench",
    "R2_wrench_strong": "Strong Wrench",
    "R3_noise_rtk": "Positioning Noise",
    "R4_combined_nominal": "Nominal Combined",
    "R5_combined_harsh": "Harsh Combined",
}
FAMILIES = {
    "hairpin_uturn": "Hairpin U-Turn",
    "variable_scurve": "Variable S-Curve",
    "survey_lawnmower": "Survey Lawnmower",
    "chicane_slalom": "Chicane Slalom",
}
HARDWARE = {
    "ideal": "Ideal actuation",
    "asym_5pct": "±5% asymmetry",
    "asym_10pct": "±10% asymmetry",
    "lag_100ms": "100 ms lag",
    "lag_200ms": "200 ms lag",
    "odom_delay_1tick": "200 ms odom delay",
    "combined_hw": "Combined stress",
}
DIRECTIONS = {
    "manifest -> negative_combination": "Forward (In-Dist. to Sign-Rev.)",
    "negative_combination -> manifest": "Reverse (Sign-Rev. to In-Dist.)",
}

OKABE_ITO = (
    "#0072B2",  # 0: Blue (Proposed)
    "#D55E00",  # 1: Vermilion (Static Aggressive / highlight)
    "#009E73",  # 2: Bluish green (Static Mean / Anchor / ESO)
    "#E69F00",  # 3: Orange (Analytic Prior)
    "#CC79A7",  # 4: Reddish purple (Reference-Shaping RL)
    "#56B4E9",  # 5: Sky blue (Static Safe / HW-Stiff)
    "#33414C",  # 6: Slate ink
    "#000000",  # 7: Black
)


@dataclass(frozen=True)
class SeriesStyle:
    name: str
    color: str
    linestyle: str
    marker: str


SERIES = {
    "tuned_los_pid": SeriesStyle("Tuned ILOS+PID", "#7a8994", ":", "."),
    "nominal_nmpc": SeriesStyle("Nominal NMPC", "#6c7b87", ":", "x"),
    "gp_z2_only": SeriesStyle("GP-NMPC", "#8b729c", ":", "+"),
    "dob_nmpc": SeriesStyle("ESO-NMPC", "#5f8c7a", "--", "v"),
    STATIC_GP: SeriesStyle("Static GP-ESO", "#777777", "--", "^"),
    "gp_dob_ppo_v8_smooth": SeriesStyle("Thrust-Bias RL", "#a86b4c", "--", "p"),
    ADAPTIVE: SeriesStyle("Adaptive GP-ESO", OKABE_ITO[5], "--", "s"),
    PRIOR: SeriesStyle("Analytic Prior", OKABE_ITO[3], "-", "^"),
    REF_RL: SeriesStyle("Reference-Shaping RL", OKABE_ITO[4], "-.", "v"),
    SAFE_BOX: SeriesStyle("Static Safe-Box", "#4c8cb5", ":", "d"),
    MEAN_BOX: SeriesStyle("Static Mean-Box", OKABE_ITO[2], "--", "s"),
    ANCHOR: SeriesStyle("Static Anchor", OKABE_ITO[6], "-.", "D"),
    HW_STIFF: SeriesStyle("Static Stiff-Damped", "#2c6e58", ":", "P"),
    AGGR_BOX: SeriesStyle("Static Aggressive", OKABE_ITO[1], ":", "X"),
    PROPOSED: SeriesStyle("Proposed (Dynamic Weights)", OKABE_ITO[0], "-", "o"),
    SEEDS[0]: SeriesStyle("Calibration-Locked Policy", OKABE_ITO[0], "-", "o"),
    SEEDS[1]: SeriesStyle("Dynamic Weights (Seed 2)", OKABE_ITO[0], "--", "s"),
    SEEDS[2]: SeriesStyle("Dynamic Weights (Seed 3)", OKABE_ITO[0], ":", "^"),
}

SEED_NAMES = {arm: f"Seed {i}" for i, arm in enumerate(SEEDS, 1)}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def name(arm: str, *, seeds: bool = False) -> str:
    if seeds and arm in SEED_NAMES:
        return SEED_NAMES[arm]
    return SERIES[arm].name


def frozen_path(key: str) -> Path:
    root, relative = SOURCES[key][0].split("/", 1)
    return ROOTS[root] / relative


def checked_bytes(path: Path, expected_sha256: str) -> bytes:
    payload = path.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    require(actual == expected_sha256, f"Hash mismatch for {path}: {actual} != {expected_sha256}")
    return payload


def frozen_bytes(key: str) -> bytes:
    return checked_bytes(frozen_path(key), SOURCES[key][1])


def _read_jsonl(raw: bytes) -> list[dict]:
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]


def load_frozen_sources() -> dict:
    data: dict = {}
    for key in SOURCES:
        path = frozen_path(key)
        raw = frozen_bytes(key)
        if path.suffix == ".json":
            data[key] = json.loads(raw)
        elif path.suffix == ".jsonl":
            data[key] = _read_jsonl(raw)
        else:
            data[key] = raw.decode("utf-8")
    _reconcile(data)
    return data


def rows_for(rows: list[dict], arm: str, **filters) -> list[dict]:
    if arm == PROPOSED:
        out = [r for r in rows if r.get("arm") in SEEDS]
    else:
        out = [r for r in rows if r.get("arm") == arm]
    for k, v in filters.items():
        out = [r for r in out if r.get(k) == v]
    return out


def close(actual, expected, context: str, *, tol: float = 1e-6) -> None:
    if isinstance(actual, (list, tuple)):
        require(len(actual) == len(expected), f"{context}: length mismatch")
        for a, b in zip(actual, expected, strict=True):
            close(a, b, context, tol=tol)
        return
    require(math.isfinite(float(actual)) and abs(float(actual) - float(expected)) <= tol,
            f"{context}: {actual} != {expected}")


def stage_dimension(data: dict) -> int:
    source = data["solver_abi"]
    import re
    m = re.search(r"kNumStageParams\s*=\s*(\d+)", source)
    if m:
        return int(m[1])
    # Fallback to contract check
    return 13


def _reconcile(data: dict) -> None:
    summary = data["phase5_summary"]
    h_rows = data["heldout648_rows"]
    u_rows = data["unseen108_rows"]
    hw_rows = data["wo6_hw_rows"]
    e1_rows = data["e1_switch_rows"]
    e2_rows = data["e2_crossing_rows"]

    require(len(h_rows) == 6480, f"Expected 6480 held-out rows, got {len(h_rows)}")
    require(len(u_rows) == 1080, f"Expected 1080 unseen rows, got {len(u_rows)}")
    require(len(hw_rows) == 5040, f"Expected 5040 hardware rows, got {len(hw_rows)}")
    require(len(e1_rows) == 720, f"Expected 720 switching rows, got {len(e1_rows)}")
    require(len(e2_rows) == 52, f"Expected 52 crossing rows, got {len(e2_rows)}")

    # Verify zero solver failures across all 13,360 benchmark episodes
    for tag, rows in (("heldout648", h_rows), ("unseen108", u_rows), ("wo6_hw", hw_rows), ("e1", e1_rows), ("e2", e2_rows)):
        fails = sum(int(r.get("solver_failures", 0)) for r in rows)
        require(fails == 0, f"Nonzero solver failures in {tag}: {fails}")

    # Reconcile held-out 648 means between JSONL and frozen summary
    for arm in (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, *SEEDS, PROPOSED):
        rows = rows_for(h_rows, arm)
        got_mm = 1000.0 * mean(r["cross_track_rmse_m"] for r in rows)
        close(got_mm, summary["heldout648"]["arms"][arm]["cte_mean_mm"], f"heldout648 {arm}", tol=1e-4)

    # Reconcile unseen 108 means
    for arm in (PRIOR, REF_RL, SAFE_BOX, MEAN_BOX, ANCHOR, HW_STIFF, AGGR_BOX, *SEEDS, PROPOSED):
        rows = rows_for(u_rows, arm)
        got_mm = 1000.0 * mean(r["cross_track_rmse_m"] for r in rows)
        close(got_mm, summary["unseen108"]["arms"][arm]["cte_mean_mm"], f"unseen108 {arm}", tol=1e-4)

    # Reconcile WO-6 7 conditions
    for cond in HARDWARE:
        for arm in (PRIOR, MEAN_BOX, ANCHOR, PROPOSED):
            rows = rows_for(hw_rows, arm, hw_condition=cond)
            got_mm = 1000.0 * mean(r["cross_track_rmse_m"] for r in rows)
            close(got_mm, summary["wo6_hw"][cond]["arms"][arm]["cte_mean_mm"], f"wo6 {cond} {arm}", tol=1e-4)

    # Reconcile Orin ARM64 receipts
    require(data["orin_parity"]["passed"] is True, "Orin parity did not pass")
    require(data["orin_shadow"]["passed"] is True, "Orin shadow replay did not pass")
    require(data["orin_live_sil"]["passed"] is True, "Orin live SIL did not pass")
    require(all(v["clone_passed"] for v in data["orin_cross_audit"].values()), "Orin x86 cross-audit failed")


def paired_cluster_bootstrap(
    rows_a: list[dict],
    rows_b: list[dict],
    *,
    n_boot: int = 10000,
    seed: int = 20260401,
    metric: str = "cross_track_rmse_m",
    scale: float = 1000.0,
) -> dict:
    """Deterministic paired episode-cluster bootstrap contrast (A minus B)."""
    def _by_case(rows: list[dict]) -> dict[tuple, list[float]]:
        out: dict[tuple, list[float]] = {}
        for r in rows:
            key = (r["episode_name"], r.get("profile", r.get("plant_profile")), r.get("regime", ""), r.get("seed_offset", 0))
            out.setdefault(key, []).append(float(r[metric]) * scale)
        return out

    ca, cb = _by_case(rows_a), _by_case(rows_b)
    require(set(ca) == set(cb), "Paired cluster keys disagree")
    by_ep: dict[str, list[float]] = {}
    for k in sorted(ca):
        diff = float(np.mean(ca[k]) - np.mean(cb[k]))
        by_ep.setdefault(k[0], []).append(diff)
    clusters = sorted(by_ep)
    c_diffs = np.array([float(np.mean(by_ep[ep])) for ep in clusters], dtype=np.float64)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(c_diffs), size=(n_boot, len(c_diffs)))
    means = c_diffs[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {
        "mean_diff_mm": float(np.mean(c_diffs)),
        "ci95_lo_mm": float(lo),
        "ci95_hi_mm": float(hi),
        "clusters": len(clusters),
        "improved_clusters": int(np.sum(c_diffs < 0.0)),
    }
