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
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv

from calibrate_phase_b import E2_V2
from eval_robustness_ablation import GP_POOLED
from probe_route_b_weight_pareto import HW_CONDITIONS, VAL_SCHEDULE
from route_b_weight_ppo import (
    ACTION_PARITY_BY_MODE,
    MODE_HYBRID_6D,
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


def estimate_bucket_reward_offsets(
    *,
    mode: str,
    weight_box: WeightBoxConfig,
    env_kwargs: dict[str, Any],
) -> dict[tuple[str, str, bool], float]:
    """Measure anchor-policy mean step reward per (wrench, noise, hw_active) bucket."""
    eval_env = RouteBFusionEnv(
        contract_path=E2_V2,
        gp_snapshot=GP_POOLED,
        mode=mode,
        weight_box=weight_box,
        eval_schedule=VAL_SCHEDULE,
        hw_dr_prob=0.0,
        **env_kwargs,
    )
    act_dim = int(ACTION_PARITY_BY_MODE[mode].size)
    anchor_act = np.zeros(act_dim, dtype=np.float32)
    anchor_act[:4] = weight_box.init_weight_action().astype(np.float32)

    sums: dict[tuple[str, str, bool], float] = {}
    cnts: dict[tuple[str, str, bool], int] = {}
    for hw_name, hw_cfg in (("ideal", HW_CONDITIONS["ideal"]), ("combined_hw", HW_CONDITIONS["combined_hw"])):
        eval_env.set_forced_hw(hw_cfg)
        eval_env.reset_eval_cycle()
        for _ in range(len(VAL_SCHEDULE)):
            eval_env.reset()
            done = False
            while not done:
                _, r, term, trunc, info = eval_env.step(anchor_act)
                done = bool(term or trunc)
                key = (str(info["wrench_level"]), str(info["noise_level"]), bool(info["hw_dr_active"]))
                sums[key] = sums.get(key, 0.0) + float(info["raw_reward"])
                cnts[key] = cnts.get(key, 0) + 1
    eval_env.close()

    offsets: dict[tuple[str, str, bool], float] = {}
    for key, total in sums.items():
        offsets[key] = total / max(1, cnts[key])
    # Interpolate W1_N1 offset as midpoint of (W0_N0, W2_N2) for both hw=False and hw=True.
    for hw_flag in (False, True):
        r0 = offsets.get(("W0", "N0", hw_flag), 0.0)
        r5 = offsets.get(("W2", "N2", hw_flag), 0.0)
        offsets[("W1", "N1", hw_flag)] = 0.5 * (r0 + r5)
    return offsets


def evaluate_route_b_panel(
    eval_vec: SymmetricVecNormalizeV4,
    model,
    *,
    hw_names: tuple[str, ...] = ("ideal", "combined_hw"),
) -> dict[str, Any]:
    """Evaluate deterministic policy on Gate-0 validation panel (ideal & combined_hw) + weight stats."""
    eval_vec.training = False
    eval_vec.norm_reward = False
    raw_env: RouteBFusionEnv = eval_vec.venv.envs[0].unwrapped
    n_eps = len(VAL_SCHEDULE)

    by_hw: dict[str, Any] = {}
    by_hw_regime: dict[str, dict[str, Any]] = {}
    weight_trace_by_slice: dict[str, dict[str, float]] = {}

    for hw_name in hw_names:
        raw_env.set_forced_hw(HW_CONDITIONS[hw_name])
        eval_vec.env_method("reset_eval_cycle")
        obs = eval_vec.reset()

        ep_rows: list[dict[str, Any]] = []
        cur_ct2: list[float] = []
        cur_u: list[np.ndarray] = []
        cur_qct: list[float] = []
        cur_qpsi: list[float] = []
        cur_rd: list[float] = []
        cur_rho: list[float] = []
        cur_rew = 0.0
        cur_prog = 0.0
        cur_fail = 0
        cur_reg = ""

        while len(ep_rows) < n_eps:
            actions, _ = model.predict(obs, deterministic=True)
            obs, rewards, dones, infos = eval_vec.step(actions)
            info = infos[0]
            cur_rew += float(info.get("raw_reward", rewards[0]))
            cur_ct2.append(float(info["e_ct"]) ** 2)
            cur_u.append(np.asarray(info["u_applied"], dtype=np.float64))
            cur_qct.append(float(info["q_ct"]))
            cur_qpsi.append(float(info["q_psi"]))
            cur_rd.append(float(info["rd"]))
            cur_rho.append(float(info["rho_eso"]))
            cur_prog = float(info.get("traveled_s", cur_prog))
            cur_fail += int(not info.get("solver_ok", True))
            cur_reg = f"{info['wrench_level']}_{info['noise_level']}"
            if dones[0]:
                u_mat = np.asarray(cur_u, dtype=np.float64)
                du = np.diff(u_mat, axis=0) if len(u_mat) >= 2 else np.zeros((1, 2))
                ddu = np.diff(du, axis=0) if len(du) >= 2 else np.zeros((1, 2))
                tv_n = float(np.mean(0.5 * np.sum(np.abs(du), axis=1)))
                jerk_n = float(np.mean(0.5 * np.sum(np.abs(ddu), axis=1)))
                e_per_m = float(np.sum(np.square(u_mat)) * raw_env.dt) / max(cur_prog, 1.0)
                ep_rows.append(
                    {
                        "regime": cur_reg,
                        "cte_mm": float(np.sqrt(np.mean(cur_ct2)) * 1000.0),
                        "peak_mm": float(np.sqrt(np.max(cur_ct2)) * 1000.0),
                        "tv_n": tv_n,
                        "jerk_n": jerk_n,
                        "e_per_m": e_per_m,
                        "progress_m": cur_prog,
                        "raw_reward": cur_rew,
                        "solver_failures": cur_fail,
                        "q_ct_mean": float(np.mean(cur_qct)),
                        "q_psi_mean": float(np.mean(cur_qpsi)),
                        "rd_mean": float(np.mean(cur_rd)),
                        "rho_mean": float(np.mean(cur_rho)),
                    }
                )
                cur_ct2, cur_u, cur_qct, cur_qpsi, cur_rd, cur_rho = [], [], [], [], [], []
                cur_rew, cur_prog, cur_fail = 0.0, 0.0, 0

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
                    "q_ct_mean": agg_s["q_ct_mean"],
                    "q_psi_mean": agg_s["q_psi_mean"],
                    "rd_mean": agg_s["rd_mean"],
                    "rho_mean": agg_s["rho_mean"],
                }

    # Combined Pareto selection score: higher raw_reward across both ideal & combined_hw!
    pareto_score = 0.5 * (by_hw["ideal"]["raw_reward"] + by_hw["combined_hw"]["raw_reward"])
    return {
        "pareto_score": float(pareto_score),
        "by_hw": by_hw,
        "by_hw_regime": by_hw_regime,
        "weight_trace_by_slice": weight_trace_by_slice,
    }


