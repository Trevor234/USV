#!/usr/bin/env python3
"""Train Route B (v10) Safe-Box Dynamic NMPC Weight-Modulation Z2-Equivariant PPO."""
from __future__ import annotations

import os

for _var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ[_var] = "1"

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
import math
from pathlib import Path
import time
from typing import Any

import numpy as np
import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import BaseCallback
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import SubprocVecEnv

from calibrate_phase_b import E2_V2
from eval_robustness_ablation import GP_POOLED
from probe_route_b_weight_pareto import HW_CONDITIONS, VAL_SCHEDULE
from route_b_weight_ppo import (
    ACTION_PARITY_BY_MODE,
    MODE_PURE_4D,
    ROUTE_B_MODES,
    EquivariantRouteBPolicy,
    RouteBFusionEnv,
    RouteBPolicySnapshot,
    SymmetricVecNormalizeV4,
    WeightBoxConfig,
    export_route_b_policy_snapshot,
)

DEFAULT_OUT_ROOT = Path(__file__).resolve().parents[3] / "build" / "rl_models_v10_routeb"


def linear_floor_schedule(initial_lr: float, floor_frac: float = 0.1):
    init = float(initial_lr)
    floor = float(floor_frac)

    def _schedule(progress_remaining: float) -> float:
        return init * max(floor, float(progress_remaining))

    return _schedule


def make_route_b_env(
    seed: int,
    rank: int = 0,
    eval_schedule: list[tuple[str, str, str, int]] | None = None,
    **env_kwargs,
):
    def _init():
        env = RouteBFusionEnv(
            contract_path=E2_V2,
            gp_snapshot=GP_POOLED,
            eval_schedule=eval_schedule,
            **env_kwargs,
        )
        env.reset(seed=seed + rank)
        return Monitor(env)

    return _init


