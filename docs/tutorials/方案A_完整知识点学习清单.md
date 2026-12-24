# 方案 A（USV 预测控制 + GP + WF-ESO + PPO）完整知识点学习清单

> **使用说明**：本清单全面覆盖「方案 A」从**控制底座、动力学建模、安全执行架构（P0/P1/M4/F6）、稀疏 GP、双假设 WF-ESO、acados NMPC、PPO 演进（v5–v8 $\to$ v9）到 C++ ROS 2 部署与审计验证**的全部核心知识点。每个知识点均以**「一个词 + 一句话」**凝练定义，方便你按模块勾选并逐项展开深学。

---

## 学习路线图（建议按序推进）

1. **先清术语与边界（模块 1–2）**：分清仓库命名差异，吃透 Fossen 三自由度艇体与路径制导几何。
2. **理解工程安全底座（模块 3）**：看懂方案 A 为什么先把 `Worker/Regulator`、回执锚点、租约与模型事务做硬。
3. **掌握核心算法链路（模块 4–8）**：逐层攻克 `acados` 动力学 NMPC $\to$ $\mathbb{Z}_2$ 稀疏 GP $\to$ 双假设 WF-ESO（`c02`） $\to$ 首步 PPO 到时域级 `v9` PPO 的演进逻辑。
4. **落地部署与审计（模块 9–10）**：看清 JSON 快照如何在 C++ Eigen 内联运行、如何通过 Python/C++ 对拍与 ROS 2 审核，以及当前的局限边界。

---

## 模块一：术语谱系与整体路线

