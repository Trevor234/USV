// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
//
// 责任测试：一个 capsule + 一个事务，三步回调互不替代，最终 guard 真的在
// 真实 native solve 紧前求值。
//
// 这里测的是"失败能表达"，不是"成功路径能跑"：一个只会返回成功的事务，
// 会让 reset 成功但 C++ 未同步这类真实故障永远无法被观察到（E04）。
//
// 三组入口级事实（都不依赖内部调用次数）：
//   1) 构造即拒绝：合同与生成码/M0 不一致；
//   2) 真过期：真实 stage-0 参数准备返回后越过原始 deadline → 本 Job 零 native、
//      非终端拒绝；同一 owner 的下一合法 Job → native delta=1；
//   3) 真锚点：同代/切代都用调用方传入的非零 anchor（[8,12]）作为 stage 0 起点，
//      g3 与 fresh M0 的首控制一致（同一模型内容 → 同一解）。
#include <gtest/gtest.h>

#include <algorithm>
#include <chrono>
#include <limits>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <memory>
#include <string>
#include <thread>

#include "usv_nmpc/model_constants.hpp"
#include "p1_engine_session.hpp"
#include "p1_full_contract.hpp"
#include "p1_worker_engine.hpp"

namespace {

using StopPredicate = model_txn::RegisteredModelTransaction::StopPredicate;
using ExpiryPredicate = model_txn::RegisteredModelTransaction::ExpiryPredicate;

model_reference::Grid make_grid()
{
  model_reference::Grid g;
  g.schedule_generation = 1;
  g.clock_epoch = 0;
  g.tick_period_ns = 200000000;
  g.deadline_ns = 150000000;
  return g;
}

usv_mpc::MpcParams make_params()
{
  usv_mpc::MpcParams p;
  p.N = usv_nmpc::kDynamicN;
  p.dt = usv_nmpc::kDynamicDt;
  p.T_min = usv_nmpc::kDynamicTMin;
  p.T_max = usv_nmpc::kDynamicTMax;
  p.dT_max = usv_nmpc::kDynamicDTMax;
  // 与 model_reference::m0_content() 逐项一致。
  p.hydro.mass = 14.2;
  p.hydro.Iz = 2.13;
  p.hydro.xg = 0.12;
  p.hydro.d_thruster = 0.25;
  p.hydro.Xu_dot = -2.0;
  p.hydro.Yv_dot = -8.0;
  p.hydro.Yr_dot = -0.1817725;
  p.hydro.Nv_dot = -0.1817725;
  p.hydro.Nr_dot = -3.41;
  p.hydro.Xu = -2.272063;
  p.hydro.Yv = -2.629019;
  p.hydro.Yr = 0.0;
  p.hydro.Nv = 0.0;
  p.hydro.Nr = -3.105;
  p.hydro.Xuu = -11.571784;
  p.hydro.Yvv = -0.05;
  p.hydro.Yrr = 0.0;
  p.hydro.Nvv = 0.0;
  p.hydro.Nrr = -0.71;
  p.Q_diag << 20.0, 20.0, 50.0, 8.0, 1.0, 8.0;
  p.R_diag << 0.05, 0.05;
  p.Rd_diag << 0.2, 0.2;
  p.Qf_scale = 8.0;
  return p;
}

std::int64_t now_ns()
{
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

model_txn::RegisteredModelTransaction::JobIdentity identity()
{
  return {"run", "boot", "contract", "nominal", "worker"};
}

Eigen::VectorXd state()
{
  Eigen::VectorXd x(6);
  x << 0.0, 0.0, 0.0, 1.0, 0.0, 0.0;
  return x;
}

Eigen::MatrixXd reference()
{
  Eigen::MatrixXd r(6, 21);
  r.setZero();
  r.row(0).setLinSpaced(21, 0.0, 4.0);
  r.row(1).setZero();
  r.row(2).setZero();
  r.row(3).setConstant(1.0);
  return r;
}

model_reference::Axes axes_of_generation(std::uint64_t generation)
{
  model_reference::Axes a;
  a.task = 1;
  a.model = generation;
  a.config = 1;
  a.schedule = 1;
  a.epoch = 0;
  return a;
}

}  // namespace

// 合同与生成码不一致时，构造就必须失败；静默修正会让所有后续断言失去意义。
TEST(P1EngineSession, RejectsContractThatDivergesFromGeneratedCode)
{
  auto params = make_params();
  params.N = usv_nmpc::kDynamicN + 1;
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  EXPECT_THROW(p1::WorkerEngine(params, registry, grid, 1), std::runtime_error);
}

// 构造即核对 M0：合同参数必须就是登记表里的 M0，否则第一拍之前就应拒绝。
TEST(P1EngineSession, RejectsContractThatIsNotTheRegisteredM0)
{
  auto params = make_params();
  params.hydro.mass = 99.0;
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  EXPECT_THROW(p1::WorkerEngine(params, registry, grid, 1), std::runtime_error);
}

TEST(P1EngineSession, CalibratedEnergyV2ControlledSimContent)
{
  const auto model = std::filesystem::path(__FILE__).parent_path() / "model";
  std::ifstream file(model / "contract_controlled_sim_energy_v2.json");
  ASSERT_TRUE(file.good());
  const auto contract = p1::parse_unique_contract({std::istreambuf_iterator<char>(file), {}});
  EXPECT_EQ(p1::validate_contract_fields(contract), p1::ContractProfile::ControlledSim);
  model_reference::Content content;
  std::string error;
  ASSERT_TRUE(p1::content_from_controlled_sim_contract(contract, &content, &error)) << error;
  EXPECT_EQ(content.size(), 31u);
  size_t index = 19;
  for (const auto * key : {"Q", "R", "Rd"}) {
    for (const auto & weight : contract.at(key)) {
      EXPECT_DOUBLE_EQ(content[index++], weight.get<double>());
    }
  }
  EXPECT_DOUBLE_EQ(content[29], contract.at("Qf_scale").get<double>());
  EXPECT_DOUBLE_EQ(content[30], contract.at("drag_ff_gain").get<double>());
  EXPECT_GT(content[30], 0.0);
}

TEST(P1EngineSession, ControlledSimKeepsContractWeightsAcrossModelTransactions)
{
  const auto fixtures = std::filesystem::path(__FILE__).parent_path() / "model";
  std::ifstream plan_file(fixtures / "research_model_plan.json");
  ASSERT_TRUE(plan_file.good());
  const std::string plan{std::istreambuf_iterator<char>(plan_file), {}};
  auto contract = p1::candidate_baseline();
  contract["schema"] = "p1-execution-contract-v2-sim";
  contract["qualification"] = "controlled_sim";
  contract["controlled_sim_faults_enabled"] = false;
  contract["reference_projection_mode"] = "polyline_time";
  contract["reference_lead_s"] = 0.1;
  contract["hydro"]["Iz"] = 2.5;
  contract["Q"] = {35, 35, 60, 25, 1, 8};
  contract["R"] = {0.07, 0.08};
  contract["Rd"] = {0.6, 0.6};
  contract["Qf_scale"] = 9;
  contract["drag_ff_gain"] = 1.0;

  const auto grid = make_grid();
  model_reference::Registry registry;
  model_reference::Content content;
  std::string error;
  ASSERT_TRUE(p1::content_from_controlled_sim_contract(contract, &content, &error)) << error;
  ASSERT_TRUE(p1::registry_from_plan_and_contract(plan, grid, contract.dump(), &registry, &error))
    << error;
  ASSERT_TRUE(registry.frozen());
  EXPECT_TRUE(registry.snapshot().verify_plan_132_json(plan, grid).ok);
  ASSERT_NE(registry.find(1), nullptr);
  ASSERT_NE(registry.find(2), nullptr);
  ASSERT_NE(registry.find(3), nullptr);
  EXPECT_EQ(registry.find(1)->content, content);
  EXPECT_EQ(registry.find(3)->content, content);
  auto m1 = content;
  m1[0] = 15.0;
  m1[9] = -2.4;
  m1[13] = -4.4;
  EXPECT_EQ(registry.find(2)->content, m1);
  EXPECT_DOUBLE_EQ(content[usv_nmpc::kPGOFF_DragFF], 1.0);
  EXPECT_EQ((std::array<double, 11>{35, 35, 60, 25, 1, 8, 0.07, 0.08, 0.6, 0.6, 9}),
    (std::array<double, 11>{content[19], content[20], content[21], content[22],
      content[23], content[24], content[25], content[26], content[27], content[28], content[29]}));

  auto params = make_params();
  params.hydro.Iz = 2.5;
  params.Q_diag << 35, 35, 60, 25, 1, 8;
  params.R_diag << 0.07, 0.08;
  params.Rd_diag << 0.6, 0.6;
  params.Qf_scale = 9;
  params.drag_ff_gain = 1.0;
  p1::WorkerEngine engine(params, registry, grid, 1);
  auto m1_params = params;
  m1_params.hydro.mass = 15.0;
  m1_params.hydro.Xu = -2.4;
  m1_params.hydro.Nr = -4.4;
  p1::WorkerEngine fresh_m1(m1_params, model_reference::registry_from_m0(m1), grid, 1);
  const Eigen::Vector2d anchor(8.0, 12.0);
  const auto solve = [&](p1::WorkerEngine & owner, std::uint64_t gen, std::uint64_t tick) {
    p1::EngineOutcome outcome;
    const auto answer = owner.solve(axes_of_generation(gen), grid, tick, tick,
      now_ns() + 1'000'000'000, state(), reference(), anchor, identity(),
      [] { return false; }, [] { return false; }, &outcome);
    EXPECT_EQ(outcome.execution, p1::EngineDisposition::CandidateReady) << outcome.reason;
    EXPECT_EQ(outcome.native_solve_entries_this_job, 1u);
    EXPECT_EQ(owner.applied_generation(), gen);
    return answer.first;
  };
  const Eigen::Vector2d first = solve(engine, 1, 1);
  const Eigen::Vector2d second = solve(engine, 2, 6);
  const Eigen::Vector2d third = solve(engine, 3, 12);
  EXPECT_EQ(engine.touch_facts().setter_entries, 2u);
  EXPECT_LT((second - solve(fresh_m1, 1, 1)).norm(), 1e-8);
  EXPECT_LT((third - first).norm(), 1e-8);

  auto invalid = contract;
  invalid["Rd"][0] = true;
  EXPECT_FALSE(p1::registry_from_plan_and_contract(plan, grid, invalid.dump(), &registry, &error));
  EXPECT_EQ(registry.find(1)->content, content);
  contract.erase("hydro");
  ASSERT_TRUE(p1::content_from_controlled_sim_contract(contract, &content, &error)) << error;
  EXPECT_DOUBLE_EQ(content[1], model_reference::m0_content()[1]);

  auto diagnostic = p1::candidate_baseline();
  ASSERT_TRUE(p1::registry_from_plan_and_contract(plan, grid, diagnostic.dump(), &registry, &error))
    << error;
  EXPECT_EQ(registry.find(1)->content, model_reference::m0_content());
  EXPECT_DOUBLE_EQ(registry.find(1)->content[usv_nmpc::kPGOFF_DragFF], 0.0);
  diagnostic["Q"][0] = 35;
  EXPECT_FALSE(p1::registry_from_plan_and_contract(plan, grid, diagnostic.dump(), &registry, &error));
}

// 引擎在构造后即处于"模型一致、代 1、零 solve"的状态。
TEST(P1EngineSession, BootstrapIsAppliedAndNothingWasSolved)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);

  EXPECT_EQ(engine.applied_generation(), 1u);
  EXPECT_TRUE(engine.model_consistent());
  EXPECT_FALSE(engine.faulted());
  EXPECT_EQ(engine.N(), usv_nmpc::kDynamicN);
  EXPECT_DOUBLE_EQ(engine.dt(), usv_nmpc::kDynamicDt);
  EXPECT_EQ(engine.preparation().constraint_set_calls, 0u);
  EXPECT_EQ(engine.preparation().update_params_calls, 0u);
  EXPECT_EQ(engine.preparation().out_set_calls, 0u);
  EXPECT_EQ(engine.touch_facts().setter_entries, 0u);
  EXPECT_EQ(engine.touch_facts().reset_entries, 0u);
  EXPECT_EQ(engine.touch_facts().sync_entries, 0u);
}

