# Scheme A Learning & Fusion Research (`research/scheme_a/learning`)

本目录承载方案 A 的 GP 残差学习、WF-ESO/DOB 扰动观测器、融合闭环环境与 Horizon PPO v9/WO-9a 研究代码。

## 目录结构

| 路径 | 职责 |
| :--- | :--- |
| `learning/*.py`（核心运行模块） | `gp_model.py`、`fusion_controller.py`、`fusion_solver.py`、`fusion_env.py`、`horizon_ppo_v9.py`、`ppo_proposal_node.py`、`los_pid_controller.py`、`closed_loop_metrics.py`、`acceptance_metrics.py`、`maneuver_reference.py`（委托 `usv_rl.maneuver_reference`） |
| `learning/train_*.py`, `collect_*.py`, `dataset_builder.py` | 残差数据集构建、GP 离线训练与 Horizon PPO v9 训练入口 |
| `learning/calibrate_*.py`, `eval_*.py`, `audit_*.py`, `report_*.py`, `replay_*.py`, `run_ros2_*.py`, `verify_*.py` | 分阶段标定、消融评测、审稿复核与 ROS 2 SIL 审计脚本 |
| `learning/tests/` | 全部 21 个单元测试文件（通过 `conftest.py` 自动加载上层模块；`pytest research/scheme_a/learning/tests` 一键运行） |
| `../papers/` | 论文稿件、图表脚本与投稿审计（`paper_oe_v8/`、`paper_oe_v9/`） |
| `../src/` | 隔离的方案 A C++ ROS 2 源码树（`COLCON_IGNORE` 保护，不与 `usv_mpc_ws/src/` 冲突） |
