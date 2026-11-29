#!/usr/bin/env python3
"""Horizon-level physics-informed Z2-equivariant PPO (Phase D / v9).

Implements:
- 56-D observation contract `ppo-obs-v3` (43-D `ppo-obs-v2` + 13-D observer/GP diagnostics)
- Exact mixed-parity Z2 reflection & SE(2) invariance across `SymmetricVecNormalizeV3`
  and `EquivariantHorizonPolicy` (`[-1, 1]^3` -> `delta_psi_rad`, `rho_eso`, `delta_lead_s`)
- Pure-JSON `HorizonPolicySnapshot` for zero-delay C++/Python deterministic inference
- `HorizonFusionEnv` closed-loop training environment anchored to Option B's `c02` dual WF-ESO.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import gymnasium as gym
from gymnasium import spaces
import numpy as np
from stable_baselines3.common.distributions import DiagGaussianDistribution
from stable_baselines3.common.policies import ActorCriticPolicy
from stable_baselines3.common.running_mean_std import RunningMeanStd
from stable_baselines3.common.vec_env import VecNormalize
from stable_baselines3.common.vec_env.base_vec_env import VecEnvStepReturn
import torch
from torch import nn

from fusion_controller import (
    DualHypothesisGpTrustGate,
    FusionController,
    GpTrustGateConfig,
    HorizonShapingAction,
    HorizonShapingConfig,
    WorldFrameDOBConfig,
    reference_window_options,
)
from fusion_solver import FusionSolver, FusionSolverError
from gp_model import MultiChannelSparseGP
from ppo_proposal_node import (
    DEFAULT_LOOKAHEAD,
    advance_progress,
    compose_observation_scheme_a,
    reference_arcs_and_curvature,
)
from usv_rl.dynamics import HydroParams, USVDynamicModel
from usv_rl.envs.reward import TrackingCostParams
from usv_rl.observation import apply_thrust_limits

OBS_V3_CONTRACT_VERSION = "ppo-obs-v3"
OBS_V3_DIM = 56
ACTION_V9_DIM = 3

# Base odd indices in 43-D ppo-obs-v2:
#   v(1), r(2), sin(e_psi)(5), r_ref_p(8), 8 x [dy_b, kappa_k]
_ODD_V2_IDXS = (
    (1, 2, 5, 8)
    + tuple(9 + 4 * k + 1 for k in range(8))
    + tuple(9 + 4 * k + 2 for k in range(8))
)
# New odd channels in 43..55:
#   w_bv(49), w_br(50), g_v(52), g_r(53), eps0_v(54), eps0_r(55)
_ODD_V3_DIAG_IDXS = (49, 50, 52, 53, 54, 55)
ODD_OBS_V3_IDXS = _ODD_V2_IDXS + _ODD_V3_DIAG_IDXS

OBS_V3_SE2_MASK = np.ones(OBS_V3_DIM, dtype=np.float32)
OBS_V3_SE2_MASK[3:5] = 0.0  # mask sin(psi), cos(psi)

OBS_V3_PERM_MATRIX = np.eye(OBS_V3_DIM, dtype=np.float32)
OBS_V3_PERM_MATRIX[ODD_OBS_V3_IDXS, ODD_OBS_V3_IDXS] = -1.0
OBS_V3_PERM_MATRIX[41:43, 41:43] = np.array([[0.0, 1.0], [1.0, 0.0]], dtype=np.float32)

# Action parities: delta_psi_rad is ODD (-1), rho_eso is EVEN (+1), delta_lead_s is EVEN (+1)
ACTION_V9_PARITY = np.array([-1.0, 1.0, 1.0], dtype=np.float32)

DEFAULT_FROZEN_LEAD_S = 0.26
MAX_DELTA_PSI_RAD = 0.35
RHO_ESO_MID = 0.96
RHO_ESO_HALF = 0.04
MAX_DELTA_LEAD_S = 0.12

DEFAULT_HORIZON_V9_CONFIG = HorizonShapingConfig(
    psi_decay=1.0,
    max_delta_psi_rad=MAX_DELTA_PSI_RAD,
    min_rho_eso=RHO_ESO_MID - RHO_ESO_HALF,
    min_lead_s=round(DEFAULT_FROZEN_LEAD_S - MAX_DELTA_LEAD_S, 6),
    max_lead_s=round(DEFAULT_FROZEN_LEAD_S + MAX_DELTA_LEAD_S, 6),
)

C02_TRUST_CONFIG = GpTrustGateConfig(
    enabled=True,
    alpha_max=0.08,
    d0=0.2,
    s_score=0.12,
    tau0=0.0,
    alpha_beta=0.35,
    beta_min=0.0,
    beta_init=0.5,
    score_clip=2.0,
    sigma_u=0.02,
    sigma_v=0.02,
    sigma_r=0.01,
    gamma_d=0.0,
    alpha_min_wrench=0.0,
    f_ref_n=4.0,
    m_ref_nm=1.0,
)
LOCKED_WF_ESO_CONFIG = WorldFrameDOBConfig(
    enabled=True,
    pole_force=0.80,
    pole_moment=0.86,
    filter_velocity_for_mpc=True,
)
_HYDRO_FIELDS = set(HydroParams.__dataclass_fields__)


def mirror_obs_v3_np(obs: np.ndarray) -> np.ndarray:
    """Apply port-starboard Z2 reflection to batched or 1-D 56-D `ppo-obs-v3`."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr @ OBS_V3_PERM_MATRIX


