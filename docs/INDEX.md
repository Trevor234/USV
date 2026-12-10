# USV 项目文档总索引

本目录为整个 USV 单仓（MPC 实船控制、RL 策略训练、方案 A 融合研究、VRX/SITL 仿真与部署）的**唯一文档导航入口**。

## 1. 模块快速入口

| 模块 | 目录 / 入口 | 说明 |
| :--- | :--- | :--- |
| ROS 2 实船与仿真工作空间 | [usv_mpc_ws/README.md](../usv_mpc_ws/README.md) | 方案 A/B C++ MPC、规划、安全监控、`usv_bringup` 与 `usv_rl_ros` |
| 强化学习训练与导出 | [usv_rl/README.md](../usv_rl/README.md) | 方案 C / 方案 A 融合 PPO 训练、`usv_rl` 纯 NumPy 契约与 ONNX 导出 |
| 定版 RL 权重注册表 | [usv_rl/artifacts/REGISTRY.yaml](../usv_rl/artifacts/REGISTRY.yaml) | 定版 `model.zip` / `vecnormalize.pkl` / ONNX 路径与冻结 Tag 索引 |
| 方案 A 研究与论文代码 | [research/scheme_a/README.md](../research/scheme_a/README.md) · [learning/README.md](../research/scheme_a/learning/README.md) | 隔离的 GP 残差 + WF-ESO/DOB + Horizon PPO v9/WO-9a 研究栈与论文目录 |
| PI5 实船发布与切换工具 | [deploy/README.md](../deploy/README.md) | 发布基线采证、`usv-scheme` 切换与 systemd 服务单元 |

## 2. 架构与接口契约（`docs/architecture/` 与受基线校验锁定的契约）

* [Pi5 ↔ 飞控链路数据流](architecture/pi_fcu_link_dataflow.md)
* [方案 B MANUAL RC 覆写契约](architecture/scheme_B_manual_rc_contract.md)
* [VRX 船模与水动力配置](architecture/vrx_model_hydrodynamics.md)
* [MPC 算法优化与求解器评审](architecture/mpc_algorithm_optimization_review.md)
* [MAVLink 帧录制改动说明](architecture/mavlink_frame_recording_changes.md)
* [ROS 2 话题契约](../usv_mpc_ws/docs/topic_contract.md)（*由基线脚本路径锁定，保留在 `usv_mpc_ws/docs/`*）
* [P0 数据契约规范](../usv_mpc_ws/docs/research/p0_data_contract.md)（*同上*）
* [Rosbag 录制规范](../usv_mpc_ws/docs/bag_recording.md)（*同上*）

## 3. 运行与部署手册（`docs/runbooks/`）

* [实船与仿真运行手册（Runbook）](runbooks/runbook.md)
* [树莓派 5 实船部署指南](runbooks/pi5_deploy.md)
* [Jetson Orin 迁移手册](runbooks/jetson_orin_migration.md)
* [水动力参数辨识指南（换推进器版）](runbooks/参数辨识指南_换推进器版.md)

## 4. 实船部署与变更记录（`docs/deploy_records/`）

* [2026-09-12 MPC 更新记录](deploy_records/20260912_mpc_update_01.md)
* [2026-10-09 代码审查与安全修复](deploy_records/20261009_code_review_safety_fixes.md)
* [2026-10-09 RTK / NTRIP 修复](deploy_records/20261009_rtk_ntrip_fix.md)
* [2026-11-12 Pi5 发布基线（76b6dc93）](deploy_records/pi5-20261112T142050Z-76b6dc939246_release_baseline.md)
* [2026-11-12 Pi5 候选历史（76b6dc93）](deploy_records/pi5-20261112T142050Z-76b6dc939246_candidate_history.md)
* [2026-11-12 Pi5 发布基线（5cf562ed）](deploy_records/pi5-20261112T150424Z-5cf562ed290b_release_baseline.md)

## 5. 教程与学习资料（`docs/tutorials/`）

* [强化学习完整教程（USV 方案 C）](tutorials/rl_tutorial.md)（配套可运行示例见 [usv_rl/docs/examples/README.md](../usv_rl/docs/examples/README.md)）
* [方案 A 完整知识点学习清单](tutorials/方案A_完整知识点学习清单.md)
* [方案 A 代码九讲（完整版）](tutorials/方案A_代码九讲_2026-10-13.md) · [通俗版](tutorials/方案A_代码九讲_通俗版.md)
* [Research A 入门教程](tutorials/research_A_tutorial.md)

## 6. 历史里程碑归档（`docs/archive/`）

* `archive/2026-10_mpc_research/`：2026 年 10 月 NMPC 迟到解修复、v5 ONNX 物理推力缩放验收、P0 审查及组会汇报资产。
* `archive/2026-11_scheme_a_fusion/`：2026 年 11 月 GP 残差与 PPO 融合技术报告、`energy_opt` / `ppo_fusion_opt` 阶段选型记录、PPO 研究进展评审与绘图脚本。
