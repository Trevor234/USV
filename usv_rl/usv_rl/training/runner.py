"""PPO 课程训练执行器（与 CLI 解耦，可直接作为 Python API 调用）。"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

import torch
from stable_baselines3 import PPO
from stable_baselines3.common.callbacks import CheckpointCallback
from stable_baselines3.common.vec_env import DummyVecEnv, VecNormalize

from usv_rl.config import load_configs
from usv_rl.envs.factory import build_vec_env, make_env_fn
from usv_rl.paths import RL_MODELS, RL_RUNS
from usv_rl.policies import EquivariantActorCriticPolicy, SymmetricVecNormalize
from usv_rl.training.callbacks import SyncVecNormalizeEvalCallback
from usv_rl.training.device import describe_device, resolve_device
from usv_rl.training.schedules import linear_schedule_fn, segment_linear_schedule_fn


def run_training(
    *,
    run_name: str,
    config_path: str | None = None,
    total_steps: int | None = None,
    stage: str | None = None,
    n_envs: int | None = None,
    resume: str | None = None,
    no_subproc: bool = False,
    device_override: str | None = None,
    finetune_lr: float | None = None,
    seed_override: int | None = None,
    models_root: Path | None = None,
    runs_root: Path | None = None,
) -> dict[str, Any]:
    """执行完整课程 PPO 训练并保存模型、VecNormalize 统计及 train_meta.json。"""
    ppo_cfg, env_cfg = load_configs(config_path)
    ppo_cfg = copy.deepcopy(ppo_cfg)
    env_cfg = copy.deepcopy(env_cfg)

    if n_envs is not None:
        ppo_cfg["n_envs"] = n_envs
    if seed_override is not None:
        ppo_cfg["seed"] = seed_override
    resolved_n_envs = int(ppo_cfg["n_envs"])
    seed = int(ppo_cfg["seed"])
    device = resolve_device(device_override or ppo_cfg.get("device", "cpu"))
    print(f"device={device}（{describe_device(device)}）")

    run_dir = (models_root or RL_MODELS) / run_name
    tb_dir = (runs_root or RL_RUNS) / run_name
    run_dir.mkdir(parents=True, exist_ok=True)

    stages = [s for s in ppo_cfg["curriculum"] if stage in (None, s["name"])]
    if not stages:
        raise SystemExit(f"课程中不存在阶段 {stage!r}")
    if total_steps is not None:
        per = total_steps // len(stages)
        for s in stages:
            s["total_steps"] = per

    eval_cfg = ppo_cfg["eval"]
    policy_cfg = ppo_cfg.get("policy_kwargs", {})
    equivariant_z2_se2 = bool(policy_cfg.get("equivariant_z2_se2", False))
    policy_cls = EquivariantActorCriticPolicy if equivariant_z2_se2 else "MlpPolicy"
    vecnorm_cls = SymmetricVecNormalize if equivariant_z2_se2 else VecNormalize
    fusion_cfg = ppo_cfg.get("fusion")

    eval_env_cfg = dict(env_cfg)
    eval_env_cfg["path_type"] = eval_cfg["path_type"]
    vn = ppo_cfg["vecnormalize"]
    eval_env = vecnorm_cls(
        DummyVecEnv([make_env_fn(eval_env_cfg, seed + 1000, fusion_cfg=fusion_cfg)]),
        training=False,
        norm_reward=False,
        norm_obs=vn["norm_obs"],
        clip_obs=vn["clip_obs"],
        gamma=vn["gamma"],
    )

    train_env = vecnorm_cls(
        build_vec_env(env_cfg, resolved_n_envs, seed, not no_subproc, fusion_cfg=fusion_cfg),
        norm_obs=vn["norm_obs"],
        norm_reward=vn["norm_reward"],
        clip_obs=vn["clip_obs"],
        gamma=vn["gamma"],
    )

    activation = {
        "tanh": torch.nn.Tanh,
        "relu": torch.nn.ReLU,
    }[policy_cfg["activation_fn"]]
    policy_kwargs: dict[str, Any] = dict(net_arch=policy_cfg["net_arch"], activation_fn=activation)
    if "log_std_init" in policy_cfg:
        policy_kwargs["log_std_init"] = float(policy_cfg["log_std_init"])

    ppo_kw = ppo_cfg["ppo"]
    lr = ppo_kw["learning_rate"]
    lr_schedule = ppo_kw.get("lr_schedule", "linear")
    schedule = linear_schedule_fn(lr) if lr_schedule == "linear" else lr

    if ppo_kw["n_steps"] * resolved_n_envs % ppo_kw["batch_size"] != 0:
        raise SystemExit(
            f"n_steps*n_envs 必须能被 batch_size 整除："
            f"{ppo_kw['n_steps']}*{resolved_n_envs} % {ppo_kw['batch_size']} != 0"
        )

    model = PPO(
        policy_cls,
        train_env,
        policy_kwargs=policy_kwargs,
        learning_rate=schedule,
        n_steps=ppo_kw["n_steps"],
        batch_size=ppo_kw["batch_size"],
        n_epochs=ppo_kw["n_epochs"],
        gamma=ppo_kw["gamma"],
        gae_lambda=ppo_kw["gae_lambda"],
        clip_range=ppo_kw["clip_range"],
        ent_coef=ppo_kw["ent_coef"],
        vf_coef=ppo_kw["vf_coef"],
        max_grad_norm=ppo_kw["max_grad_norm"],
        seed=seed,
        device=device,
        tensorboard_log=str(tb_dir),
        verbose=1,
    )

    resume_meta = None
    if resume:
        # 先探一次归档（不带 env，只读权重）：拿到 base_num_timesteps 才能构造
        # 按段归一化的学习率调度，并能在真正加载前校验 policy_kwargs 一致性。
        probe = PPO.load(resume, device=device)
        base_steps = int(probe.num_timesteps)
        archived_kw = dict(probe.policy_kwargs or {})
        archived_equivariant = probe.policy.__class__ is EquivariantActorCriticPolicy
        del probe
        if archived_equivariant != equivariant_z2_se2:
            raise SystemExit(
                f"--resume 归档的 equivariant_z2_se2={archived_equivariant} "
                f"与当前配置 equivariant_z2_se2={equivariant_z2_se2} 不一致。"
            )
        archived_act = getattr(archived_kw.get("activation_fn"), "__name__", None)
        if (archived_kw.get("net_arch") != policy_kwargs["net_arch"]
                or archived_act != policy_kwargs["activation_fn"].__name__):
            raise SystemExit(
                f"--resume 归档的 policy_kwargs={archived_kw} 与当前配置 "
                f"{{'net_arch': {policy_kwargs['net_arch']}, 'activation_fn': "
                f"{policy_kwargs['activation_fn'].__name__}}} 不一致；"
                "PPO.load 会直接拒绝，请先修正配置或换归档。"
            )

        if finetune_lr is not None:
            if len(stages) != 1:
                raise SystemExit(
                    f"--resume + --finetune-lr 只支持单一课程阶段（当前 {len(stages)} 个），"
                    "否则段内 progress_remaining 的起点无法确定"
                )
            segment_steps = int(stages[0]["total_steps"])
            resolved_lr = (
                segment_linear_schedule_fn(float(finetune_lr), base_steps, segment_steps)
                if lr_schedule == "linear" else float(finetune_lr)
            )
        else:
            segment_steps = int(sum(s["total_steps"] for s in stages))
            resolved_lr = schedule
        p0 = segment_steps / float(base_steps + segment_steps)

        load_kwargs = dict(
            learning_rate=resolved_lr,
            n_steps=ppo_kw["n_steps"],
            batch_size=ppo_kw["batch_size"],
            n_epochs=ppo_kw["n_epochs"],
            gamma=ppo_kw["gamma"],
            gae_lambda=ppo_kw["gae_lambda"],
            clip_range=ppo_kw["clip_range"],
            ent_coef=ppo_kw["ent_coef"],
            vf_coef=ppo_kw["vf_coef"],
            max_grad_norm=ppo_kw["max_grad_norm"],
        )
        model = PPO.load(
            resume,
            env=train_env,
            device=device,
            tensorboard_log=str(tb_dir),
            **load_kwargs,
        )
        model.set_random_seed(seed)
        vn_path = Path(resume).parent / "vecnormalize.pkl"
        if vn_path.exists():
            train_env = VecNormalize.load(str(vn_path), train_env.venv)
            model.set_env(train_env)
        lr_obj = model.learning_rate
        effective_lr = float(lr_obj(p0)) if callable(lr_obj) else float(lr_obj)
        peak_lr = float(finetune_lr) if finetune_lr is not None else float(
            lr if lr_schedule == "linear" else model.learning_rate
        )
        print(f"resume: base_steps={base_steps} p0={p0:.4f} effective_lr@first_update={effective_lr:.3e}")
        expected_lr = float(finetune_lr) if finetune_lr is not None else effective_lr
        assert abs(effective_lr - expected_lr) < 1e-12, (
            f"续训学习率未生效：期望 {expected_lr:.3e}，实际 {effective_lr:.3e}"
        )
        resume_meta = {
            "path": str(Path(resume).resolve()),
            "base_num_timesteps": base_steps,
            "peak_lr": peak_lr,
            "p0": p0,
            "effective_lr_first_update": effective_lr,
            "effective_params": {
                "n_steps": ppo_kw["n_steps"],
                "batch_size": ppo_kw["batch_size"],
                "gamma": ppo_kw["gamma"],
                "clip_range": ppo_kw["clip_range"],
                "ent_coef": ppo_kw["ent_coef"],
                "vf_coef": ppo_kw["vf_coef"],
                "max_grad_norm": ppo_kw["max_grad_norm"],
            },
        }

    model.set_env(train_env)

    eval_cb = SyncVecNormalizeEvalCallback(
        eval_env,
        train_env=train_env,
        best_model_save_path=str(run_dir / "best"),
        n_eval_episodes=eval_cfg["n_episodes"],
        eval_freq=max(eval_cfg["freq_steps"] // resolved_n_envs, 1),
        deterministic=eval_cfg["deterministic"],
        render=False,
    )
    ckpt_cb = CheckpointCallback(
        save_freq=max(500_000 // resolved_n_envs, 1),
        save_path=str(run_dir),
        name_prefix="ckpt",
        save_vecnormalize=True,
    )
    callbacks = [eval_cb, ckpt_cb]

    t0 = time.time()
    total_done = 0
    try:
        for si, st in enumerate(stages):
            stage_env_cfg = {**env_cfg, **st.get("env_overrides", {})}
            train_env.venv.close()
            train_env.venv = build_vec_env(
                stage_env_cfg,
                resolved_n_envs,
                seed + 100 * (si + 1),
                not no_subproc,
                fusion_cfg=fusion_cfg,
            )
            model.set_env(train_env)

            print(
                f"\n=== stage {st['name']}: {st['total_steps']} steps "
                f"overrides={st.get('env_overrides', {})} ==="
            )
            model.learn(
                total_timesteps=st["total_steps"],
                callback=callbacks,
                reset_num_timesteps=(si == 0 and resume is None),
                tb_log_name=run_name,
                progress_bar=False,
            )
            total_done += st["total_steps"]

            stage_dir = run_dir / st["name"]
            stage_dir.mkdir(parents=True, exist_ok=True)
            model.save(stage_dir / "model")
            train_env.save(str(stage_dir / "vecnormalize.pkl"))
            print(f"saved {stage_dir / 'model.zip'}")
    finally:
        train_env.close()
        eval_env.close()

    meta = {
        "run_name": run_name,
        "n_envs": resolved_n_envs,
        "seed": seed,
        "total_steps": total_done,
        "wall_time_s": round(time.time() - t0, 1),
        "stages": [s["name"] for s in stages],
        "module": "usv_rl.train",
        "device": describe_device(device),
        "stage_overrides": {s["name"]: s.get("env_overrides", {}) for s in stages},
        "stage_total_steps": {s["name"]: s["total_steps"] for s in stages},
        "config": {
            "ppo": ppo_cfg.get("ppo", {}),
            "policy_kwargs": ppo_cfg.get("policy_kwargs", {}),
            "vecnormalize": ppo_cfg.get("vecnormalize", {}),
            "eval": ppo_cfg.get("eval", {}),
        },
        "env": env_cfg,
        "fusion": ppo_cfg.get("fusion", {}),
        "resume": resume_meta,
        "cli": {
            "config": config_path,
            "total_steps": total_steps,
            "stage": stage,
            "n_envs": n_envs,
            "no_subproc": no_subproc,
            "resume": resume,
            "device": device_override,
        },
    }
    (run_dir / "train_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"\n训练完成: { {k: meta[k] for k in ('run_name', 'n_envs', 'seed', 'total_steps', 'wall_time_s')} }")
    return meta


__all__ = ["run_training"]