// 入口级：准备期间越过原始 deadline，本 Job 必须零 native 且非终端；
// 同一 owner/capsule 的下一合法 Job 必须真的求解（delta=1）。
TEST(P1EngineSession, ExpiryDuringPreparationRefusesZeroNativeAndSuccessorSolves)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);

  // 先用一次正常求解测出"进入最终 guard 之前的真实耗时"，再据此设期限：
  // 期限取该区间的一半，于是准备开始（几 µs）仍在期限内，guard 复采
  // （≈ 全额区间）必然越过它。这不是"按调用次数"的判据，而是实测时间。
  // 先做一次正常求解，把 capsule 与参数缓存推到稳态。
  p1::EngineOutcome warm;
  const std::int64_t warm_start = now_ns();
  engine.solve(axes_of_generation(1), grid, 1, 1, warm_start + 1'000'000'000,
               state(), reference(), Eigen::Vector2d(8.0, 12.0), identity(),
               [] { return false; }, [] { return false; }, &warm);
  ASSERT_EQ(warm.execution, p1::EngineDisposition::CandidateReady);

  const std::int64_t expired_start = now_ns();
  const std::int64_t tight_deadline = expired_start + 1'000'000;  // 1 ms
  engine.set_test_preparation_delay_ns(5'000'000);                // 5 ms 在提交之后

  p1::EngineOutcome expired;
  engine.solve(axes_of_generation(1), grid, 3, 1, tight_deadline, state(),
               reference(), Eigen::Vector2d(8.0, 12.0), identity(),
               [] { return false; }, [] { return false; }, &expired);

  engine.set_test_preparation_delay_ns(0);

  EXPECT_EQ(expired.execution, p1::EngineDisposition::JobRefused);
  EXPECT_TRUE(expired.guard_refused);
  EXPECT_FALSE(expired.terminal);
  EXPECT_EQ(expired.refusal.origin, model_txn::RefusalOrigin::RawFinalGuard);
  EXPECT_EQ(expired.refusal.fault, model_txn::RefusalFault::Expiry);
  EXPECT_EQ(expired.native_solve_entries_this_job, 0u);
  EXPECT_EQ(expired.original_deadline_ns, tight_deadline);
  EXPECT_GT(expired.guard_checked_ns, tight_deadline);
  EXPECT_FALSE(engine.faulted());
  // 准备本身是完整的（124 次真实 native），只是最后的 C solve 没有进入。
  EXPECT_EQ(expired.preparation.ordinals, 1u);
  EXPECT_TRUE(expired.preparation.complete);
  EXPECT_EQ(expired.preparation.constraint_set_calls, 82u);

  // 后继合法 Job：同一 engine、同一 capsule，必须真的进入 native solve。
  const std::int64_t fresh_deadline = now_ns() + 1'000'000'000;
  p1::EngineOutcome successor;
  const auto answer = engine.solve(
      axes_of_generation(1), grid, 4, 1, fresh_deadline, state(), reference(),
      Eigen::Vector2d(8.0, 12.0), identity(), [] { return false; },
      [fresh_deadline] { return now_ns() > fresh_deadline; }, &successor);

  EXPECT_EQ(successor.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_FALSE(successor.terminal);
  EXPECT_EQ(successor.native_solve_entries_this_job, 1u);
  EXPECT_EQ(successor.native_solve_entries_after,
            successor.native_solve_entries_before + 1);
  EXPECT_EQ(successor.preparation.ordinals, 1u);
  EXPECT_TRUE(successor.preparation.complete);
  EXPECT_EQ(successor.preparation.constraint_set_calls, 82u);
  EXPECT_EQ(successor.preparation.update_params_calls, 21u);
  EXPECT_EQ(successor.preparation.out_set_calls, 41u);
  EXPECT_TRUE(answer.second.success);
  EXPECT_GT(answer.second.solve_time_ms, 0.0);  // 真实 solved 耗时，不再写死 0
}