def evaluate_route_b_panel_parallel(
    eval_vec: SymmetricVecNormalizeV4,
    model=None,
    *,
    const_action: np.ndarray | None = None,
    hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
) -> dict[str, Any]:
    """Evaluate all 9 VAL_SCHEDULE episodes in parallel across 9 SubprocVecEnv workers."""
    eval_vec.training = False
    eval_vec.norm_reward = False
    n_envs = int(eval_vec.num_envs)
    assert n_envs == len(VAL_SCHEDULE), f"Expected {len(VAL_SCHEDULE)} eval envs, got {n_envs}"

    by_hw: dict[str, Any] = {}
    by_hw_regime: dict[str, dict[str, Any]] = {}
    weight_trace_by_slice: dict[str, dict[str, float]] = {}
    bucket_step_rewards: dict[tuple[str, str, bool], list[float]] = {}

    dt_s = float(eval_vec.get_attr("dt", indices=0)[0])

    for hw_name in hw_names:
        eval_vec.env_method("set_forced_hw", HW_CONDITIONS[hw_name])
        eval_vec.env_method("reset_eval_cycle")
        obs = eval_vec.reset()

        finished = [False] * n_envs
        ct2 = [[] for _ in range(n_envs)]
        u_hist = [[] for _ in range(n_envs)]
        qct_hist = [[] for _ in range(n_envs)]
        qpsi_hist = [[] for _ in range(n_envs)]
        rd_hist = [[] for _ in range(n_envs)]
        rho_hist = [[] for _ in range(n_envs)]
        rew_sum = [0.0] * n_envs
        prog_last = [0.0] * n_envs
        fail_cnt = [0] * n_envs
        reg_label = [""] * n_envs

        while not all(finished):
            if model is not None:
                actions, _ = model.predict(obs, deterministic=True)
            else:
                assert const_action is not None
                actions = np.repeat(const_action[None, :], n_envs, axis=0)
            obs, rewards, dones, infos = eval_vec.step(actions)
            for i in range(n_envs):
                if finished[i]:
                    continue
                info = infos[i]
                raw_r = float(info.get("raw_reward", rewards[i]))
                rew_sum[i] += raw_r
                ct2[i].append(float(info["e_ct"]) ** 2)
                u_hist[i].append(np.asarray(info["u_applied"], dtype=np.float64))
                qct_hist[i].append(float(info["q_ct"]))
                qpsi_hist[i].append(float(info["q_psi"]))
                rd_hist[i].append(float(info["rd"]))
                rho_hist[i].append(float(info["rho_eso"]))
                prog_last[i] = float(info.get("traveled_s", prog_last[i]))
                fail_cnt[i] += int(not info.get("solver_ok", True))
                reg_label[i] = f"{info['wrench_level']}_{info['noise_level']}"
                bkey = (str(info["wrench_level"]), str(info["noise_level"]), bool(info["hw_dr_active"]))
                bucket_step_rewards.setdefault(bkey, []).append(raw_r)
                if dones[i]:
                    finished[i] = True

        ep_rows: list[dict[str, Any]] = []
        for i in range(n_envs):
            u_mat = np.asarray(u_hist[i], dtype=np.float64)
            du = np.diff(u_mat, axis=0) if len(u_mat) >= 2 else np.zeros((1, 2))
            ddu = np.diff(du, axis=0) if len(du) >= 2 else np.zeros((1, 2))
            tv_n = float(np.mean(0.5 * np.sum(np.abs(du), axis=1)))
            jerk_n = float(np.mean(0.5 * np.sum(np.abs(ddu), axis=1)))
            e_per_m = float(np.sum(np.square(u_mat)) * dt_s) / max(prog_last[i], 1.0)
            ep_rows.append(
                {
                    "regime": reg_label[i],
                    "cte_mm": float(np.sqrt(np.mean(ct2[i])) * 1000.0),
                    "peak_mm": float(np.sqrt(np.max(ct2[i])) * 1000.0),
                    "tv_n": tv_n,
                    "jerk_n": jerk_n,
                    "e_per_m": e_per_m,
                    "progress_m": prog_last[i],
                    "raw_reward": rew_sum[i],
                    "solver_failures": fail_cnt[i],
                    "q_ct_mean": float(np.mean(qct_hist[i])),
                    "q_psi_mean": float(np.mean(qpsi_hist[i])),
                    "rd_mean": float(np.mean(rd_hist[i])),
                    "rho_mean": float(np.mean(rho_hist[i])),
                }
            )

        def _agg(sub: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "n": len(sub),
                "cte_mm": float(np.mean([r["cte_mm"] for r in sub])),
                "peak_mm": float(np.mean([r["peak_mm"] for r in sub])),
                "tv_n": float(np.mean([r["tv_n"] for r in sub])),
                "jerk_n": float(np.mean([r["jerk_n"] for r in sub])),
                "e_per_m": float(np.mean([r["e_per_m"] for r in sub])),
                "progress_m": float(np.mean([r["progress_m"] for r in sub])),
                "raw_reward": float(np.mean([r["raw_reward"] for r in sub])),
                "solver_failures": int(sum(r["solver_failures"] for r in sub)),
                "q_ct_mean": float(np.mean([r["q_ct_mean"] for r in sub])),
                "q_psi_mean": float(np.mean([r["q_psi_mean"] for r in sub])),
                "rd_mean": float(np.mean([r["rd_mean"] for r in sub])),
                "rho_mean": float(np.mean([r["rho_mean"] for r in sub])),
            }

        by_hw[hw_name] = _agg(ep_rows)
        by_hw_regime[hw_name] = {}
        for reg in ("W0_N0", "W0_N2", "W2_N2"):
            sub = [r for r in ep_rows if r["regime"] == reg]
            if sub:
                agg_s = _agg(sub)
                by_hw_regime[hw_name][reg] = agg_s
                weight_trace_by_slice[f"{hw_name}:{reg}"] = {
                    "cte_mm": agg_s["cte_mm"],
                    "tv_n": agg_s["tv_n"],
                    "e_per_m": agg_s["e_per_m"],
                    "raw_reward": agg_s["raw_reward"],
                    "q_ct_mean": agg_s["q_ct_mean"],
                    "q_psi_mean": agg_s["q_psi_mean"],
                    "rd_mean": agg_s["rd_mean"],
                    "rho_mean": agg_s["rho_mean"],
                }

    pareto_score = float(np.mean([by_hw[h]["raw_reward"] for h in hw_names]))
    return {
        "pareto_score": float(pareto_score),
        "by_hw": by_hw,
        "by_hw_regime": by_hw_regime,
        "weight_trace_by_slice": weight_trace_by_slice,
        "_bucket_step_rewards": bucket_step_rewards,
    }