- [ ] **研究方案 A**：基于动力学 `scheme=B` 打造的完整研究架构，集成安全监管、版本化模型切换、GP 残差补偿、双假设观测器与 PPO 融合（区别于旧运动学 `scheme=A`）。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L72-L99)〕
- [ ] **仓库 `scheme=A`**：`usv_mpc_ws` 中早期仅输出 `cmd_vel`（`[u_surge, r_yaw]`）且运行在 `GUIDED` 模式的 C++ 运动学 MPC 控制器。〔[usv_mpc_ws README](file:///home/trevor/USV/usv_mpc_ws/README.md#L39-L48)〕
- [ ] **仓库 `scheme=B`**：直接在 `MANUAL + RC 覆写` 契约下输出双桨推力 `[T_L, T_R]` 的 C++ 动力学 NMPC，是研究方案 A 的基础控制器。〔[usv_mpc_ws README](file:///home/trevor/USV/usv_mpc_ws/README.md#L39-L48)〕
- [ ] **仓库 `scheme=C`**：`usv_rl` 下纯强化学习 PPO 端到端推力跟踪研究线，作为方案 A 引入学习建议器的早期前置技术积累。〔[usv_rl README](file:///home/trevor/USV/usv_rl/README.md#L1-L16)〕
- [ ] **Option A vs Option B**：在最新 Ocean Engineering 论文支线中，Option A（方案 A）指 `NMPC+GP+DOB+PPO` 融合路线，Option B（方案 B）指无 PPO 的纯控制论自适应 `GP+DOB-NMPC`。〔[Phase D 路线图](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_work/phase_d_ppo_upgrade_roadmap.md#L45-L49)〕
- [ ] **r1 $\to$ r2 $\to$ v8 $\to$ v9 演进**：方案 A 融合层经历了 `r1` 全冷启退化、`r2` 热启动修复、`v8` 首步推力软引导，最终演进为 `v9` 时域级参考整形。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L7-L16)〕
- [ ] **Energy v2 冻结契约**：统一锁定预测步数 $N=20$、控制步长 $\Delta t=0.2\text{ s}$、巡航 $0.6\text{ m/s}$、单桨 $\pm 25\text{ N}$ 与变化率 $80\text{ N/s}$ 的基准合同。〔[tab1_parameters_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/tables_zh/tab1_parameters_zh.tex#L12-L13)〕

---

## 模块二：USV 动力学建模与路径制导

- [ ] **Fossen 3-DOF 模型**：以位姿 $\eta=(x, y, \psi)^\top$ 与艇体速度 $\nu=(u, v, r)^\top$ 描述水面艇纵荡、横荡、艏摇三自由度耦合运动。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L11-L17)〕
- [ ] **欠驱动双桨分配**：横荡无直接驱动，仅通过双推进器推力之和 $T_L+T_R$ 产生纵荡力、推力之差 $d_T(T_R-T_L)$ 产生艏摇力矩。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L144)〕
- [ ] **附加质量与耦合惯性阵**：刚体与水动力附加质量构成含横荡-艏摇交叉项 $Y_{\dot r}, N_{\dot v}$ 的 $3\times 3$ 惯性矩阵 $M$，并用于计算 $M^{-1}$。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L115-L127)〕
- [ ] **线性与二次水动力阻尼**：对纵荡、横荡、艏摇速度施加线性与二次绝对值阻力项（含纵荡 $X_u, X_{uu}$ 与艏摇 $N_r, N_{rr}$ 等）。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L137-L143)〕
- [ ] **4 子步 RK4 积分**：在每个 $0.2\text{ s}$ 控制步内执行 4 次四阶龙格-库塔积分，保证 Python、C++ 与 `acados` 离散动力学逐位对齐。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L178-L190)〕
- [ ] **Lag-Contouring 误差投影**：将船体与参考点的位姿差投影至路径切向（沿迹滞后 $e_{\mathrm{lag}}$）与左法向（横向偏离 $e_{\mathrm{ct}}$）以实现更强贴线追踪。〔[03_methodology.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_work/paper_oe_v8/manuscript/sections/03_methodology.tex#L67-L72)〕
- [ ] **单调弧长进度窗口制导**：限制最近点搜索在当前进度索引的局部前后窗口内并强制 $I_k = \max(I_{k-1}, n_k)$，彻底消除八字形交叉路径的跳变。〔[sections.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/paper_oe_k/manuscript/sections.tex#L52-L60)〕
- [ ] **参考前置时间与航向展开**：先在折线投影时间上叠加前置时间 `lead_s` 采样未来 $N+1$ 步参考，再相对船体姿态连续展开航向角以防止 $\pm\pi$ 跳变。〔[fusion_controller.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/fusion_controller.py#L633-L652)〕
- [ ] **圆弧倒角与 TOPP 速度剖面**：任务规划层将 GPS 航点转为 ENU 坐标并通过圆弧倒角平滑转角，再按物理推力极限规划时间最优速度剖面。〔[usv_mpc_ws README](file:///home/trevor/USV/usv_mpc_ws/README.md#L34-L127)〕
- [ ] **三类被控对象与六档扰动**：以 `manifest`、`nominal`、`negative_combination` 三类水动力配置交叉 `R0–R5`（`W0–W2` 外力力矩与 `N0–N2` RTK 噪声）构建全向测试矩阵。〔[eval_robustness_ablation.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/eval_robustness_ablation.py#L47-L69)〕

---

## 模块三：确定性安全执行架构（P0 / P1 / M4 / F6）

- [ ] **P0 基准与契约修复**：修复迟到解注入、ONNX 单位缺失（1 N 爬行缺陷）与录包缺项，确立同锁输入冻结与时间-状态对齐规则。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L105-L129)〕
- [ ] **P1 Worker-Regulator 解耦**：将重计算求解线程放入独占 `acados` 的 `Worker` 进程，由固定 $5\text{ Hz}$ 节拍的 `Regulator` 负责状态准备与候选裁决。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L133-L145)〕
- [ ] **硬时间窗与截止门限**：设定控制周期 $T=200\text{ ms}$、候选准入截止 $150\text{ ms}$ 与发布预算 $5\text{ ms}$，超时候选一律丢弃并触发保持/降级。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L146-L160)〕
- [ ] **M4 唯一输出主权**：物理控制命令只能由 `Regulator` 通过认证通道发布，求解 Worker 与强化学习策略均无权直接驱动执行器。〔[03_methodology.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_work/paper_oe_v8/manuscript/sections/03_methodology.tex#L5-L35)〕
- [ ] **PlantReceipt v3 与 HoldClose v2**：升级植物回执消息以显式记录 `state_sample_sim_ns`、`planned_window_end_sim_ns` 和 `clock_identity`，精确对齐状态转移时间域。〔[GP+PPO 修改总结](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E4%BF%AE%E6%94%B9%E6%80%BB%E7%BB%93_2026-11-18.md#L25-L30)〕
- [ ] **Anchor Mismatch 拒绝门**：激活候选时复核实际执行锚点推力是否仍等于提交 `SolveJob` 时的冻结假设，若发生漂移则具名拒绝。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L210-L227)〕
- [ ] **Worker 活性与能力租约**：通过 `pidfd` 监测进程退出与 $200\text{ ms}$ 心跳/$600\text{ ms}$ 租约监测进程卡死（如 `SIGSTOP`），超时即切换降级策略。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L271-L279)〕
- [ ] **Scoped Epoch 换代隔离**：当任务或配置绑定变化时在同锁内平稳退役旧 Epoch 并开启新代，保持全局 `job_id` 单调递增而不终止服务。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L317-L335)〕
- [ ] **F6 在线 GP 快照事务**：利用 `GpSnapshotRegistry`（上限 8 个条目）按 `target_tick` 调度切换 GP 快照或回退零残差，并绑定标称水动力 SHA-256。〔[p1_gp_snapshot.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_gp_snapshot.hpp#L23-L90)〕
- [ ] **CDR 资源上界静态断言**：在编译期锁定 `SolveJob`（`7361` 字节）与 `SolveCandidate`（`9708` 字节）的精确 CDR1 序列化上限，杜绝实时内存越界。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L91-L92)〕
- [ ] **Shipboard Dry-Run 物理隔离**：实船干跑模式下强制屏蔽全部物理推力发布与 PPO 提案（`dry_run_no_ppo`），并由数据集构建器硬拒收干跑日志。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L59-L60)〕
- [ ] **MANUAL + RC 覆写实船契约**：严格沿用生产 `scheme=B` 的飞控模式准入（仅允许 `MANUAL` 经由 RC 通道覆写下发双桨 PWM），严禁误改回 `GUIDED` 模式。〔[档案全景分析](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/docs/scheme_a/00_overview/%E6%96%B9%E6%A1%88A_%E6%A1%A3%E6%A1%88%E5%85%A8%E6%99%AF%E5%88%86%E6%9E%90_2026-10-26.md#L90-L99)〕
- [ ] **外围安全监控与 Failsafe**：独立安全节点持续监测电子围栏、电池电压、求解器与心跳看门狗，发生越界或失联时立即触发 `HOLD/RTL` 接管保护。〔[usv_mpc_ws README](file:///home/trevor/USV/usv_mpc_ws/README.md#L35-L128)〕

---

## 模块四：动力学 NMPC 与 `acados` 求解器

- [ ] **8 维增广状态向量**：在物理状态 $[x, y, \psi, u, v, r]^\top$ 后拼接上一拍推力 $\bar T = [T_{L,\mathrm{prev}}, T_{R,\mathrm{prev}}]^\top$，在离散动力学中精确赋值 $\bar T_{k+1} = u_k$。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L165-L190)〕
- [ ] **31 维全局参数 `p_global`**：打包 19 项水动力参数、6 项状态权重 $Q$、2 项模态控制权重 $R$、2 项增量权重 $R_d$、终端倍数 $Q_f$ 与阻力前馈增益，免编译热更新数值配置。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L54-L65)〕
- [ ] **12 维阶段参数 `p`**：每个预测阶段传入 6 维参考 $x_{\mathrm{ref}}$、3 维 GP/ESO 速度残差增量 $\delta\nu_k$，以及 2 维 $q_\pi$ 和首步权重 $\beta_\pi$（在 v9 中 $\beta_\pi=0$）。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L171-L201)〕
- [ ] **Energy v2 阻力前馈代价**：将控制惩罚分为共模与差模两路，其中共模推力围绕标称稳态纵荡阻力前馈 $T_{\mathrm{cm,ff}} = D_u(u^\star)/2$ 最小化，降低无谓推力对耗。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L204-L233)〕
- [ ] **单位圆航向残差**：在 `NONLINEAR_LS`（13 维阶段残差 / 7 维终端残差）中用 $(\sin\psi-\sin\psi^\star,\ \cos\psi-\cos\psi^\star)$ 度量航向误差，兼顾周期性与半正定 Gauss-Newton Hessian。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L207-L240)〕
- [ ] **首步变化率约束 `con_h_expr_0`**：专门补齐第 0 步控制量 $u_0$ 相对已执行推力锚点 $u_{\mathrm{prev}}$ 的变化率约束，确保真正下发的指令绝不突破 $80\text{ N/s}$。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L256-L259)〕
- [ ] **`SQP_RTI` 与全稠密 HPIPM**：每拍执行单次 SQP 实时迭代（`FULL_CONDENSING_HPIPM`），在硬约束保障下将单次求解压到约 $0.28\text{ ms}$。〔[regenerate_acados_codegen.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_acados/scripts/regenerate_acados_codegen.py#L300-L305)〕
- [ ] **CandidateReady 热启动递推**：只有当求解候选通过所有检查并就绪时才调用 `accept_candidate()` 推进移位热启动序列，避免未接纳状态污染与每拍冷启退化。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L100-L103)〕