def canonicalize_se2_v3_np(obs: np.ndarray) -> np.ndarray:
    """Zero absolute heading (indices 3, 4) for SE(2) invariance."""
    arr = np.asarray(obs, dtype=np.float32)
    return arr * OBS_V3_SE2_MASK


def symmetrize_obs_v3_rms(rms: RunningMeanStd) -> None:
    """Project VecNormalize running mean/var onto SE(2) x Z2 observation symmetries."""
    rms.mean[3:5] = 0.0
    rms.var[3:5] = 1.0
    rms.mean[list(ODD_OBS_V3_IDXS)] = 0.0
    rms.mean[41:43] = rms.mean[41:43].mean()
    rms.var[41:43] = rms.var[41:43].mean()


def action_v9_to_horizon(action: np.ndarray) -> HorizonShapingAction:
    """Map normalized `a in [-1, 1]^3` to typed `HorizonShapingAction`."""
    a = np.clip(np.asarray(action, dtype=np.float64).reshape(ACTION_V9_DIM), -1.0, 1.0)
    delta_psi = MAX_DELTA_PSI_RAD * float(a[0])
    rho_eso = RHO_ESO_MID + RHO_ESO_HALF * float(a[1])
    delta_lead = MAX_DELTA_LEAD_S * float(a[2])
    return HorizonShapingAction(
        delta_psi_rad=delta_psi,
        delta_beta_gp=0.0,
        rho_eso=rho_eso,
        delta_lead_s=delta_lead,
    )


def compose_observation_v3(
    state6: np.ndarray,
    ref_xs: np.ndarray,
    ref_ys: np.ndarray,
    ref_psis: np.ndarray,
    ref_kappas: np.ndarray,
    ref_v: np.ndarray,
    ref_r: np.ndarray,
    ref_s: np.ndarray,
    prog_idx: int,
    prev_thrust: np.ndarray,
    gp_trust: DualHypothesisGpTrustGate,
    gp_step_res: np.ndarray,
    lookahead: tuple[float, ...] = DEFAULT_LOOKAHEAD,
) -> np.ndarray:
    """Assemble 56-D float32 `ppo-obs-v3` from kinematics, gate diagnostics, and stage-0 GP."""
    obs_v2 = compose_observation_scheme_a(
        state6, ref_xs, ref_ys, ref_psis, ref_kappas, ref_v, ref_r, ref_s,
        prog_idx, prev_thrust, lookahead=lookahead,
    )
    psi = float(state6[2])
    c_psi, s_psi = math.cos(psi), math.sin(psi)
    fx_w, fy_w = (float(v) for v in gp_trust.force_world)
    w_bu = c_psi * fx_w + s_psi * fy_w
    w_bv = -s_psi * fx_w + c_psi * fy_w
    w_br = float(gp_trust.moment_r)
    g_res = np.asarray(gp_step_res, dtype=np.float64).reshape(3)
    eps0 = np.asarray(gp_trust.last_eps0, dtype=np.float64).reshape(3)
    diag13 = np.array(
        [
            math.log1p(max(0.0, float(gp_trust.last_r0))),
            math.log1p(max(0.0, float(gp_trust.last_r1))),
            math.log1p(max(0.0, float(gp_trust.last_d2))),
            float(gp_trust.score),
            float(gp_trust.beta_gp),
            w_bu / 10.0,
            w_bv / 10.0,
            w_br / 2.0,
            float(g_res[0]) / 0.1,
            float(g_res[1]) / 0.1,
            float(g_res[2]) / 0.1,
            float(eps0[1]) / 0.1,
            float(eps0[2]) / 0.1,
        ],
        dtype=np.float32,
    )
    out = np.concatenate((obs_v2, diag13), axis=0)
    if out.shape != (OBS_V3_DIM,) or not np.all(np.isfinite(out)):
        raise ValueError("ppo-obs-v3 contains invalid shape or non-finite values")
    return out