def estimate_bucket_reward_stats(
    eval_vec: SymmetricVecNormalizeV4,
    *,
    mode: str,
    weight_box: WeightBoxConfig,
    hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
) -> tuple[dict[tuple[str, str, bool], float], dict[tuple[str, str, bool], float]]:
    """Compute per-(wrench, noise, hw) step-reward mean & std under interior anchor in parallel."""
    act_dim = int(ACTION_PARITY_BY_MODE[mode].size)
    anchor_act = np.zeros(act_dim, dtype=np.float32)
    anchor_act[:4] = weight_box.init_weight_action().astype(np.float32)
    res = evaluate_route_b_panel_parallel(
        eval_vec, model=None, const_action=anchor_act, hw_names=hw_names,
    )
    buckets = res["_bucket_step_rewards"]
    offsets: dict[tuple[str, str, bool], float] = {}
    scales: dict[tuple[str, str, bool], float] = {}
    for k, vals in buckets.items():
        arr = np.asarray(vals, dtype=np.float64)
        offsets[k] = float(np.mean(arr))
        scales[k] = float(max(0.10, np.std(arr)))
    for hw_flag in (False, True):
        offsets[("W1", "N1", hw_flag)] = 0.5 * (
            offsets.get(("W0", "N0", hw_flag), 0.0) + offsets.get(("W2", "N2", hw_flag), 0.0)
        )
        scales[("W1", "N1", hw_flag)] = float(
            math.sqrt(
                scales.get(("W0", "N0", hw_flag), 0.25) * scales.get(("W2", "N2", hw_flag), 1.0)
            )
        )
    return offsets, scales


