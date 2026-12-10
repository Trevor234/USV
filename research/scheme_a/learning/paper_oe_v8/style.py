"""Shared artwork styles and read-only inputs for the v8 paper."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKDIR = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_oe_paper_v8_work"
)
PAPER_DIR = WORKDIR / "paper_oe_v8"
GATE3_DIR = WORKDIR / "phase_c_ppo_v8/gate3_final"
TECTONIC = WORKDIR / "tools/tectonic"
NATIVE_DIR = REPO_ROOT / "research/scheme_a/src/usv_research_safety_cpp"
CONTRACT_PATH = NATIVE_DIR / "model/contract_controlled_sim_energy_v2.json"
CONTRACT_SHA256 = "bf413e6903cf59e8b9def3157d78c6edc223b474c3ee93974a492888016c2452"
SOURCE_PATHS = {
    "calibration": WORKDIR / "phase_c_ppo_v8/v8_calibration_selection.json",
    "suite_ab": GATE3_DIR / "suite_ab_summary.json",
    "pareto": WORKDIR / "phase_b_gate2/pareto_sweep_heldout.json",
    "ros2": GATE3_DIR / "ros2_108_summary.json",
    "case_study": GATE3_DIR / "case_study/case_study_summary.json",
}
SMOOTH_GATE_PATH = NATIVE_DIR / "src/p1_smooth_gate.hpp"

SINGLE_COL_W = 3.54
DOUBLE_COL_W = 7.28

# Okabe and Ito, Color Universal Design (https://jfly.uni-koeln.de/color/).
OKABE_ITO = {
    "black": "#000000",
    "orange": "#E69F00",
    "sky_blue": "#56B4E9",
    "bluish_green": "#009E73",
    "yellow": "#F0E442",
    "blue": "#0072B2",
    "vermilion": "#D55E00",
    "reddish_purple": "#CC79A7",
}


@dataclass(frozen=True)
class SeriesStyle:
    name: str
    color: str
    marker: str
    linestyle: str


BASELINE = "gp_dob_nmpc"
NO_GATE = "gp_dob_ppo_v8_nogate"
SMOOTH = "gp_dob_ppo_v8_smooth"
ENSEMBLE = "five_seed_ensemble"

SERIES_STYLES = {
    "tuned_los_pid": SeriesStyle("Tuned LOS+PID", OKABE_ITO["black"], "x", ":"),
    "nominal_nmpc": SeriesStyle("Nominal NMPC", OKABE_ITO["orange"], "s", "--"),
    "dob_nmpc": SeriesStyle("DOB-NMPC", OKABE_ITO["sky_blue"], "v", "-."),
    "gp_z2_only": SeriesStyle("GP-NMPC", OKABE_ITO["reddish_purple"], "D", ":"),
    BASELINE: SeriesStyle("GP+DOB-NMPC", OKABE_ITO["blue"], "o", "-"),
    NO_GATE: SeriesStyle("s404 (no-gate)", OKABE_ITO["vermilion"], "^", "--"),
    SMOOTH: SeriesStyle("s404 (smooth-gate)", OKABE_ITO["bluish_green"], "P", "-"),
    ENSEMBLE: SeriesStyle("Five-seed ensemble", OKABE_ITO["yellow"], "*", "-."),
    "E0_base": SeriesStyle("E0 base", OKABE_ITO["black"], "<", ":"),
    "E2_current": SeriesStyle("E2 current", OKABE_ITO["orange"], ">", "--"),
    "E2_v2": SeriesStyle("E2 v2", OKABE_ITO["blue"], "h", "-"),
}


def apply_oe_style() -> None:
    """Set print defaults before creating a figure at its intended column width."""
    from matplotlib import rcParams

    rcParams.update({
        "figure.figsize": (SINGLE_COL_W, 2.6),
        "figure.dpi": 150,
        "savefig.dpi": 300,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "font.family": "sans-serif",
        "font.sans-serif": ["DejaVu Sans", "Liberation Sans"],
        "font.serif": ["STIXGeneral", "DejaVu Serif"],
        "mathtext.fontset": "stix",
        "font.size": 9,
        "axes.labelsize": 9,
        "axes.titlesize": 10,
        "xtick.labelsize": 8,
        "ytick.labelsize": 8,
        "legend.fontsize": 8,
        "legend.title_fontsize": 8,
        "legend.frameon": False,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.axisbelow": True,
        "axes.grid": True,
        "axes.grid.axis": "y",
        "grid.color": "#D0D0D0",
        "grid.linewidth": 0.5,
        "grid.alpha": 0.65,
        "lines.linewidth": 1.25,
        "lines.markersize": 4.5,
        "lines.markeredgecolor": "#333333",
        "lines.markeredgewidth": 0.5,
    })


def load_frozen_sources() -> dict:
    """Read the paper's fixed input set and verify the embedded Phase B sweep."""
    from closed_loop_metrics import sha256_file
    from eval_robustness_ablation import (
        CALIBRATED_WF_ESO, NEGATIVE_PLANT_SCALES, NOISE_PRESETS, REGIMES, WRENCH_PRESETS,
    )

    digest = sha256_file(CONTRACT_PATH)
    if digest != CONTRACT_SHA256:
        raise ValueError(f"{CONTRACT_PATH.name} SHA-256 mismatch: {digest}")

    data = {
        key: json.loads(path.read_text(encoding="utf-8"))
        for key, path in {"contract": CONTRACT_PATH, **SOURCE_PATHS}.items()
    }
    pareto = data["suite_ab"]["phase_b_pareto"]
    sweep_path = SOURCE_PATHS["pareto"]
    archived_sweep = next(row for row in pareto["sources"] if Path(row["path"]).name == sweep_path.name)
    if sha256_file(sweep_path) != archived_sweep["sha256"] or data["pareto"]["rows"] != pareto["sweep_rows"]:
        raise ValueError("Phase B held-out sweep disagrees with the frozen Suite A/B summary")

    primary = data["calibration"]["primary"]
    suite_metadata = data["suite_ab"]["metadata"]
    audit_config = data["ros2"]["configuration"]
    lock = tuple(primary[k] for k in ("seed", "checkpoint", "lambda_pi", "gate_mode"))
    if lock != tuple(suite_metadata[k] for k in ("primary_seed", "checkpoint", "lambda_pi", "gate_mode")):
        raise ValueError("Suite A/B policy disagrees with the calibration lock")
    audit_primary = audit_config["primary"]
    if any(audit_primary[k] != primary[k] for k in ("seed", "checkpoint", "lambda_pi")):
        raise ValueError("ROS 2 audit policy disagrees with the calibration lock")
    if any(binding != digest for binding in (
        data["calibration"]["metadata"]["contract"]["sha256"],
        data["pareto"]["metadata"]["artifacts"]["contract"]["sha256"],
        audit_config["contract_sha256"],
        data["case_study"]["metadata"]["contract"]["sha256"],
    )):
        raise ValueError("An input refers to a different Energy v2 contract")

    text = SMOOTH_GATE_PATH.read_text(encoding="utf-8")
    body = text.split("struct SmoothGateConfig", 1)[1].split("};", 1)[0]
    gate = {key: float(value) for key, value in re.findall(r"(\w+)\s*=\s*([0-9.]+)[,;]", body)}
    gate["near_stages"] = int(gate["near_stages"])
    return {
        **data,
        "smooth_gate": gate,
        "wf_eso": dict(CALIBRATED_WF_ESO),
        "wrench_presets": {key: dict(values) for key, values in WRENCH_PRESETS.items()},
        "noise_presets": dict(NOISE_PRESETS),
        "regimes": dict(REGIMES),
        "negative_plant_scales": dict(NEGATIVE_PLANT_SCALES),
    }