---

## 模块五：$\mathbb{Z}_2$ 对称稀疏变分高斯过程（GP）

- [ ] **0.2 s 速度残差数据集**：严格按合格 `ok` 回执窗口提取实际速度变化减去 4 子步标称 RK4 预测后的增量 $(\Delta u, \Delta v, \Delta r)$，并与 `train / calibration / final_test` 物理隔离切分。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L58-L60)〕
- [ ] **5 维 GP 输入空间**：以当前艇体速度与保持推力 $b = (u, v, r, T_L, T_R)^\top$ 为自变量，在预测积分末态直接叠加 3 维速度残差。〔[gp_model.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/gp_model.py#L28-L34)〕
- [ ] **Titsias 稀疏变分 GP**：为 3 个速度通道分别用 K-Means 选取 $M=64$ 个诱导点并拟合 ARD-RBF 核，将推断复杂度降至确定性 $O(M)$。〔[gp_model.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/gp_model.py#L1-L110)〕
- [ ] **$\mathbb{Z}_2$ 镜像增强与对称预测**：训练时利用镜像变换 $(u,-v,-r,T_R,T_L)\mapsto(\Delta u,-\Delta v,-\Delta r)$ 扩增样本，推理时平均原分支与镜像分支以消除转向偏置。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L66-L67)〕
- [ ] **$C^1$ 立方 OOD 衰减包络**：综合特征超盒越界量与到最近诱导点标准化距离（$0.75$ 倍阈值起坡），通过平滑三次多项式 $\omega(t)=(1-t)^2(1+2t)$ 衰减外推输出并限幅在 $\pm 0.35$ 内。〔[03_methodology.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_work/paper_oe_v8/manuscript/sections/03_methodology.tex#L49-L53)〕
- [ ] **零外依赖 C++ 推理引擎**：用纯 C++ 标准库加载 `gp-snapshot-v1` JSON 并用栈数组跳过无用方差计算，与 Python 均值差异 $\le 7.1\times 10^{-14}$。〔[GP+PPO 技术报告](file:///home/trevor/USV/docs/scheme_a_fusion/%E6%96%B9%E6%A1%88A_GP%E6%AE%8B%E5%B7%AE%E4%B8%8EPPO%E8%9E%8D%E5%90%88%E7%A0%94%E5%8F%91%E6%8A%80%E6%9C%AF%E6%8A%A5%E5%91%8A_2026-11-20.md#L68-L126)〕
- [ ] **滚动冻结时域残差**：提交作业前沿移位热启动或受限反馈滚动展开轨迹评估 20 步残差（终端槽位 $k=20$ 严格置零），并计算 63 维 IEEE-754 SHA-256 摘要供 Worker 校验。〔[p1_gp_snapshot.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_gp_snapshot.hpp#L34-L156)〕

---

## 模块六：双假设世界坐标系 WF-ESO 与 `c02` 门控

- [ ] **固定 GP 反号失配失效**：当船体水动力偏移方向与 GP 训练数据相反时，固定置信度的 GP 会预测出错误符号的残差，迫使控制器同时对抗外扰与错误先验。〔[sections.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/paper_oe_k/manuscript/sections.tex#L6)〕
- [ ] **世界坐标系扩张观测器（WF-ESO）**：将未建模广义力积分留在世界（惯性）坐标系下而非艇体坐标系下，避免快速转艏时把常值风流扰动当成剧烈时变力。〔[p1_world_dob.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_world_dob.hpp#L94-L144)〕
- [ ] **耦合惯性阵与径向限幅**：利用含横荡-艏摇耦合的完整矩阵 $M$ 和 $R(\psi_k)$ 映射速度新息与世界力，并以极点 $(0.80, 0.86)$ 计算增益且对力按矢量范数限幅。〔[p1_world_dob.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_world_dob.hpp#L37-L174)〕
- [ ] **双假设并行预测（$H_0$ vs $H_1$）**：同时维护停用 GP 的标称 WF-ESO（$H_0$）与叠加 GP 增量的 WF-ESO（$H_1$），仅当两分支更新均合法时才原子提交状态。〔[p1_gp_trust_gate.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_gp_trust_gate.hpp#L67-L122)〕
- [ ] **归一化新息似然门控**：按固定尺度 $D_\sigma=\operatorname{diag}(0.02, 0.02, 0.01)$ 归一化新息，利用误差能量差 $\|z_0\|^2 - \|z_1\|^2$ 与假设分离度 $d^2=\|z_0-z_1\|^2$ 驱动信任得分。〔[p1_gp_trust_gate.hpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/src/p1_gp_trust_gate.hpp#L81-L106)〕
- [ ] **`c02` 无正则证据保留特性**：在 `c02` 配置中置零广义力正则惩罚（$\gamma_d=0, \alpha_{\min,w}=0$），使两分支新息重合的直航段不再遗忘已有信任得分。〔[sections.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/paper_oe_k/manuscript/sections.tex#L135)〕
- [ ] **输出凸组合与 $\mathbb{Z}_2$ 等变门控**：用滤波后的信任权重 $\beta_{\mathrm{GP}}\in[0,1]$ 对两分支速度与世界力做凸组合并缩放 GP 预测，严格保持左右舷反射对称。〔[sections.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_adaptive_gp_nmpc_work/paper_oe_k/manuscript/sections.tex#L209-L216)〕
- [ ] **一致 ISS 稳定性证明**：借助精确有理数 Schur 递推验证参考观测误差阵收缩，证明混合估计误差对任意 $\beta_k\in[0,1]$ 序列一致满足输入到状态稳定性。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L54-L69)〕

---

## 模块七：PPO 在方案 A 中的早期演进（v5–v8 到 D12）

- [ ] **v1–v5 奖励迭代与防作弊**：通过重构终端奖惩、进度权重、取消训练期早停、动作空间归一化与横向折线投影，逐一堵住倒车自尽、刷进度和直冲终点等漏洞。〔[usv_rl README](file:///home/trevor/USV/usv_rl/README.md#L30-L39)〕
- [ ] **契约式 ONNX 导出**：`export_policy.py` 将冻结的 `VecNormalize` 统计量、$\pm 1$ 裁剪与 $\times 25\text{ N}$ 缩放折叠进 ONNX，并经独立参考验证与 SHA-256 manifest 硬绑定。〔[export_policy.py](file:///home/trevor/USV/usv_rl/usv_rl/export_policy.py#L86-L318)〕
- [ ] **观测契约 `ppo-obs-v2` 对齐**：将航向与参考速度索引从时间索引改为单调进度索引 `prog_idx`，并统一前瞻点与 `post_update` 时序，扭转旧契约下融合无效的局面。〔[EXECUTION_RECORD.md](file:///home/trevor/USV/docs/scheme_a_fusion/ppo_fusion_opt/EXECUTION_RECORD.md#L18-L69)〕
- [ ] **v8 首步推力软引导**：在 `acados` 第 0 步代价加入 $\lambda_{\mathrm{eff}}\|\boldsymbol{T}_0 - q_\pi\|_2^2$（$\lambda_\pi=0.01$）并按曲率、误差与 GP 不确定度做 `smooth_c1` 平滑门控。〔[03_methodology.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v8_work/paper_oe_v8/manuscript/sections/03_methodology.tex#L87-L111)〕
- [ ] **首步推力权限天花板**：当首步推力贴近 $\pm 25\text{ N}$ 或 $16\text{ N/step}$ 变化率约束，或者下一拍 `SQP_RTI` 重优化时，仅偏置第 0 步推力的策略几乎失去调节杠杆。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L6-L139)〕
- [ ] **WP-D0 零 RL 杠杆探测**：在不训练神经网络前提下扫描航向补偿、$\beta_{\mathrm{GP}}$、ESO 衰减 $\rho_{\mathrm{ESO}}$ 与前置时间 $\ell$，确认纯调 $\beta_{\mathrm{GP}}$ 收益微弱而时域整形存在显著空间。〔[d0_leverage_summary.md](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/d0_probe/d0_leverage_summary.md#L11-L17)〕
- [ ] **`D12` 解析物理先验**：基于 WP-D0 锁定的斜航力与曲率前馈 $\psi_D=\operatorname{clip}_{0.25}(0.05w_{b,v}+0.50\kappa_{\mathrm{ahead}})$、$\rho_{\mathrm{ESO}}=0.98$ 与前置 $0.20\text{ s}$，作为无需训练的强基准。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L80-L192)〕

---

## 模块八：v9 时域级物理引导等变 PPO（核心算法）

- [ ] **56 维观测契约 `ppo-obs-v3`**：在 43 维运动学与 8 点前瞻基础上拼接 13 维双假设新息范数、$\beta_{\mathrm{GP}}$、机体系估计力/力矩与 stage-0 GP 增量。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L288-L337)〕
- [ ] **`d12_residual_4d` 四维时域动作**：围绕 `D12` 先验输出有界航向校正 $\delta\psi\in[-0.35, 0.35]\text{ rad}$、法向偏移 $\delta n\in[-0.25, 0.25]\text{ m}$、艏摇速度偏置 $\delta r\in[-0.25, 0.25]\text{ rad/s}$ 与前置时间 $\ell\in[0.14, 0.34]\text{ s}$。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L247-L266)〕
- [ ] **全时域梯度传递机制**：通过移动和衰减整个 $N=20$ 步预测时域的参考轨迹（法向偏置按 $0.98^j$ 衰减），让优化器即使在首步受限时也能跨多步重新分配推力。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L23-L139)〕
- [ ] **$SE(2)$ 不变性与掩码**：在进入神经网络前利用 `OBS_V3_SE2_MASK` 屏蔽绝对航向 $(\sin\psi, \cos\psi)$ 并全程采用机体系特征，使策略严格不随全局坐标系平移旋转而变。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L70-L71)〕
- [ ] **混合奇偶 $\mathbb{Z}_2$ 等变网络**：利用 `56->128->128->4` 双支平均架构与动作奇偶向量 $s=(-1, -1, -1, +1)$，保证左右舷镜像时 $(\delta\psi, \delta n, \delta r)$ 严格反号而前置时间 $\ell$ 保持不变。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L73-L416)〕
- [ ] **对称归一化 `SymmetricVecNormalizeV3`**：训练更新 `RunningMeanStd` 时同步注入镜像观测并强制奇对称通道均值为零、推力统计量共享，避免破坏等变性。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L164-L358)〕
- [ ] **近零残差策略初始化**：将网络最后一层按 `orthogonal_(gain=0.01)` 和零偏置初始化，使 PPO 从稳定可靠的 `D12` 解析先验附近平滑起步。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L396-L399)〕
- [ ] **`HorizonFusionEnv` 1-tick 同构环境**：在闭环训练步内嵌入真实 `acados` 求解器且用上一拍保持推力 `u_held` 推进被控对象，使延迟时序与实时 C++ 运行时完全对齐。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L1085-L1157)〕
- [ ] **防掉速与平滑整形奖励**：在 `q_ct=1800` 横向跟踪主项之外引入 `surge_lag_weight=15.0` 与 `action_smooth_weight=0.01`，防止策略通过减速换取贴线误差下降。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L844-L1136)〕
- [ ] **五随机种子校准锁**：在 108 个标定工况上以 5 个种子（`42, 101, 202, 303, 404`）各训练 393,216 步并全部击败 `D12` 后，无泄漏锁定中位数检查点 `s42_best_cte`。〔[multiseed_r5_calibration_summary.md](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/d1_multiseed/multiseed_r5_calibration_summary.md#L1-L40)〕

---

## 模块九：C++ Eigen 运行时、ROS 2 集成与实证审核

- [ ] **纯 JSON 策略快照（`p1-horizon-policy-v2`）**：将归一化统计、反射矩阵、动作映射参数及 24,324 个权重封装为单一 JSON 文件，完全摆脱外部 ONNX 进程与 IPC 延迟。〔[horizon_ppo_v9.py](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/learning/horizon_ppo_v9.py#L702-L756)〕
- [ ] **C++ Eigen 进程内推理**：在 `Regulator` 控制线程中直接运行 `p1_horizon::HorizonPolicySnapshot`，Release 单线程策略推理仅 `0.0170 ms`、完整管道 `0.0218 ms`。〔[cpp_parity_and_timing_report.md](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/d1b_cpp/cpp_parity_and_timing_report.md#L19-L24)〕
- [ ] **任务级参考缓存失效修复**：在 `regulator.cpp` 中改为仅当任务版本 `s.version.task` 变化时重置 `horizon_ref_cache`，修复了 `/path/reference` 5 Hz 重发清零单调进度索引的缺陷。〔[regulator.cpp](file:///home/trevor/scheme_a/worktrees/usv_scheme_a_wt/research/scheme_a/src/usv_research_safety_cpp/regulator.cpp#L912-L916)〕
- [ ] **跨语言数值与反射对拍**：冻结 Release 固件下 Python 与 C++ 在 56 维观测差 `0.0`、整形参考矩阵最大绝对差 $1.78\times 10^{-15}$、C++ 左右反射差 `0.0`。〔[cpp_parity_and_timing_report.md](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/d1b_cpp/cpp_parity_and_timing_report.md#L6-L18)〕
- [ ] **留出测试全矩阵实证（Suite A/B）**：在 648 个跨对象与跨扰动工况上 `v9 s42` 取得 `102.701 mm` CTE（5 种子 `102.439 ± 1.338 mm`），显著超越 `D12`（`107.192 mm`）与方案 B `c02`（`115.075 mm`）。〔[tab3_heldout_pooled_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/tables_zh/tab3_heldout_pooled_zh.tex#L11-L23)〕
- [ ] **在线对象突变与交叉制导（Suite E1/E2）**：在 $30\text{ s}$ 动力学突跳试验中随新息激励自适应切换，在八字形自交航迹下保持 `100%` 完成率与 `0` 次跳变。〔[tab4_regime_and_switching_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/tables_zh/tab4_regime_and_switching_zh.tex#L30-L64)〕
- [ ] **ROS 2 Jazzy 实时闭环与 Clone 审计**：全矩阵 `144/144` 通过且 21,351 个周期 `0` 次超时，`v9 s42` 汇总 CTE 达 `39.862 mm`（求解+策略 `0.325 ms`，冻结至发布 `1.490 ms`），逐帧回放差异 $\le 2.36\times 10^{-13}$。〔[tab5_ros2_audit_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/tables_zh/tab5_ros2_audit_zh.tex#L9-L72)〕

---

## 模块十：已知权衡、局限性与工程边界

- [ ] **作用量与推进权衡**：`v9 s42` 相比 `c02` 虽将离线横向误差再降 `12.374 mm`，但速度归一化推力作用量增加 `+3.19%` 且平均沿迹推进微降（`43.68 m` vs `44.15 m`）。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L118)〕
- [ ] **低激励直航段的门控盲区**：在洁净直航段（`R0`）两假设新息差距极小，`c02` 会保留此前证据而导致部分对象突变回合未能快速完成阈值切换。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L123-L139)〕
- [ ] **固定 ESO 衰减参数**：`v9` 将时域观测器外力衰减系数锁定为 `0.98`，若真实海况扰动时间尺度剧烈变化仍需自适应调整或重标定。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L141)〕
- [ ] **实船海试未闭合项**：目前所有高阶闭环审核均使用可控仿真物理对象，面向真实海上部署尚待补齐波浪扰动、传感器丢包延迟、实船推力标定与 ARM64 原生计时测试。〔[sections_zh.tex](file:///home/trevor/MPC/03_%E6%96%B9%E6%A1%88A_%E7%A0%94%E5%8F%91%E5%85%A8%E5%91%A8%E6%9C%9F%E4%BA%A7%E7%89%A9%E5%BA%93/08_%E5%90%8E%E7%BB%AD%E7%A0%94%E5%8F%91%E4%B8%8E%E6%96%B0%E6%89%B9%E6%AC%A1%E4%BA%A7%E7%89%A9/scheme_A_oe_paper_v9_horizon_ppo_work/paper_oe_v9/manuscript_zh/sections_zh.tex#L141)〕