class SymmetricVecNormalizeV3(VecNormalize):
    """VecNormalize maintaining SE(2) x Z2 symmetry for 56-D `ppo-obs-v3`."""

    @staticmethod
    def _update_obs_rms(obs: np.ndarray, rms: RunningMeanStd) -> None:
        if obs.shape[1:] == OBS_V3_SE2_MASK.shape:
            rms.update(np.concatenate((obs, mirror_obs_v3_np(obs)), axis=0))
            symmetrize_obs_v3_rms(rms)
        else:
            rms.update(obs)

    def _update_obs(self, obs: np.ndarray | dict[str, np.ndarray]) -> None:
        if self.training and self.norm_obs:
            if isinstance(obs, dict):
                for key, rms in self.obs_rms.items():
                    self._update_obs_rms(obs[key], rms)
            else:
                self._update_obs_rms(obs, self.obs_rms)

    def reset(self) -> np.ndarray | dict[str, np.ndarray]:
        obs = self.venv.reset()
        self.old_obs = obs
        self.returns = np.zeros(self.num_envs)
        self._update_obs(obs)
        return self.normalize_obs(obs)

    def step_wait(self) -> VecEnvStepReturn:
        obs, rewards, dones, infos = self.venv.step_wait()
        self.old_obs = obs
        self.old_reward = rewards
        self._update_obs(obs)
        obs = self.normalize_obs(obs)

        if self.training:
            self._update_reward(rewards)
        rewards = self.normalize_reward(rewards)

        for idx, done in enumerate(dones):
            if done and "terminal_observation" in infos[idx]:
                infos[idx]["terminal_observation"] = self.normalize_obs(infos[idx]["terminal_observation"])
        self.returns[dones] = 0.0
        return obs, rewards, dones, infos


