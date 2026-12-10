"""P1 架构解耦门禁测试：配置深合并与校验、轻依赖隔离、无反向依赖、旧权重兼容与注册表校验。"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

from usv_rl.config import CONFIGS_DIR, USV_RL_ROOT, deep_merge, load_configs, resolve_config_path
from usv_rl.paths import RL_MODELS


def test_deep_merge_preserves_unspecified_nested_keys():
    base = {"ppo": {"learning_rate": 3e-4, "gamma": 0.99, "clip_range": 0.2}, "items": [1, 2]}
    override = {"ppo": {"learning_rate": 5e-5}, "items": [3]}
    merged = deep_merge(base, override)
    assert merged == {"ppo": {"learning_rate": 5e-5, "gamma": 0.99, "clip_range": 0.2}, "items": [3]}
    # 入参不可被原地修改
    assert base["ppo"]["learning_rate"] == 3e-4
    assert base["items"] == [1, 2]


def test_load_configs_partial_override_merges_recursively(tmp_path):
    cfg_file = tmp_path / "partial.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "ppo_override": {"ppo": {"learning_rate": 1.0e-4}, "eval": {"n_episodes": 4}},
            "env_override": {"q_ct": 200.0},
        }),
        encoding="utf-8",
    )
    default_ppo, default_env = load_configs(None)
    ppo_cfg, env_cfg = load_configs(cfg_file)
    assert ppo_cfg["ppo"]["learning_rate"] == 1.0e-4
    assert ppo_cfg["ppo"]["clip_range"] == default_ppo["ppo"]["clip_range"]
    assert ppo_cfg["eval"]["n_episodes"] == 4
    assert ppo_cfg["eval"]["path_type"] == default_ppo["eval"]["path_type"]
    assert env_cfg["q_ct"] == 200.0
    assert env_cfg["q_psi"] == default_env["q_psi"]


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ({"unknown_top": {}}, "root"),
        ({"ppo_override": {"typo_key": 1}}, "ppo_override"),
        ({"ppo_override": {"ppo": {"clip_rang": 0.1}}}, "ppo_override.ppo"),
        ({"ppo_override": {"policy_kwargs": {"bad_arg": 1}}}, "ppo_override.policy_kwargs"),
        ({"ppo_override": {"fusion": {"bad_fusion": True}}}, "ppo_override.fusion"),
        ({"env_override": {"nonexistent_env_param": 1.0}}, "env_override"),
    ],
)
def test_load_configs_rejects_unknown_keys(tmp_path, payload, match):
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        load_configs(cfg_file)


def test_config_hierarchy_and_legacy_path_resolution():
    assert (CONFIGS_DIR / "base" / "env.yaml").is_file()
    assert (CONFIGS_DIR / "base" / "ppo.yaml").is_file()
    assert (CONFIGS_DIR / "release" / "v7_fusion_v6.yaml").is_file()
    assert (CONFIGS_DIR / "release" / "v8_fusion_dob.yaml").is_file()
    assert resolve_config_path(USV_RL_ROOT / "configs" / "v8_fusion_dob.yaml").parent.name == "release"
    assert resolve_config_path(USV_RL_ROOT / "configs" / "v6_energy.yaml").parent.name == "archive"
    ppo_cfg, env_cfg = load_configs(CONFIGS_DIR / "release" / "v8_fusion_dob.yaml")
    assert ppo_cfg["policy_kwargs"]["equivariant_z2_se2"] is True
    assert ppo_cfg["fusion"]["dob_enabled"] is True
    assert env_cfg["use_mode_energy"] is True


def test_evaluate_does_not_import_train():
    eval_src = (USV_RL_ROOT / "usv_rl" / "evaluate.py").read_text(encoding="utf-8")
    tree = ast.parse(eval_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert node.module != "usv_rl.train" and not node.module.startswith("usv_rl.train."), (
                f"发现反向依赖: {node.module}"
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "usv_rl.train" and not alias.name.startswith("usv_rl.train."), (
                    f"发现反向依赖: {alias.name}"
                )


def test_lightweight_modules_import_without_training_stack():
    """纯 NumPy 核心模块不得依赖 gymnasium / torch / stable_baselines3。"""
    script = """
import sys
for blocked in ("gymnasium", "torch", "stable_baselines3"):
    sys.modules[blocked] = None
import usv_rl
import usv_rl.observation
import usv_rl.dynamics
import usv_rl.maneuver_reference
import usv_rl.reference
import usv_rl.contracts
import usv_rl.config
import usv_rl.paths
print("OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"轻量导入失败:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"


def test_artifact_registry_schema_and_configs():
    reg_path = USV_RL_ROOT / "artifacts" / "REGISTRY.yaml"
    assert reg_path.is_file()
    reg = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
    assert reg["schema_version"] == 1
    assert "scheme_c_v5" in reg["models"]
    assert "scheme_a_v7_fusion_v6" in reg["models"]
    for name, entry in reg["models"].items():
        cfg = USV_RL_ROOT / entry["config"]
        assert cfg.is_file(), f"REGISTRY 条目 {name} 指向的配置不存在: {cfg}"


@pytest.mark.parametrize(
    ("rel_dir", "expect_equivariant"),
    [
        ("v5/s4_dr", False),
        ("v7_fusion_v6/s4_dr", True),
    ],
)
def test_saved_release_checkpoints_load_and_match_onnx(rel_dir, expect_equivariant):
    """验证模块迁移后，历史保存的 MlpPolicy 与 EquivariantActorCriticPolicy 仍可无损反序列化。"""
    import onnxruntime as ort
    from stable_baselines3 import PPO
    from stable_baselines3.common.vec_env import DummyVecEnv, VecNormalize
    from usv_rl.envs import UsvTrackingEnv
    from usv_rl.policies import EquivariantActorCriticPolicy, SymmetricVecNormalize

    model_dir = RL_MODELS / rel_dir
    model_zip = model_dir / "model.zip"
    vn_pkl = model_dir / "vecnormalize.pkl"
    onnx_path = model_dir / "policy_physical_n.onnx"
    if not (model_zip.is_file() and vn_pkl.is_file() and onnx_path.is_file()):
        pytest.skip(f"本地未找到冻结产物: {model_dir}")

    venv = DummyVecEnv([lambda: UsvTrackingEnv(path_type="straight")])
    try:
        vn = VecNormalize.load(str(vn_pkl), venv)
        vn.training = False
        vn.norm_reward = False
        model = PPO.load(str(model_zip), device="cpu")
        if expect_equivariant:
            assert isinstance(vn, SymmetricVecNormalize)
            assert isinstance(model.policy, EquivariantActorCriticPolicy)

        raw = np.random.default_rng(123).normal(0.0, 1.0, (8, 43)).astype(np.float32)
        norm = vn.normalize_obs(raw.copy())
        sb3_actions = np.asarray(model.predict(norm, deterministic=True)[0])
        expected_n = np.clip(sb3_actions, -1.0, 1.0) * 25.0

        sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
        onnx_n = sess.run(["thrust"], {"obs": raw})[0]
        np.testing.assert_allclose(onnx_n, expected_n, atol=1e-3)
    finally:
        venv.close()