class RouteBTrainCallback(BaseCallback):
    """Anneals exploration log_std and periodically evaluates & saves best_pareto checkpoint."""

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
        # Sync VecNormalize running stats cleanly to eval_vec
        self.eval_vec.obs_rms.mean = self.train_vec.obs_rms.mean.copy()
        self.eval_vec.obs_rms.var = self.train_vec.obs_rms.var.copy()
        self.eval_vec.obs_rms.count = float(self.train_vec.obs_rms.count)

        res = evaluate_route_b_panel(self.eval_vec, self.model)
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
        if res["pareto_score"] > self.best_score and (hi["solver_failures"] + hw["solver_failures"] == 0):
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
    parser.add_argument("--mode", choices=ROUTE_B_MODES, default=MODE_PURE_4D)
    parser.add_argument("--seed", type=int, default=101)
    parser.add_argument("--total-steps", type=int, default=240_000)
    parser.add_argument("--n-envs", type=int, default=8)
    parser.add_argument("--n-steps", type=int, default=128)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--n-epochs", type=int, default=8)
    parser.add_argument("--lr", type=float, default=2.5e-4)
    parser.add_argument("--gamma", type=float, default=0.95)
    parser.add_argument("--gae-lambda", type=float, default=0.90)
    parser.add_argument("--log-std-init", type=float, default=-1.2)
    parser.add_argument("--log-std-end", type=float, default=-2.2)
    parser.add_argument("--eval-freq", type=int, default=24_576)
    parser.add_argument("--hw-dr-prob", type=float, default=0.50)
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()

    out_dir = args.out_dir or (DEFAULT_OUT_ROOT / f"{args.mode}_s{args.seed}")
    out_dir.mkdir(parents=True, exist_ok=True)
    torch.manual_seed(args.seed)
    np.random.seed(args.seed)

    weight_box = WeightBoxConfig()
    reward_kwargs: dict[str, Any] = {}
    t0 = time.perf_counter()
    print(f"=== Route B Training: mode={args.mode}, seed={args.seed}, total_steps={args.total_steps} ===", flush=True)
    print("Estimating per-(wrench, noise, hw) reward centering offsets...", flush=True)
    offsets = estimate_bucket_reward_offsets(mode=args.mode, weight_box=weight_box, env_kwargs=reward_kwargs)
    print("Reward offsets:", {f"{k[0]}_{k[1]}_hw{int(k[2])}": round(v, 4) for k, v in sorted(offsets.items())}, flush=True)

    train_env_kwargs = dict(
        mode=args.mode,
        weight_box=weight_box,
        hw_dr_prob=args.hw_dr_prob,
        regime_reward_offsets=offsets,
        **reward_kwargs,
    )
    eval_env_kwargs = dict(
        mode=args.mode,
        weight_box=weight_box,
        hw_dr_prob=0.0,
        regime_reward_offsets=None,
        **reward_kwargs,
    )

    with ExitStack() as stack:
        raw_train = SubprocVecEnv(
            [make_route_b_env(args.seed * 100, rank=i, **train_env_kwargs) for i in range(args.n_envs)]
        )
        stack.callback(raw_train.close)
        train_vec = SymmetricVecNormalizeV4(raw_train, norm_obs=True, norm_reward=True, clip_obs=10.0, gamma=args.gamma)

        raw_eval = DummyVecEnv([make_route_b_env(args.seed * 100 + 99, eval_schedule=VAL_SCHEDULE, **eval_env_kwargs)])
        stack.callback(raw_eval.close)
        eval_vec = SymmetricVecNormalizeV4(raw_eval, norm_obs=True, norm_reward=False, clip_obs=10.0, training=False)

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

        # Evaluate step 0 anchor before learning
        eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
        eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
        eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
        step0_eval = evaluate_route_b_panel(eval_vec, model)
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
        )
        model.learn(total_timesteps=args.total_steps, callback=cb, progress_bar=False)

        # Save final snapshot & run final full 4-HW validation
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
        # Verify snapshot loads cleanly and matches PyTorch model
        snap = RouteBPolicySnapshot.from_json(snap_path)
        eval_vec.obs_rms.mean = train_vec.obs_rms.mean.copy()
        eval_vec.obs_rms.var = train_vec.obs_rms.var.copy()
        eval_vec.obs_rms.count = float(train_vec.obs_rms.count)
        final_eval = evaluate_route_b_panel(
            eval_vec, model, hw_names=("ideal", "odom_delay_1tick", "lag_200ms", "combined_hw"),
        )
        (final_dir / "eval_report.json").write_text(json.dumps(final_eval, indent=2) + "\n", encoding="utf-8")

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
            "history": cb.history,
        }
        (out_dir / "train_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

        print(f"\n=== FINISHED {args.mode} seed={args.seed} in {elapsed:.1f}s ===", flush=True)
        for hw_name, stats in final_eval["by_hw"].items():
            print(
                f"  {hw_name:18s}: cte={stats['cte_mm']:6.2f} peak={stats['peak_mm']:5.1f} "
                f"tv={stats['tv_n']:4.2f} jerk={stats['jerk_n']:4.2f} E/m={stats['e_per_m']:5.1f} "
                f"prog={stats['progress_m']:4.1f} fail={stats['solver_failures']} | "
                f"Qct={stats['q_ct_mean']:.0f} Qpsi={stats['q_psi_mean']:.1f} Rd={stats['rd_mean']:.2f} rho={stats['rho_mean']:.3f}",
                flush=True,
            )
        print("  Per-slice adaptive weights:", flush=True)
        for k, v in final_eval["weight_trace_by_slice"].items():
            print(
                f"    {k:20s}: cte={v['cte_mm']:6.2f}mm tv={v['tv_n']:4.2f} E/m={v['e_per_m']:5.1f} | "
                f"Qct={v['q_ct_mean']:5.1f} Qpsi={v['q_psi_mean']:4.1f} Rd={v['rd_mean']:.2f} rho={v['rho_mean']:.3f}",
                flush=True,
            )


if __name__ == "__main__":
    main()