class EquivariantHorizonPolicy(ActorCriticPolicy):
    """Mixed-parity Z2-equivariant & SE(2)-invariant diagonal-Gaussian policy/critic."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not isinstance(self.observation_space, spaces.Box) or self.observation_space.shape != (OBS_V3_DIM,):
            raise ValueError(f"EquivariantHorizonPolicy requires Box({OBS_V3_DIM})")
        if not isinstance(self.action_dist, DiagGaussianDistribution) or self.action_space.shape != (ACTION_V9_DIM,):
            raise ValueError(f"EquivariantHorizonPolicy requires DiagGaussian Box({ACTION_V9_DIM})")
        self.register_buffer("se2_mask", torch.tensor(OBS_V3_SE2_MASK))
        self.register_buffer("z2_perm_mat", torch.tensor(OBS_V3_PERM_MATRIX))
        self.register_buffer("action_parity_vec", torch.tensor(ACTION_V9_PARITY))

    def _equivariant_latent(self, obs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        obs_c = obs * self.se2_mask
        obs_m = obs_c @ self.z2_perm_mat
        features = self.extract_features(torch.cat((obs_c, obs_m), dim=0))
        if self.share_features_extractor:
            latent_pi, latent_vf = self.mlp_extractor(features)
        else:
            pi_features, vf_features = features
            latent_pi = self.mlp_extractor.forward_actor(pi_features)
            latent_vf = self.mlp_extractor.forward_critic(vf_features)

        mean_c, mean_m = self.action_net(latent_pi).chunk(2, dim=0)
        value_c, value_m = self.value_net(latent_vf).chunk(2, dim=0)
        mean_actions = 0.5 * (mean_c + mean_m * self.action_parity_vec)
        values = 0.5 * (value_c + value_m)
        return mean_actions, values

    def forward(
        self, obs: torch.Tensor, deterministic: bool = False,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        mean_actions, values = self._equivariant_latent(obs)
        dist = self.action_dist.proba_distribution(mean_actions, self.log_std)
        actions = dist.get_actions(deterministic=deterministic)
        return actions.reshape(-1, *self.action_space.shape), values, dist.log_prob(actions)

    def _predict(self, observation: torch.Tensor, deterministic: bool = False) -> torch.Tensor:
        return self.get_distribution(observation).get_actions(deterministic=deterministic)

    def evaluate_actions(
        self, obs: torch.Tensor, actions: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        mean_actions, values = self._equivariant_latent(obs)
        dist = self.action_dist.proba_distribution(mean_actions, self.log_std)
        return values, dist.log_prob(actions), dist.entropy()

    def get_distribution(self, obs: torch.Tensor) -> DiagGaussianDistribution:
        mean_actions, _ = self._equivariant_latent(obs)
        return self.action_dist.proba_distribution(mean_actions, self.log_std)

    def predict_values(self, obs: torch.Tensor) -> torch.Tensor:
        _, values = self._equivariant_latent(obs)
        return values


@dataclass(frozen=True)
class HorizonPolicySnapshot:
    """Pure-NumPy (and C++-Eigen portable) frozen snapshot of EquivariantHorizonPolicy + VecNormalize."""

    obs_dim: int
    action_dim: int
    clip_obs: float
    epsilon: float
    obs_mean: np.ndarray
    obs_var: np.ndarray
    se2_mask: np.ndarray
    z2_perm_mat: np.ndarray
    action_parity: np.ndarray
    weights: tuple[np.ndarray, ...]
    biases: tuple[np.ndarray, ...]
    sha256: str = ""

    @classmethod
    def from_json(cls, path: Path) -> "HorizonPolicySnapshot":
        raw_bytes = Path(path).read_bytes()
        doc = json.loads(raw_bytes.decode("utf-8"))
        if doc.get("obs_contract_version") != OBS_V3_CONTRACT_VERSION:
            raise ValueError(f"unexpected obs_contract_version: {doc.get('obs_contract_version')!r}")
        if int(doc["obs_dim"]) != OBS_V3_DIM or int(doc["action_dim"]) != ACTION_V9_DIM:
            raise ValueError("snapshot dimensions do not match ppo-obs-v3 / v9 action contract")
        layers = doc["actor_layers"]
        weights = tuple(np.asarray(layer["weight"], dtype=np.float64) for layer in layers)
        biases = tuple(np.asarray(layer["bias"], dtype=np.float64) for layer in layers)
        return cls(
            obs_dim=int(doc["obs_dim"]),
            action_dim=int(doc["action_dim"]),
            clip_obs=float(doc["clip_obs"]),
            epsilon=float(doc["epsilon"]),
            obs_mean=np.asarray(doc["obs_mean"], dtype=np.float64),
            obs_var=np.asarray(doc["obs_var"], dtype=np.float64),
            se2_mask=np.asarray(doc["se2_mask"], dtype=np.float64),
            z2_perm_mat=np.asarray(doc["z2_perm_mat"], dtype=np.float64),
            action_parity=np.asarray(doc["action_parity"], dtype=np.float64),
            weights=weights,
            biases=biases,
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
        )

    def _mlp_forward(self, obs_norm_masked: np.ndarray) -> np.ndarray:
        x = obs_norm_masked
        for w, b in zip(self.weights[:-1], self.biases[:-1]):
            x = np.tanh(x @ w.T + b)
        return x @ self.weights[-1].T + self.biases[-1]

    def predict_raw_action(self, obs_raw: np.ndarray) -> np.ndarray:
        """Evaluate deterministic clipped [-1, 1]^3 policy action from unnormalized 56-D obs."""
        raw = np.asarray(obs_raw, dtype=np.float64).reshape(self.obs_dim)
        norm = np.clip((raw - self.obs_mean) / np.sqrt(self.obs_var + self.epsilon), -self.clip_obs, self.clip_obs)
        obs_c = norm * self.se2_mask
        obs_m = obs_c @ self.z2_perm_mat
        mean_c = self._mlp_forward(obs_c)
        mean_m = self._mlp_forward(obs_m)
        mean = 0.5 * (mean_c + mean_m * self.action_parity)
        return np.clip(mean, -1.0, 1.0)

    def predict_horizon_action(self, obs_raw: np.ndarray) -> HorizonShapingAction:
        return action_v9_to_horizon(self.predict_raw_action(obs_raw))


def export_horizon_policy_snapshot(model, vecnorm: VecNormalize, out_json: Path, extra_meta: dict | None = None) -> dict:
    """Export trained `EquivariantHorizonPolicy` + `SymmetricVecNormalizeV3` to verified JSON."""
    policy = model.policy
    if not isinstance(policy, EquivariantHorizonPolicy):
        raise TypeError(f"Expected EquivariantHorizonPolicy, got {type(policy)}")
    actor_net = policy.mlp_extractor.policy_net
    linears = [m for m in actor_net if isinstance(m, nn.Linear)] + [policy.action_net]
    layers = [
        {"weight": m.weight.detach().cpu().numpy().tolist(), "bias": m.bias.detach().cpu().numpy().tolist()}
        for m in linears
    ]
    rms = vecnorm.obs_rms
    doc = {
        "schema_version": "p1-horizon-policy-v1",
        "obs_contract_version": OBS_V3_CONTRACT_VERSION,
        "obs_dim": OBS_V3_DIM,
        "action_dim": ACTION_V9_DIM,
        "clip_obs": float(vecnorm.clip_obs),
        "epsilon": float(vecnorm.epsilon),
        "obs_mean": rms.mean.astype(float).tolist(),
        "obs_var": rms.var.astype(float).tolist(),
        "se2_mask": OBS_V3_SE2_MASK.astype(float).tolist(),
        "z2_perm_mat": OBS_V3_PERM_MATRIX.astype(float).tolist(),
        "action_parity": ACTION_V9_PARITY.astype(float).tolist(),
        "activation": "tanh",
        "action_mapping": {
            "delta_psi_rad_scale": MAX_DELTA_PSI_RAD,
            "rho_eso_mid": RHO_ESO_MID,
            "rho_eso_half": RHO_ESO_HALF,
            "frozen_lead_s": DEFAULT_FROZEN_LEAD_S,
            "delta_lead_s_scale": MAX_DELTA_LEAD_S,
        },
        "actor_layers": layers,
        "extra_meta": extra_meta or {},
    }
    out_json = Path(out_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    # Verify strict numerical parity & exact Z2 equivariance immediately after export.
    snap = HorizonPolicySnapshot.from_json(out_json)
    rng = np.random.default_rng(12345)
    sample_obs = rng.normal(0.0, 0.5, size=(16, OBS_V3_DIM)).astype(np.float32)
    sample_obs[:, 47] = np.clip(rng.uniform(0.0, 1.0, size=16), 0.0, 1.0)
    max_torch_diff = 0.0
    max_z2_diff = 0.0
    for obs_row in sample_obs:
        obs_norm = vecnorm.normalize_obs(obs_row)
        act_torch, _ = model.predict(obs_norm, deterministic=True)
        act_snap = snap.predict_raw_action(obs_row)
        max_torch_diff = max(max_torch_diff, float(np.max(np.abs(act_torch - act_snap))))
        obs_mir = mirror_obs_v3_np(obs_row.astype(np.float64))
        act_mir = snap.predict_raw_action(obs_mir)
        max_z2_diff = max(max_z2_diff, float(np.max(np.abs(act_mir - act_snap * ACTION_V9_PARITY))))
    if max_torch_diff > 1e-5 or max_z2_diff > 1e-12:
        raise RuntimeError(f"Export check failed: torch_diff={max_torch_diff}, z2_diff={max_z2_diff}")
    return {"path": str(out_json), "sha256": snap.sha256, "max_torch_diff": max_torch_diff, "max_z2_diff": max_z2_diff}


def _sample_mismatch_hydro(base: HydroParams, bucket: str, rng: np.random.Generator) -> HydroParams:
    if bucket == "nominal":
        return replace(base)
    if bucket == "positive":
        m_scale = float(rng.uniform(1.00, 1.12))
        d_scale = float(rng.uniform(1.00, 1.18))
        return replace(
            base,
            mass=base.mass * m_scale,
            Xu=base.Xu * d_scale,
            Xuu=base.Xuu * d_scale,
            Nr=base.Nr * d_scale,
            Nrr=base.Nrr * d_scale,
        )
    if bucket == "negative":
        m_scale = float(rng.uniform(0.92, 1.00))
        d_scale = float(rng.uniform(0.85, 1.00))
        return replace(
            base,
            mass=base.mass * m_scale,
            Xu=base.Xu * d_scale,
            Xuu=base.Xuu * d_scale,
            Nr=base.Nr * d_scale,
            Nrr=base.Nrr * d_scale,
        )
    raise ValueError(f"unknown mismatch bucket: {bucket!r}")


class HorizonFusionEnv(gym.Env):
    """Closed-loop v9 Gymnasium environment wrapping Option B's `c02` + `FusionController`."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        *,
        contract_path: Path,
        gp_snapshot: Path,
        solver_lib: str | None = None,
        wrench_levels: tuple[str, ...] = ("W0", "W1", "W2"),
        noise_levels: tuple[str, ...] = ("N0", "N1", "N2"),
        mismatch_buckets: tuple[str, ...] = ("positive", "nominal", "negative"),
        action_smooth_weight: float = 0.15,
        surge_lag_weight: float = 2.0,
        **env_kwargs: Any,
    ) -> None:
        super().__init__()
        from eval_robustness_ablation import NOISE_PRESETS, WRENCH_PRESETS
        from usv_rl.envs.usv_tracking_env import UsvTrackingEnv

        defaults = {
            "path_type": "scheme_a_mix",
            "maneuver_seconds": 55.0,
            "maneuver_cruise_speed": (0.55, 0.85),
            "init_pos_noise": 0.03,
            "init_psi_noise": 0.03,
            "init_vel_noise": 0.015,
            "early_termination": False,
            "q_ct": 450.0,
            "q_psi": 10.0,
            "q_u": 40.0,
            "q_v": 1.0,
            "q_r": 8.0,
            "r_thrust": 0.08,
            "r_dthrust": 0.75,
            "use_mode_energy": True,
            "r_cm": 0.08,
            "r_dm": 0.20,
            "drag_ff_gain": 1.0,
            "w_progress": 2.0,
            "reward_scale": 0.2,
            "hydro_dr_frac": 0.0,
            "thrust_delay_max_steps": 0,
        }
        defaults.update(env_kwargs)
        self._base = UsvTrackingEnv(**defaults)
        self.dt = self._base.dt
        self.t_max_thrust = float(self._base.t_max_thrust)
        self.d_t_max = float(self._base.d_t_max)
        self.contract_path = Path(contract_path)
        self.gp_snapshot = Path(gp_snapshot)
        self.wrench_levels = tuple(wrench_levels)
        self.noise_levels = tuple(noise_levels)
        self.mismatch_buckets = tuple(mismatch_buckets)
        for lvl in self.wrench_levels:
            if lvl not in WRENCH_PRESETS:
                raise ValueError(f"unknown wrench level: {lvl!r}")
        for lvl in self.noise_levels:
            if lvl not in NOISE_PRESETS:
                raise ValueError(f"unknown noise level: {lvl!r}")
        for bkt in self.mismatch_buckets:
            if bkt not in ("positive", "nominal", "negative"):
                raise ValueError(f"unknown mismatch bucket: {bkt!r}")
        self.action_smooth_weight = float(action_smooth_weight)
        self.surge_lag_weight = float(surge_lag_weight)

        self.observation_space = spaces.Box(-np.inf, np.inf, (OBS_V3_DIM,), dtype=np.float32)
        self.action_space = spaces.Box(-1.0, 1.0, (ACTION_V9_DIM,), dtype=np.float32)

        contract_doc = json.loads(self.contract_path.read_text(encoding="utf-8"))
        projection_mode = contract_doc.get("reference_projection_mode", "discrete_offset")
        lead_s = float(contract_doc["reference_lead_s"]) if "reference_lead_s" in contract_doc else None
        monotonic_window, window_back, window_ahead = reference_window_options(contract_doc)
        hydro_doc = contract_doc["hydro"]
        self.base_hydro = HydroParams(**{k: float(v) for k, v in hydro_doc.items() if k in _HYDRO_FIELDS})
        self._base.base_hydro = self.base_hydro
        self._base.cost_params = replace(
            self._base.cost_params, ff_xu=self.base_hydro.Xu, ff_xuu=self.base_hydro.Xuu,
        )

        self.gp = MultiChannelSparseGP.load(self.gp_snapshot)
        self.gp_trust = DualHypothesisGpTrustGate(self.base_hydro, LOCKED_WF_ESO_CONFIG, C02_TRUST_CONFIG)
        self.solver = FusionSolver.from_contract(self.contract_path, lib_path=solver_lib)
        self.controller = FusionController(
            self.solver,
            gp=self.gp,
            hydro=self.base_hydro,
            t_min=-self.t_max_thrust,
            t_max=self.t_max_thrust,
            dt_max=self.d_t_max,
            cruise=float(contract_doc.get("cruise_speed", 0.6)),
            reference_offset=int(contract_doc.get("reference_start_offset", 2)),
            projection_mode=projection_mode,
            lead_s=lead_s,
            monotonic_window=monotonic_window,
            search_window_back=window_back,
            search_window_ahead=window_ahead,
            symmetrize_z2=True,
            smooth_ood=True,
            gp_rti_max_passes=1,
            gp_trust=self.gp_trust,
        )
        self._prev_x: np.ndarray | None = None
        self._prev_u: np.ndarray | None = None
        self._prev_cmd_tick: int | None = None
        self._prev_obs: np.ndarray | None = None
        self._prev_executed = np.zeros(2)
        self._x_obs = np.zeros(6)
        self._obs_arcs = np.zeros(1)
        self._obs_kappas = np.zeros(1)
        self._obs_prog_idx = 0
        self._prev_action = np.zeros(ACTION_V9_DIM, dtype=np.float64)
        self._wrench = None
        self._noise = None
        self._wrench_level = "W0"
        self._noise_level = "N0"
        self._mismatch_bucket = "nominal"
        self._episode_solver_failures = 0

    def __getattr__(self, name: str) -> Any:
        base = self.__dict__.get("_base")
        if base is None:
            raise AttributeError(name)
        return getattr(base, name)

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        from eval_robustness_ablation import ExternalWrenchProfile, NavigationNoiseModel

        base = self._base
        base.reset(seed=seed, options=options)
        self._mismatch_bucket = str(base._rng.choice(self.mismatch_buckets))
        plant_hydro = _sample_mismatch_hydro(self.base_hydro, self._mismatch_bucket, base._rng)
        base.model.params = plant_hydro
        base.prev_thrust = np.zeros(2, dtype=np.float64)
        self.controller.reset_warmstart()

        self._prev_x = None
        self._prev_u = None
        self._prev_cmd_tick = None
        self._prev_obs = None
        self._prev_executed = np.zeros(2, dtype=np.float64)
        self._prev_action = np.zeros(ACTION_V9_DIM, dtype=np.float64)
        self._episode_solver_failures = 0

        self._wrench_level = str(base._rng.choice(self.wrench_levels))
        self._noise_level = str(base._rng.choice(self.noise_levels))
        ep_seed = seed if seed is not None else int(base._rng.integers(2**31 - 1))
        self._wrench = ExternalWrenchProfile.from_preset(self._wrench_level, ep_seed)
        self._noise = NavigationNoiseModel.from_preset(self._noise_level, ep_seed, base.max_steps + 2)

        ref = base.reference
        self._obs_arcs, self._obs_kappas = reference_arcs_and_curvature(
            ref.xs, ref.ys, ref.v_ref, ref.r_ref,
        )
        self._obs_prog_idx = 0
        self._x_obs = self._observe_plant()
        obs = self._build_obs()
        info = base._info(0.0)
        info.update(
            ds_prog=0.0,
            mismatch_bucket=self._mismatch_bucket,
            wrench_level=self._wrench_level,
            noise_level=self._noise_level,
            beta_gp=float(self.gp_trust.beta_gp),
        )
        return obs, info

    def _observe_plant(self) -> np.ndarray:
        base = self._base
        return (
            base.state.copy()
            if self._noise_level == "N0"
            else self._noise.corrupt(base.state, base.step_count)
        )

    def _build_obs(self) -> np.ndarray:
        base = self._base
        ref = base.reference
        self._obs_prog_idx = advance_progress(
            ref.xs, ref.ys, float(self._x_obs[0]), float(self._x_obs[1]), self._obs_prog_idx,
        )
        gp_res0 = self.controller.observer_gp_residual(self._x_obs, base.prev_thrust)
        return compose_observation_v3(
            self._x_obs, ref.xs, ref.ys, ref.psis, self._obs_kappas, ref.v_ref, ref.r_ref,
            self._obs_arcs, self._obs_prog_idx, base.prev_thrust, self.gp_trust, gp_res0,
            lookahead=base.lookahead,
        )

    def step(self, action: np.ndarray):
        from eval_robustness_ablation import forward_with_wrench

        base = self._base
        a = np.clip(np.asarray(action, dtype=np.float64).reshape(ACTION_V9_DIM), -1.0, 1.0)
        horizon_act = action_v9_to_horizon(a)
        ref = base.reference
        path = np.column_stack([ref.xs, ref.ys, ref.psis])
        profile = np.column_stack([ref.v_ref, np.zeros_like(ref.v_ref), ref.r_ref, ref.t])
        tick = int(base.step_count)
        tick_shift = 0 if self._prev_cmd_tick is None else tick - self._prev_cmd_tick
        held = base.prev_thrust.copy()
        target = self.controller.observer_state(self._x_obs)

        solver_ok = True
        try:
            u0, diag = self.controller.step(
                target, path, profile, held, (0.0, 0.0), 0.0,
                prev_x=self._prev_x, prev_u=self._prev_u, tick_shift=tick_shift,
                horizon_action=horizon_act, horizon_config=DEFAULT_HORIZON_V9_CONFIG,
            )
            u_next, _ = apply_thrust_limits(held, u0, self.t_max_thrust, self.d_t_max, self.dt)
            self.controller.commit(u_next)
            self._prev_x = np.array(diag.get("pred_x", diag.get("rollout_x")), dtype=np.float64)
            self._prev_u = np.array(diag.get("pred_u", diag.get("rollout_u")), dtype=np.float64)
            self._prev_cmd_tick = tick
        except FusionSolverError:
            solver_ok = False
            self._episode_solver_failures += 1
            self.controller.reset_warmstart()
            self._prev_x = self._prev_u = self._prev_cmd_tick = None
            u_next = held.copy()

        base.state = forward_with_wrench(base.model, base.state, u_next, self._wrench, t0_s=tick * self.dt)
        base.step_count += 1
        prev_s = base.traveled_s
        base._update_progress()
        ds_prog = base.traveled_s - prev_s

        reward = base._reward(u_next, ds_prog)
        i_p = base.prog_idx
        v_ref_p = float(ref.v_ref[i_p])
        surge_lag = max(0.0, v_ref_p - float(base.state[3]))
        act_diff = a - self._prev_action
        reward -= base.cost_params.reward_scale * (
            self.action_smooth_weight * float(np.sum(np.square(act_diff)))
            + self.surge_lag_weight * (surge_lag * surge_lag)
        )
        if not solver_ok:
            reward -= 5.0

        base._episode_max_ct = max(base._episode_max_ct, abs(base._last_e_ct))
        terminated, truncated, reason = base._check_done()
        if terminated:
            reward += base.success_bonus if reason == "success" else -base.failure_penalty
        base.prev_thrust = u_next
        self._prev_action = a

        x_obs_next = self._observe_plant()
        gp_h1 = self.controller.observer_gp_residual(self._x_obs, u_next)
        if not self.gp_trust.update(self._x_obs, u_next, x_obs_next, gp_h1, self.dt):
            self.gp_trust.reset()
        self._prev_obs = self._x_obs
        self._prev_executed = u_next
        self._x_obs = x_obs_next

        obs = self._build_obs()
        info = base._info(ds_prog, reason=reason)
        info.update(
            applied_thrust=u_next.copy(),
            action_v9=a.copy(),
            horizon_action=asdict(horizon_act),
            beta_gp=float(self.gp_trust.beta_gp),
            mismatch_bucket=self._mismatch_bucket,
            wrench_level=self._wrench_level,
            noise_level=self._noise_level,
            solver_ok=solver_ok,
            solver_failures=self._episode_solver_failures,
        )
        return obs, float(reward), terminated, truncated, info