// 谓词抛异常必须成为 PredicateFault（终端），而不是"过期"。
TEST(P1EngineSession, PredicateThrowIsPredicateFaultNotExpiry)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);

  p1::EngineOutcome outcome;
  engine.solve(axes_of_generation(1), grid, 1, 1, now_ns() + 1'000'000'000, state(),
               reference(), Eigen::Vector2d(8.0, 12.0), identity(),
               [] { return false; },
               []() -> bool { throw std::runtime_error("predicate blew up"); },
               &outcome);

  EXPECT_EQ(outcome.execution, p1::EngineDisposition::TerminalFault);
  EXPECT_TRUE(outcome.terminal);
  EXPECT_EQ(outcome.refusal.origin, model_txn::RefusalOrigin::PredicateFault);
  EXPECT_EQ(outcome.native_solve_entries_this_job, 0u);
}

// 真锚点：同代 + g1→g2 + g2→g3 都必须用调用方传入的 [8,12] 作为 stage 0 起点，
// 而不是切换后清零的默认值。g3 与 fresh M0 是同一模型内容，首控制应一致。
TEST(P1EngineSession, NonZeroAnchorSurvivesGenerationSwitches)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);
  const Eigen::Vector2d anchor(8.0, 12.0);

  const auto run = [&](std::uint64_t job_id, std::uint64_t generation,
                       p1::EngineOutcome * outcome) {
    return engine.solve(axes_of_generation(generation), grid, job_id,
                        job_id + 1, now_ns() + 1'000'000'000, state(), reference(),
                        anchor, identity(), [] { return false; },
                        [] { return false; }, outcome);
  };

  p1::EngineOutcome same_generation;
  const auto first = run(1, 1, &same_generation);
  EXPECT_EQ(same_generation.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_EQ(engine.applied_generation(), 1u);

  p1::EngineOutcome to_g2;
  const auto second = run(6, 2, &to_g2);
  EXPECT_EQ(to_g2.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_TRUE(to_g2.model_switched);
  EXPECT_EQ(engine.applied_generation(), 2u);
  EXPECT_EQ(engine.touch_facts().sync_entries, 1u);

  p1::EngineOutcome to_g3;
  const auto third = run(12, 3, &to_g3);
  EXPECT_EQ(to_g3.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_EQ(engine.applied_generation(), 3u);
  EXPECT_EQ(engine.touch_facts().sync_entries, 2u);

  // 切换首拍不得因清零锚点而产生不同的变化率起点：三条候选的首控制都应
  // 落在同一个 stage 0 邻域内（同一 anchor、同一 state/reference）。
  EXPECT_LT((first.first - second.first).norm(), 5.0);
  EXPECT_LT((second.first - third.first).norm(), 5.0);

  // g3 == M0：与全新引擎（bootstrap M0）在同一输入下的首控制一致。
  p1::WorkerEngine fresh(params, registry, grid, 1);
  p1::EngineOutcome fresh_outcome;
  const auto fresh_answer = fresh.solve(
      axes_of_generation(1), grid, 1, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &fresh_outcome);
  EXPECT_EQ(fresh_outcome.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_LT((third.first - fresh_answer.first).norm(), 1e-8);
}

TEST(P1EngineSession, GpResidualAndPpoPreferenceSurviveWithNonZeroAnchor)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);

  const Eigen::Vector2d anchor(8.0, 12.0);
  const Eigen::MatrixXd zero_res = Eigen::MatrixXd::Zero(3, 21);

  p1::EngineOutcome base_out;
  const auto base_ans = engine.solve(
      axes_of_generation(1), grid, 1, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &base_out);
  ASSERT_EQ(base_out.execution, p1::EngineDisposition::CandidateReady);

  p1::EngineOutcome zero_out;
  const auto zero_ans = engine.solve(
      axes_of_generation(1), grid, 2, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, zero_res, Eigen::Vector2d(20.0, -5.0), 0.0,
      identity(), [] { return false; }, [] { return false; }, &zero_out);
  ASSERT_EQ(zero_out.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_LT((zero_ans.first - base_ans.first).norm(), 1e-9);

  Eigen::MatrixXd gp_res(3, 21);
  gp_res.row(0).setConstant(-0.08);
  gp_res.row(1).setConstant(0.03);
  gp_res.row(2).setConstant(-0.06);

  p1::EngineOutcome gp_out;
  const auto gp_ans = engine.solve(
      axes_of_generation(1), grid, 3, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, gp_res, Eigen::Vector2d(20.0, -5.0), 0.0,
      identity(), [] { return false; }, [] { return false; }, &gp_out);
  ASSERT_EQ(gp_out.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_GT((gp_ans.first - base_ans.first).norm(), 1e-3);

  const Eigen::Vector2d q_pi(11.0, 7.0);
  p1::EngineOutcome ppo_out;
  const auto ppo_ans = engine.solve(
      axes_of_generation(1), grid, 4, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, gp_res, q_pi, 0.5, identity(),
      [] { return false; }, [] { return false; }, &ppo_out);
  ASSERT_EQ(ppo_out.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_LT((ppo_ans.first - q_pi).norm(), (gp_ans.first - q_pi).norm());

  const Eigen::Vector2d extreme_q_pi(100.0, -100.0);
  p1::EngineOutcome clamped_out;
  const auto clamped_ans = engine.solve(
      axes_of_generation(1), grid, 5, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, gp_res, extreme_q_pi, 5.0, identity(),
      [] { return false; }, [] { return false; }, &clamped_out);
  ASSERT_EQ(clamped_out.execution, p1::EngineDisposition::CandidateReady);
  const double max_step = params.dT_max * params.dt + 1e-6;
  for (int i = 0; i < 2; ++i) {
    EXPECT_GE(clamped_ans.first(i), params.T_min - 1e-6);
    EXPECT_LE(clamped_ans.first(i), params.T_max + 1e-6);
    EXPECT_LE(std::abs(clamped_ans.first(i) - anchor(i)), max_step);
  }
}

TEST(P1EngineSession, AcceptCandidateAdvancesWarmstartAndRefusalPreservesIt)
{
  const auto params = make_params();
  const auto grid = make_grid();
  auto registry = model_reference::default_registry();
  p1::WorkerEngine engine(params, registry, grid, 1);
  EXPECT_FALSE(engine.has_warmstart());

  const Eigen::Vector2d anchor(3.0, 3.0);
  p1::EngineOutcome first_out;
  const auto first = engine.solve(
      axes_of_generation(1), grid, 1, 1, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &first_out);
  ASSERT_EQ(first_out.execution, p1::EngineDisposition::CandidateReady);
  // solve() alone must not advance warmstart until accept_candidate() is called.
  EXPECT_FALSE(engine.has_warmstart());

  engine.accept_candidate();
  EXPECT_TRUE(engine.has_warmstart());

  // Refused job must leave shifted warmstart intact.
  const std::int64_t expired_deadline = now_ns() - 1'000'000;
  p1::EngineOutcome refused_out;
  engine.solve(
      axes_of_generation(1), grid, 2, 2, expired_deadline, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &refused_out);
  EXPECT_EQ(refused_out.execution, p1::EngineDisposition::JobRefused);
  EXPECT_TRUE(engine.has_warmstart());

  // Warm-started second solve produces a refined trajectory (and converges further on SQP_RTI).
  p1::EngineOutcome warm_out;
  const auto warm = engine.solve(
      axes_of_generation(1), grid, 3, 2, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &warm_out);
  ASSERT_EQ(warm_out.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_GT((warm.first - first.first).norm(), 1e-4);

  // reset_warmstart clears warm state and invalidates pending candidate.
  engine.reset_warmstart();
  EXPECT_FALSE(engine.has_warmstart());
  EXPECT_THROW(engine.accept_candidate(), std::logic_error);

  // Switching model generation clears warmstart via sync_cpp_state().
  p1::EngineOutcome reseed_out;
  engine.solve(
      axes_of_generation(1), grid, 4, 3, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &reseed_out);
  ASSERT_EQ(reseed_out.execution, p1::EngineDisposition::CandidateReady);
  engine.accept_candidate();
  EXPECT_TRUE(engine.has_warmstart());

  p1::EngineOutcome switch_out;
  engine.solve(
      axes_of_generation(2), grid, 5, 6, now_ns() + 1'000'000'000, state(),
      reference(), anchor, identity(), [] { return false; },
      [] { return false; }, &switch_out);
  ASSERT_EQ(switch_out.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_TRUE(switch_out.model_switched);
  // Pre-solve sync_cpp_state cleared prior warmstart; post-solve accept_candidate not yet called.
  EXPECT_FALSE(engine.has_warmstart());
}

TEST(P1EngineSession, RefinementKeepsOneTransactionAndGuardsBothNativePasses)
{
  const auto grid = make_grid();
  p1::WorkerEngine engine(make_params(), model_reference::default_registry(), grid, 1);
  const auto no = [] { return false; };
  const auto anchor = Eigen::Vector2d(8.0, 12.0);
  Eigen::MatrixXd refined = Eigen::MatrixXd::Zero(3, 21);
  refined.row(1).head<20>().setConstant(0.025);

  p1::EngineOutcome outcome;
  const auto first = engine.solve(axes_of_generation(1), grid, 1, 1, now_ns() + 1'000'000'000,
      state(), reference(), anchor, identity(), no, no, &outcome);
  ASSERT_EQ(outcome.execution, p1::EngineDisposition::CandidateReady);
  ASSERT_EQ(outcome.native_solve_entries_this_job, 1u);
  const auto touches = engine.touch_facts();
  engine.relinearize_candidate();
  const auto second = engine.solve_refinement_pass(
      1, state(), reference(), refined, Eigen::Vector2d::Zero(), 0.0, no, no, outcome);
  ASSERT_EQ(outcome.execution, p1::EngineDisposition::CandidateReady);
  EXPECT_EQ(outcome.native_solve_entries_this_job, 2u);
  EXPECT_EQ(outcome.native_solve_entries_after, 2u);
  EXPECT_EQ(outcome.preparation.ordinals, 1u);
  EXPECT_EQ(engine.touch_facts().capsule_reads, touches.capsule_reads);
  EXPECT_GT((second.second.X_pred - first.second.X_pred).norm(), 1e-3);

  engine.accept_candidate();
  engine.solve(axes_of_generation(1), grid, 2, 2, now_ns() + 1'000'000'000,
      state(), reference(), anchor, identity(), no, no, &outcome);
  ASSERT_EQ(outcome.execution, p1::EngineDisposition::CandidateReady);
  engine.relinearize_candidate();
  engine.solve_refinement_pass(
      2, state(), reference(), refined, Eigen::Vector2d::Zero(), 0.0,
      no, [] { return true; }, outcome);
  EXPECT_EQ(outcome.execution, p1::EngineDisposition::JobRefused);
  EXPECT_EQ(outcome.refusal.origin, model_txn::RefusalOrigin::RawFinalGuard);
  EXPECT_EQ(outcome.native_solve_entries_this_job, 1u);
  EXPECT_EQ(outcome.native_solve_entries_after, 3u);
  EXPECT_FALSE(engine.has_warmstart());
}