class RouteBTrainCallback(BaseCallback):
    """Anneals exploration log_std and evaluates in parallel to save best_pareto checkpoint."""

    def __init__(
        self,
        *,
        train_vec: SymmetricVecNormalizeV4,
        eval_vec: SymmetricVecNormalizeV4,
        out_dir: Path,
        mode: str,
        weight_box: WeightBoxConfig,
        total_steps: int,
        eval_freq: int,
        log_std_start: float,
        log_std_end: float,
        seed: int,
        eval_hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
    ) -> None:
        super().__init__(verbose=0)
        self.train_vec = train_vec
        self.eval_vec = eval_vec
        self.out_dir = out_dir
        self.mode = mode
        self.weight_box = weight_box
        self.total_steps = int(total_steps)
        self.eval_freq = int(eval_freq)
        self.log_std_start = float(log_std_start)
        self.log_std_end = float(log_std_end)
        self.seed = int(seed)
        self.eval_hw_names = tuple(eval_hw_names)
        self.best_score = -float("inf")
        self.history: list[dict[str, Any]] = []
        self._next_eval = self.eval_freq

    def _on_rollout_start(self) -> None:
        frac = min(1.0, max(0.0, self.num_timesteps / max(1, self.total_steps)))
        target_log_std = self.log_std_start + frac * (self.log_std_end - self.log_std_start)
        with torch.no_grad():
            self.model.policy.log_std.clamp_(max=float(target_log_std))

    def _on_step(self) -> bool:
        if self.num_timesteps < self._next_eval:
            return True
        self._next_eval += self.eval_freq
        self.eval_vec.obs_rms.mean = self.train_vec.obs_rms.mean.copy()
        self.eval_vec.obs_rms.var = self.train_vec.obs_rms.var.copy()
        self.eval_vec.obs_rms.count = float(self.train_vec.obs_rms.count)

        res = evaluate_route_b_panel_parallel(self.eval_vec, self.model, hw_names=self.eval_hw_names)
        res.pop("_bucket_step_rewards", None)
        res["step"] = int(self.num_timesteps)
        res["log_std"] = [float(x) for x in self.model.policy.log_std.detach().cpu().tolist()]
        self.history.append(res)

        hi = res["by_hw"]["ideal"]
        hw = res["by_hw"]["combined_hw"]
        r0 = res["by_hw_regime"]["ideal"]["W0_N0"]
        r3_hw = res["by_hw_regime"]["combined_hw"]["W0_N2"]
        r5_id = res["by_hw_regime"]["ideal"]["W2_N2"]
        r5_hw = res["by_hw_regime"]["combined_hw"]["W2_N2"]
        print(
            f"[step={self.num_timesteps:7d}] score={res['pareto_score']:7.2f} | "
            f"ideal={hi['cte_mm']:5.2f}mm (R0={r0['cte_mm']:4.1f} R5={r5_id['cte_mm']:5.1f} tv={hi['tv_n']:.2f}) | "
            f"HW={hw['cte_mm']:5.2f}mm (R3={r3_hw['cte_mm']:4.1f} R5={r5_hw['cte_mm']:5.1f} tv={hw['tv_n']:.2f} E/m={hw['e_per_m']:5.1f}) | "
            f"Qct(R0/HW_R3/R5)={r0['q_ct_mean']:.0f}/{r3_hw['q_ct_mean']:.0f}/{r5_id['q_ct_mean']:.0f} "
            f"Rd(R0/HW_R3/HW_R5)={r0['rd_mean']:.2f}/{r3_hw['rd_mean']:.2f}/{r5_hw['rd_mean']:.2f}",
            flush=True,
        )
        total_fails = sum(int(v["solver_failures"]) for v in res["by_hw"].values())
        if res["pareto_score"] > self.best_score and total_fails == 0:
            self.best_score = res["pareto_score"]
            best_dir = self.out_dir / "best_pareto"
            best_dir.mkdir(parents=True, exist_ok=True)
            self.model.save(str(best_dir / "model"))
            self.train_vec.save(str(best_dir / "vecnormalize.pkl"))
            export_route_b_policy_snapshot(
                self.model,
                self.train_vec,
                best_dir / "route_b_policy.json",
                mode=self.mode,
                weight_box=self.weight_box,
                metadata={
                    "seed": self.seed,
                    "step": int(self.num_timesteps),
                    "pareto_score": res["pareto_score"],
                    "val_summary": res["by_hw"],
                },
            )
            (best_dir / "eval_report.json").write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preset", choices=("v10", "v10_1"), default="v10")
    parser.add_argument("--mode", choices=ROUTE_B_MODES, default=MODE_PURE_4D)
    parser.add_argument("--seed", type=int, default=101)
    parser.add_argument("--total-steps", type=int, default=184_320)
    parser.add_argument("--n-envs", type=int, default=10)
    parser.add_argument("--n-steps", type=int, default=64)
    parser.add_argument("--batch-size", type=int, default=160)
    parser.add_argument("--n-epochs", type=int, default=8)
    parser.add_argument("--lr", type=float, default=3.0e-4)
    parser.add_argument("--gamma", type=float, default=0.95)
    parser.add_argument("--gae-lambda", type=float, default=0.90)
    parser.add_argument("--log-std-init", type=float, default=-0.55)
    parser.add_argument("--log-std-end", type=float, default=-2.0)
    parser.add_argument("--eval-freq", type=int, default=35_840)
    parser.add_argument("--hw-dr-prob", type=float, default=0.50)
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()

    out_dir = args.out_dir or (DEFAULT_OUT_ROOT / f"{args.mode}_{args.preset}_s{args.seed}")
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    if args.preset == "v10_1":
        # v10.1: High-stiffness interior anchor (550/12.5/1.45/0.945), tightened Pareto box inside
        # C++ protocol bounds [50,800]x[5,100]x[0.20,3.00], full WO-6 HW DR envelope, rebalanced
        # CTE + corridor-tail + smoothness reward, and 3-condition (ideal/lag_200ms/combined_hw) selection.
        weight_box = WeightBoxConfig(
            q_ct_min=280.0, q_ct_max=720.0,
            q_psi_min=8.0, q_psi_max=32.0,
            rd_min=0.55, rd_max=1.85,
            rho_eso_min=0.88, rho_eso_max=0.99,
            init_q_ct=550.0, init_q_psi=12.5, init_rd=1.45, init_rho_eso=0.945,
            max_delta_action=0.45,
        )
        reward_kw = dict(
            cte_weight=300.0,
            corridor_thresh_m=0.22,
            corridor_hinge_weight=260.0,
            tv_weight=0.022,
            jerk_weight=0.030,
            energy_weight=0.0012,
        )
        hw_dr_kw = dict(
            hw_dr_max_odom_delay_ticks=1,
            hw_dr_max_actuator_lag_s=0.20,
            hw_dr_thrust_scale_jitter=0.10,
        )
        eval_hw_names: tuple[str, ...] = ("ideal", "lag_200ms", "combined_hw")
    else:
        weight_box = WeightBoxConfig()
        reward_kw = {}
        hw_dr_kw = {}
        eval_hw_names = ("ideal", "combined_hw")

    t0 = time.perf_counter()
    print(f"=== Route B Training: preset={args.preset}, mode={args.mode}, seed={args.seed}, total_steps={args.total_steps}, n_envs={args.n_envs} ===", flush=True)

    eval_env_kwargs = dict(
        mode=args.mode,
        weight_box=weight_box,
        hw_dr_prob=0.0,
        regime_reward_offsets=None,
        regime_reward_scales=None,
        **reward_kw,
    )

    with ExitStack() as stack:
        # 9-worker parallel eval vec: each worker owns exactly 1 of the 9 VAL_SCHEDULE episodes!
        raw_eval = SubprocVecEnv(
            [
                make_route_b_env(
                    args.seed * 100 + 99,
                    rank=idx,
                    eval_schedule=[VAL_SCHEDULE[idx]],
                    **eval_env_kwargs,
                )
                for idx in range(len(VAL_SCHEDULE))
            ]
        )
        stack.callback(raw_eval.close)
        eval_vec = SymmetricVecNormalizeV4(raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0, training=False)

        print("Estimating per-(wrench, noise, hw) reward mean & std under interior anchor (parallel)...", flush=True)
        offsets, scales = estimate_bucket_reward_stats(
            eval_vec, mode=args.mode, weight_box=weight_box, hw_names=eval_hw_names,
        )
        print("Offsets:", {f"{k[0]}_{k[1]}_hw{int(k[2])}": round(v, 4) for k, v in sorted(offsets.items())}, flush=True)
        print("Scales :", {f"{k[0]}_{k[1]}_hw{int(k[2])}": round(v, 4) for k, v in sorted(scales.items())}, flush=True)

        train_env_kwargs = dict(
            mode=args.mode,
            weight_box=weight_box,
            hw_dr_prob=args.hw_dr_prob,
            regime_reward_offsets=offsets,
            regime_reward_scales=scales,
            **reward_kw,
            **hw_dr_kw,
        )
        raw_train = SubprocVecEnv(
            [make_route_b_env(args.seed * 100, rank=i, **train_env_kwargs) for i in range(args.n_envs)]
        )
        stack.callback(raw_train.close)
        train_vec = SymmetricVecNormalizeV4(raw_train, norm_obs=True, norm_reward=False, clip_obs=10.0, gamma=args.gamma)

        act_dim = int(ACTION_PARITY_BY_MODE[args.mode].size)
        init_bias = [0.0] * act_dim
        init_bias[:4] = weight_box.init_weight_action().tolist()

        model = PPO(
            EquivariantRouteBPolicy,
            train_vec,
            learning_rate=linear_floor_schedule(args.lr, floor_frac=0.10),
            n_steps=args.n_steps,
            batch_size=args.batch_size,
            n_epochs=args.n_epochs,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            clip_range=0.20,
            ent_coef=0.0,
            vf_coef=0.5,
            max_grad_norm=0.5,
            seed=args.seed,
            device="cpu",
            policy_kwargs={
                "route_b_mode": args.mode,
                "init_action_bias": init_bias,
                "log_std_init": args.log_std_init,
                "net_arch": {"pi": [64, 64], "vf": [64, 64]},
                "activation_fn": torch.nn.Tanh,
            },
            verbose=0,
        )

        # Warm up obs_rms slightly via reset and evaluate step-0 interior anchor!
        eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
        eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
        eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
        step0_eval = evaluate_route_b_panel_parallel(eval_vec, model, hw_names=eval_hw_names)
        step0_eval.pop("_bucket_step_rewards", None)
        print(
            f"[step=      0] score={step0_eval['pareto_score']:7.2f} | "
            f"ideal={step0_eval['by_hw']['ideal']['cte_mm']:5.2f}mm tv={step0_eval['by_hw']['ideal']['tv_n']:.2f} | "
            f"HW={step0_eval['by_hw']['combined_hw']['cte_mm']:5.2f}mm tv={step0_eval['by_hw']['combined_hw']['tv_n']:.2f} "
            f"E/m={step0_eval['by_hw']['combined_hw']['e_per_m']:5.1f}",
            flush=True,
        )

        cb = RouteBTrainCallback(
            train_vec=train_vec,
            eval_vec=eval_vec,
            out_dir=out_dir,
            mode=args.mode,
            weight_box=weight_box,
            total_steps=args.total_steps,
            eval_freq=args.eval_freq,
            log_std_start=args.log_std_init,
            log_std_end=args.log_std_end,
            seed=args.seed,
            eval_hw_names=eval_hw_names,
        )
        model.learn(total_timesteps=args.total_steps, callback=cb, progress_bar=False)

        final_dir = out_dir / "final"
        final_dir.mkdir(parents=True, exist_ok=True)
        model.save(str(final_dir / "model"))
        train_vec.save(str(final_dir / "vecnormalize.pkl"))
        snap_path = export_route_b_policy_snapshot(
            model,
            train_vec,
            final_dir / "route_b_policy.json",
            mode=args.mode,
            weight_box=weight_box,
            metadata={"seed": args.seed, "step": args.total_steps},
        )
        snap = RouteBPolicySnapshot.from_json(snap_path)
        eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
        eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
        eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
        final_eval = evaluate_route_b_panel_parallel(
            eval_vec, model, hw_names=("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
        )
        final_eval.pop("_bucket_step_rewards", None)
        (final_dir / "eval_report.json").write_text(json.dumps(final_eval, indent=2) + "\n", encoding="utf-8")

        # Also evaluate best_pareto on all 4 HW conditions if it exists!
        best_eval_4hw = None
        best_dir = out_dir / "best_pareto"
        if (best_dir / "model.zip").is_file():
            best_model = PPO.load(str(best_dir / "model"), device="cpu")
            best_vn = SymmetricVecNormalizeV4.load(str(best_dir / "vecnormalize.pkl"), raw_eval)
            best_vn.training = False
            best_vn.norm_reward = False
            best_eval_4hw = evaluate_route_b_panel_parallel(
                best_vn, best_model, hw_names=("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
            )
            best_eval_4hw.pop("_bucket_step_rewards", None)
            (best_dir / "eval_report_4hw.json").write_text(
                json.dumps(best_eval_4hw, indent=2) + "\n", encoding="utf-8",
            )

        elapsed = time.perf_counter() - t0
        summary = {
            "mode": args.mode,
            "seed": args.seed,
            "total_steps": args.total_steps,
            "elapsed_s": elapsed,
            "weight_box": asdict(weight_box),
            "snapshot_sha256": snap.sha256,
            "step0_eval": step0_eval,
            "final_eval": final_eval,
            "best_pareto_score": cb.best_score,
            "best_eval_4hw": best_eval_4hw,
            "history": cb.history,
        }
        (out_dir / "train_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

        print(f"\n=== FINISHED {args.mode} seed={args.seed} in {elapsed:.1f}s (best_score={cb.best_score:.2f}) ===", flush=True)
        for tag, ev in (("FINAL", final_eval), ("BEST_PARETO", best_eval_4hw)):
            if ev is None:
                continue
            print(f"\n--- {tag} (score={ev['pareto_score']:.2f}) ---", flush=True)
            for hw_name, stats in ev["by_hw"].items():
                print(
                    f"  {hw_name:18s}: cte={stats['cte_mm']:6.2f} peak={stats['peak_mm']:5.1f} "
                    f"tv={stats['tv_n']:4.2f} jerk={stats['jerk_n']:4.2f} E/m={stats['e_per_m']:5.1f} "
                    f"prog={stats['progress_m']:4.1f} fail={stats['solver_failures']} | "
                    f"Qct={stats['q_ct_mean']:.0f} Qpsi={stats['q_psi_mean']:.1f} Rd={stats['rd_mean']:.2f} rho={stats['rho_mean']:.3f}",
                    flush=True,
                )
            print("  Per-slice adaptive weights:", flush=True)
            for k, v in ev["weight_trace_by_slice"].items():
                if k.startswith(("ideal:", "combined_hw:")):
                    print(
                        f"    {k:20s}: cte={v['cte_mm']:6.2f}mm tv={v['tv_n']:4.2f} E/m={v['e_per_m']:5.1f} R={v['raw_reward']:6.1f} | "
                        f"Qct={v['q_ct_mean']:5.1f} Qpsi={v['q_psi_mean']:4.1f} Rd={v['rd_mean']:.2f} rho={v['rho_mean']:.3f}",
                        flush=True,
                    )


if __name__ == "__main__":
    main()
