// Copyright 2026 USV Developer
//
// Permission is hereby granted, free of charge, to any person obtaining a copy
// of this software and associated documentation files (the "Software"), to deal
// in the Software without restriction, including without limitation the rights
// to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
// copies of the Software, and to permit persons to whom the Software is
// furnished to do so, subject to the following conditions:
//
// The above copyright notice and this permission notice shall be included in
// all copies or substantial portions of the Software.
//
// THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
// IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
// FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
// THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
// LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
// OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
// THE SOFTWARE.

/**
 * @file test_instance_isolation.cpp
 * @brief 共用一个后端实现时, A/B 两个实例必须彼此独立。
 *
 * 只使用 usv_acados 公共 API (不同时包含两个方案 facade, 避免同名 SolveInfo):
 *   - 同一进程内构造 kinematic 与 dynamic 实例并交错求解;
 *   - 一个实例的 reset 不得改变另一个实例的 warm 成功链与首拍速率锚点;
 *   - 实例维度/参数长度错误必须在构造或 solve 时立即失败。
 *
 * 这里不做方案语义的残差门禁 (那属于各方案适配器), 只验证引擎边界。
 */

// 手写测试头按 ament_cpplint 顺序: 对应头 -> C system -> C++ system -> other。
#include <gtest/gtest.h>

#include <array>
#include <cmath>
#include <cstring>
#include <limits>
#include <memory>
#include <stdexcept>
#include <vector>

#include "acados/utils/types.h"
#include "dynamic/usv_dyn_nmpc_cost/usv_dyn_nmpc_cost.h"
#include "dynamic/usv_dyn_nmpc_p_global_precompute_fun.h"
#include "usv_acados/acados_backend.hpp"
#include "usv_acados/fusion_capi.h"

namespace
{

constexpr int kDynamicPGlobal = 31;
constexpr int kKinematicPGlobal = 8;

// 与 usv_params_B.yaml / HydroParams 默认值一致 (水动力 19 维)。
void FillDynamicPGlobal(Eigen::VectorXd & pg)
{
  pg.resize(kDynamicPGlobal);
  const double hydro[19] = {
    14.2, 2.13, 0.12, 0.25,
    -2.0, -8.0, 0.0, -0.363545, -3.41,
    -2.272063, -2.629019, 0.0, 0.0, -3.105,
    -11.571784, -0.05, 0.0, 0.0, -0.71,
  };
  for (int i = 0; i < 19; ++i) {
    pg(i) = hydro[i];
  }
  pg(19) = 20.0;   // Q[0]
  pg(20) = 20.0;   // Q[1]
  pg(21) = 50.0;   // Q[2]
  pg(22) = 8.0;    // Q[3]
  pg(23) = 1.0;    // Q[4]
  pg(24) = 8.0;    // Q[5]
  pg(25) = 0.05;   // R[0]
  pg(26) = 0.05;   // R[1]
  pg(27) = 0.2;    // Rd[0]
  pg(28) = 0.2;    // Rd[1]
  pg(29) = 8.0;    // Qf_scale
  pg(30) = 0.0;    // drag_ff_gain
}

void FillKinematicPGlobal(Eigen::VectorXd & pg)
{
  pg.resize(kKinematicPGlobal);
  pg << 0.8, 1.78, 10.0, 10.0, 50.0, 1.0, 1.0, 10.0;
}

usv_acados::Problem DynamicProblem()
{
  usv_acados::Problem problem;
  problem.N = 20;
  problem.dt = 0.2;
  FillDynamicPGlobal(problem.p_global);
  problem.lower << -25.0, -25.0;
  problem.upper << 25.0, 25.0;
  problem.max_delta << 80.0 * 0.2, 80.0 * 0.2;
  return problem;
}

usv_acados::Problem KinematicProblem()
{
  usv_acados::Problem problem;
  problem.N = 20;
  problem.dt = 0.2;
  FillKinematicPGlobal(problem.p_global);
  problem.lower << 0.0, -1.25;
  problem.upper << 3.3, 1.25;
  problem.max_delta << 1.3 * 0.2, 1.25 * 0.2;
  return problem;
}

/// 直线参考: 位置按速度推进, 航向恒为 0。
Eigen::MatrixXd StraightReference(int rows, int N, double dt, double speed)
{
  Eigen::MatrixXd reference = Eigen::MatrixXd::Zero(rows, N + 1);
  for (int k = 0; k <= N; ++k) {
    reference(0, k) = speed * dt * k;
    if (rows >= 6) {
      reference(3, k) = speed;
    }
  }
  return reference;
}

struct CostEvaluation
{
  Eigen::VectorXd residual;
  Eigen::MatrixXd jacobian_transpose;
};

CostEvaluation EvaluateCost(
  const Eigen::VectorXd & global, const Eigen::Matrix<double, 8, 1> & state,
  const Eigen::Vector2d & thrust, const Eigen::Matrix<double, 13, 1> & stage,
  bool terminal)
{
  Eigen::VectorXd data(usv_dyn_nmpc_p_global_precompute_fun_sparsity_out(0)[0]);
  const double * precompute_inputs[] = {global.data()};
  double * precompute_outputs[] = {data.data()};
  EXPECT_EQ(usv_dyn_nmpc_p_global_precompute_fun(
    precompute_inputs, precompute_outputs, nullptr, nullptr, nullptr), 0);

  const auto evaluate = terminal ? usv_dyn_nmpc_cost_y_e_fun_jac_ut_xt :
    usv_dyn_nmpc_cost_y_fun_jac_ut_xt;
  const int * shape = terminal ? usv_dyn_nmpc_cost_y_e_fun_jac_ut_xt_sparsity_out(1) :
    usv_dyn_nmpc_cost_y_fun_jac_ut_xt_sparsity_out(1);
  // CasADi returns the Jacobian transpose in compressed sparse column order.
  const int rows = shape[0], cols = shape[1];
  const int * offsets = shape + 2;
  const int * row_indices = offsets + cols + 1;
  Eigen::VectorXd values(offsets[cols]);
  CostEvaluation cost{Eigen::VectorXd(cols), Eigen::MatrixXd::Zero(rows, cols)};
  const double * inputs[] = {state.data(), thrust.data(), nullptr, nullptr, stage.data(),
    data.data()};
  double * outputs[] = {cost.residual.data(), values.data(), nullptr};
  EXPECT_EQ(evaluate(inputs, outputs, nullptr, nullptr, nullptr), 0);
  for (int col = 0; col < cols; ++col) {
    for (int i = offsets[col]; i < offsets[col + 1]; ++i) {
      cost.jacobian_transpose(row_indices[i], col) = values(i);
    }
  }
  return cost;
}

}  // namespace

TEST(DynamicOcp, RotatedLagAndContouringWeightsApplyAtStageAndTerminal)
{
  auto problem = DynamicProblem();
  problem.p_global(19) = 3.0;
  problem.p_global(20) = 17.0;
  for (double heading : {std::acos(-1.0) / 4.0, std::acos(-1.0) / 2.0}) {
    Eigen::Matrix<double, 13, 1> stage = Eigen::Matrix<double, 13, 1>::Zero();
    stage(2) = heading;
    stage(12) = heading;
    Eigen::Matrix<double, 8, 1> state = Eigen::Matrix<double, 8, 1>::Zero();
    state(2) = heading;
    for (bool terminal : {false, true}) {
      const double scale = terminal ? problem.p_global(29) : 1.0;
      state.head<2>() << std::cos(heading), std::sin(heading);
      const auto lag = EvaluateCost(problem.p_global, state, Eigen::Vector2d::Zero(),
          stage, terminal);
      state.head<2>() << -std::sin(heading), std::cos(heading);
      const auto contour = EvaluateCost(problem.p_global, state, Eigen::Vector2d::Zero(),
          stage, terminal);
      EXPECT_NEAR(0.5 * lag.residual.squaredNorm(), 3.0 * scale, 1e-12);
      EXPECT_NEAR(0.5 * contour.residual.squaredNorm(), 17.0 * scale, 1e-12);
    }
  }
}

TEST(DynamicOcp, IsotropicZeroGainPreservesLegacyCostAndGaussNewtonHessian)
{
  const auto problem = DynamicProblem();
  const auto & pg = problem.p_global;
  Eigen::Matrix<double, 8, 1> state;
  state << 0.7, -1.3, -0.2, 0.9, -0.3, 0.4, 1.8, 3.2;
  const Eigen::Vector2d thrust(2.3, -1.4);
  Eigen::Matrix<double, 13, 1> stage;
  stage << -0.3, 2.1, 0.7, 0.6, -0.1, 0.2, 0, 0, 0, 1.2, -2.3, 0.35, 0.7;
  const auto error = state.head<6>() - stage.head<6>();
  const double state_cost = pg.segment<6>(19).dot(error.cwiseAbs2()) -
    pg(21) * error(2) * error(2) + 2.0 * pg(21) * (1.0 - std::cos(error(2)));
  const auto increment = thrust - state.tail<2>();
  const auto preference = thrust - stage.segment<2>(9);
  const double control_cost = pg.segment<2>(25).dot(thrust.cwiseAbs2()) +
    pg.segment<2>(27).dot(increment.cwiseAbs2()) + 0.5 * stage(11) * stage(11) *
    preference.squaredNorm();

  for (bool terminal : {false, true}) {
    const int state_offset = terminal ? 0 : 2;
    const double scale = terminal ? pg(29) : 1.0;
    const auto cost = EvaluateCost(pg, state, thrust, stage, terminal);
    EXPECT_NEAR(0.5 * cost.residual.squaredNorm(),
      scale * state_cost + (terminal ? 0.0 : control_cost), 1e-12);
    Eigen::MatrixXd expected = Eigen::MatrixXd::Zero(8 + state_offset, 8 + state_offset);
    expected.diagonal().segment<6>(state_offset) = 2.0 * scale * pg.segment<6>(19);
    if (!terminal) {
      expected.diagonal().head<2>() =
        (2.0 * (pg.segment<2>(25) + pg.segment<2>(27)).array() + stage(11) * stage(11)).matrix();
      expected.diagonal().tail<2>() = 2.0 * pg.segment<2>(27);
      expected.topRightCorner<2, 2>().diagonal() = -2.0 * pg.segment<2>(27);
      expected.bottomLeftCorner<2, 2>().diagonal() = -2.0 * pg.segment<2>(27);
    }
    EXPECT_TRUE((cost.jacobian_transpose * cost.jacobian_transpose.transpose()).isApprox(
      expected, 1e-14));
  }
}

TEST(DynamicOcp, DragFeedforwardHoldsStraightSurgeEquilibrium)
{
  auto problem = DynamicProblem();
  problem.p_global(25) = 0.5;
  problem.p_global(30) = 1.0;
  constexpr double speed = 0.6;
  const double ff = 0.5 * (-problem.p_global(9) - problem.p_global(14) * speed) * speed;
  usv_acados::AcadosBackend backend(usv_acados::Model::Dynamic, problem);
  backend.set_anchor(Eigen::Vector2d::Constant(ff));
  const auto reference = StraightReference(6, problem.N, problem.dt, speed);
  // Refine the cold RTI iterate around the same state and anchor.
  for (int pass = 0; pass < 2; ++pass) {
    const auto & iterate = backend.solve(reference.col(0), reference);
    ASSERT_EQ(iterate.status, 0);
    ASSERT_TRUE(iterate.finite);
    backend.warmstart_from_candidate_unshifted();
  }
  const auto & candidate = backend.solve(reference.col(0), reference);
  ASSERT_EQ(candidate.status, 0);
  ASSERT_TRUE(candidate.finite);
  EXPECT_LT((candidate.U.array() - ff).abs().maxCoeff(), 1e-9);
  EXPECT_LT((candidate.X_aug.topRows<6>() - reference).cwiseAbs().maxCoeff(), 1e-9);
}

TEST(DynamicOcp, MirrorSwapsThrustersWithAnisotropicWeightsAndDragFeedforward)
{
  auto problem = DynamicProblem();
  problem.p_global(20) = 45.0;
  problem.p_global(26) = 0.12;
  problem.p_global(30) = 1.0;
  Eigen::Matrix<double, 6, 1> mirror;
  mirror << 1, -1, -1, 1, -1, -1;
  auto reference = StraightReference(6, problem.N, problem.dt, 0.6);
  reference.row(1) = 0.5 * reference.row(0);
  reference.row(2).setConstant(std::atan(0.5));
  Eigen::VectorXd state(6);
  state << 0.1, -0.2, 0.4, 0.5, -0.05, 0.08;
  const Eigen::Vector2d anchor(1.0, 2.0), preference(3.0, 4.0);
  Eigen::MatrixXd residual = Eigen::MatrixXd::Zero(3, problem.N + 1);
  residual.col(0) << 0.005, -0.01, 0.02;
  usv_acados::AcadosBackend backend(usv_acados::Model::Dynamic, problem);
  usv_acados::AcadosBackend reflected(usv_acados::Model::Dynamic, problem);
  backend.set_anchor(anchor);
  reflected.set_anchor(anchor.reverse());
  const auto & a = backend.solve(state, reference, residual, preference, 0.008);
  const auto & b = reflected.solve(mirror.asDiagonal() * state, mirror.asDiagonal() * reference,
      mirror.tail<3>().asDiagonal() * residual, preference.reverse(), 0.008);
  ASSERT_EQ(a.status, 0);
  ASSERT_EQ(b.status, 0);
  ASSERT_TRUE(a.finite);
  ASSERT_TRUE(b.finite);
  EXPECT_TRUE(b.U.isApprox(a.U.colwise().reverse(), 1e-10));
  EXPECT_TRUE(b.X_aug.topRows<6>().isApprox(mirror.asDiagonal() * a.X_aug.topRows<6>(), 1e-10));
}

TEST(FusionCapi, LegacyAndVersionedCreationValidateParameterCountAndValues)
{
  auto problem = DynamicProblem();
  std::array<double, 30> legacy{};
  Eigen::Map<Eigen::VectorXd>(legacy.data(), legacy.size()) = problem.p_global.head(30);
  void * raw_handle = nullptr;
  ASSERT_EQ(p1_fusion_create(legacy.data(), -25.0, 25.0, 16.0, &raw_handle), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> legacy_handle(
    raw_handle, p1_fusion_destroy);
  ASSERT_EQ(p1_fusion_create_v2(legacy.data(), 30, -25.0, 25.0, 16.0, &raw_handle), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> padded_handle(
    raw_handle, p1_fusion_destroy);
  problem.p_global(30) = 1.0;
  ASSERT_EQ(
    p1_fusion_create_v2(problem.p_global.data(), 31, -25.0, 25.0, 16.0, &raw_handle), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> full_handle(
    raw_handle, p1_fusion_destroy);

  const Eigen::Matrix<double, 6, 21, Eigen::RowMajor> ref = StraightReference(6, 20, 0.2, 0.6);
  const Eigen::Matrix<double, 3, 21, Eigen::RowMajor> residuals =
    Eigen::Matrix<double, 3, 21, Eigen::RowMajor>::Zero();
  const Eigen::Matrix<double, 6, 1> state = ref.col(0);
  const Eigen::Vector2d q = Eigen::Vector2d::Zero();
  const Eigen::Vector2d anchor = Eigen::Vector2d::Constant(
    0.5 * (-problem.p_global(9) - problem.p_global(14) * state(3)) * state(3));
  Eigen::Matrix<double, 2, 3> controls;
  const std::array<void *, 3> handles{legacy_handle.get(), padded_handle.get(), full_handle.get()};
  for (int i = 0; i < controls.cols(); ++i) {
    p1_fusion_set_anchor(handles[i], anchor.data());
    for (int pass = 0; pass < 2; ++pass) {
      if (pass > 0) {
        ASSERT_EQ(p1_fusion_relinearize_candidate(handles[i]), 0) << p1_fusion_last_error();
      }
      ASSERT_EQ(p1_fusion_solve(handles[i], state.data(), ref.data(), residuals.data(), q.data(),
        0.0, controls.col(i).data(), nullptr), 0) << p1_fusion_last_error();
    }
  }
  EXPECT_EQ(controls.col(0), controls.col(1));
  EXPECT_GT((controls.col(0) - anchor).norm(), 1e-3);
  EXPECT_TRUE(controls.col(2).isApprox(anchor, 1e-7));

  for (int length : {-1, 0, 29, 32}) {
    raw_handle = full_handle.get();
    EXPECT_NE(p1_fusion_create_v2(legacy.data(), length, -25.0, 25.0, 16.0, &raw_handle), 0);
    EXPECT_EQ(raw_handle, nullptr);
  }
  legacy[19] = std::numeric_limits<double>::quiet_NaN();
  EXPECT_NE(p1_fusion_create(legacy.data(), -25.0, 25.0, 16.0, &raw_handle), 0);
  EXPECT_EQ(raw_handle, nullptr);
  EXPECT_NE(p1_fusion_create_v2(legacy.data(), 30, -25.0, 25.0, 16.0, &raw_handle), 0);
  EXPECT_EQ(raw_handle, nullptr);
  problem.p_global(30) = std::numeric_limits<double>::infinity();
  EXPECT_NE(
    p1_fusion_create_v2(problem.p_global.data(), 31, -25.0, 25.0, 16.0, &raw_handle), 0);
  EXPECT_EQ(raw_handle, nullptr);
}

TEST(FusionCapi, PredictionMatchesEveryCandidateStageAndInvalidatesOnResetOrFailure)
{
  const auto problem = DynamicProblem();
  void * raw_handle = nullptr;
  ASSERT_EQ(p1_fusion_create(problem.p_global.data(), -25.0, 25.0, 16.0, &raw_handle), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> handle(raw_handle, p1_fusion_destroy);
  const auto * prediction_handle = static_cast<const FusionHandle *>(handle.get());
  Eigen::Matrix<double, 6, 21, Eigen::RowMajor> x;
  Eigen::Matrix<double, 2, 20, Eigen::RowMajor> u;
  char error[128]{};
  const auto get_prediction = [&]() {
      return p1_fusion_get_prediction(prediction_handle, x.data(), u.data(), error, sizeof(error));
    };
  EXPECT_NE(p1_fusion_get_prediction(nullptr, x.data(), u.data(), error, sizeof(error)), 0);
  EXPECT_NE(std::strstr(error, "handle is NULL"), nullptr);
  EXPECT_NE(
    p1_fusion_get_prediction(prediction_handle, nullptr, u.data(), error, sizeof(error)), 0);
  EXPECT_NE(std::strstr(error, "output pointer is NULL"), nullptr);
  EXPECT_NE(
    p1_fusion_get_prediction(prediction_handle, x.data(), nullptr, error, sizeof(error)), 0);
  EXPECT_NE(std::strstr(error, "output pointer is NULL"), nullptr);
  EXPECT_NE(get_prediction(), 0);
  EXPECT_NE(std::strstr(error, "no valid prediction"), nullptr);

  Eigen::VectorXd state(6);
  state << 0.1, -0.2, 0.05, 0.3, -0.02, 0.01;
  const Eigen::Matrix<double, 6, 21, Eigen::RowMajor> ref = StraightReference(6, 20, 0.2, 0.6);
  Eigen::Matrix<double, 3, 21, Eigen::RowMajor> residuals;
  residuals.setZero();
  residuals.row(0).head<20>().setConstant(0.001);
  const Eigen::Vector2d q(3.0, 6.0);
  const Eigen::Vector2d anchor(0.5, 1.0);
  Eigen::Vector2d u0;
  p1_fusion_set_anchor(handle.get(), anchor.data());
  ASSERT_EQ(
    p1_fusion_solve(handle.get(), state.data(), ref.data(), residuals.data(), q.data(), 0.005,
      u0.data(), nullptr), 0) << p1_fusion_last_error();
  ASSERT_EQ(get_prediction(), 0) << error;
  EXPECT_TRUE(x.allFinite());
  EXPECT_TRUE(u.allFinite());
  EXPECT_TRUE(x.col(0).isApprox(state, 1e-12));
  EXPECT_EQ(u.col(0), u0);

  usv_acados::AcadosBackend backend(usv_acados::Model::Dynamic, problem);
  backend.set_anchor(anchor);
  const auto & candidate = backend.solve(state, Eigen::MatrixXd(ref), Eigen::MatrixXd(residuals),
    q, 0.005);
  ASSERT_TRUE(candidate.finite);
  EXPECT_LE((x - candidate.X_aug.topRows<6>()).cwiseAbs().maxCoeff(), 1e-12);
  EXPECT_LE((u - candidate.U).cwiseAbs().maxCoeff(), 1e-12);

  p1_fusion_accept(handle.get(), u0.data());
  ASSERT_EQ(get_prediction(), 0) << error;
  EXPECT_EQ(u.col(0), u0);
  p1_fusion_reset_warmstart(handle.get());
  EXPECT_NE(get_prediction(), 0);
  EXPECT_NE(std::strstr(error, "no valid prediction"), nullptr);

  ASSERT_EQ(
    p1_fusion_solve(handle.get(), state.data(), ref.data(), residuals.data(), q.data(), 0.005,
      u0.data(), nullptr), 0) << p1_fusion_last_error();
  state(0) = std::numeric_limits<double>::quiet_NaN();
  EXPECT_NE(
    p1_fusion_solve(handle.get(), state.data(), ref.data(), residuals.data(), q.data(), 0.005,
      u0.data(), nullptr), 0);
  EXPECT_NE(get_prediction(), 0);
  EXPECT_NE(std::strstr(error, "no valid prediction"), nullptr);
}

TEST(FusionCapi, RelinearizationUsesUnshiftedCandidateAndPreservesRateAnchor)
{
  const auto problem = DynamicProblem();
  void * raw_handle = nullptr;
  ASSERT_EQ(p1_fusion_create(problem.p_global.data(), -25.0, 25.0, 16.0, &raw_handle), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> handle(raw_handle, p1_fusion_destroy);
  EXPECT_NE(p1_fusion_relinearize_candidate(handle.get()), 0);

  const Eigen::VectorXd state = Eigen::VectorXd::Zero(6);
  const Eigen::Matrix<double, 6, 21, Eigen::RowMajor> ref = StraightReference(6, 20, 0.2, 0.6);
  Eigen::Matrix<double, 3, 21, Eigen::RowMajor> residuals =
    Eigen::Matrix<double, 3, 21, Eigen::RowMajor>::Zero();
  const Eigen::Vector2d anchor(-21.0, -20.0), q(25.0, 25.0);
  p1_fusion_set_anchor(handle.get(), anchor.data());
  Eigen::Vector2d first, second;
  ASSERT_EQ(p1_fusion_solve(handle.get(), state.data(), ref.data(), residuals.data(),
    q.data(), 2.0, first.data(), nullptr), 0) << p1_fusion_last_error();

  usv_acados::AcadosBackend backend(usv_acados::Model::Dynamic, problem);
  EXPECT_THROW(backend.warmstart_from_candidate_unshifted(), std::logic_error);
  backend.set_anchor(anchor);
  const auto initial = backend.solve(state, Eigen::MatrixXd(ref),
    Eigen::MatrixXd(residuals), q, 2.0);
  ASSERT_TRUE(initial.finite);
  backend.warmstart_from_candidate_unshifted();
  EXPECT_EQ(backend.warm_states(), initial.X_aug);
  EXPECT_EQ(backend.anchor(), anchor);
  ASSERT_EQ(p1_fusion_relinearize_candidate(handle.get()), 0) << p1_fusion_last_error();
  EXPECT_EQ(p1_fusion_has_warmstart(handle.get()), 1);

  residuals.row(2).head<20>().setConstant(0.025);
  ASSERT_EQ(p1_fusion_solve(handle.get(), state.data(), ref.data(), residuals.data(),
    q.data(), 2.0, second.data(), nullptr), 0) << p1_fusion_last_error();
  const auto & refined = backend.solve(state, Eigen::MatrixXd(ref),
    Eigen::MatrixXd(residuals), q, 2.0);
  ASSERT_TRUE(refined.finite);
  EXPECT_TRUE(second.isApprox(refined.U.col(0), 1e-12));
  EXPECT_LE((second - anchor).cwiseAbs().maxCoeff(), 16.0 + 1e-8);
  EXPECT_GT((refined.X_aug - initial.X_aug).norm(), 1e-3);
  EXPECT_EQ(backend.native_solve_entries(), 2u);

  p1_fusion_reset_warmstart(handle.get());
  EXPECT_NE(p1_fusion_relinearize_candidate(handle.get()), 0);
}

TEST(FusionCapi, ExplicitMatchingPathTangentPreservesLegacyPredictionBits)
{
  const auto problem = DynamicProblem();
  void * legacy_raw = nullptr;
  ASSERT_EQ(p1_fusion_create(problem.p_global.data(), -25.0, 25.0, 16.0, &legacy_raw), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> legacy(legacy_raw, p1_fusion_destroy);
  void * v2_raw = nullptr;
  ASSERT_EQ(p1_fusion_create(problem.p_global.data(), -25.0, 25.0, 16.0, &v2_raw), 0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> v2(v2_raw, p1_fusion_destroy);
  Eigen::VectorXd state(6);
  state << 0.1, -0.2, 0.5, 0.3, -0.02, 0.01;
  Eigen::Matrix<double, 6, 21, Eigen::RowMajor> ref = StraightReference(6, 20, 0.2, 0.6);
  ref.row(2).setConstant(0.5);
  const Eigen::Matrix<double, 3, 21, Eigen::RowMajor> residuals =
    Eigen::Matrix<double, 3, 21, Eigen::RowMajor>::Zero();
  const Eigen::Vector2d q(3.0, 6.0);
  Eigen::Vector2d legacy_u0, v2_u0;
  ASSERT_EQ(p1_fusion_solve(legacy.get(), state.data(), ref.data(), residuals.data(),
    q.data(), 0.005, legacy_u0.data(), nullptr), 0) << p1_fusion_last_error();
  ASSERT_EQ(p1_fusion_solve_v2(v2.get(), state.data(), ref.data(), ref.row(2).data(),
    residuals.data(), q.data(), 0.005, v2_u0.data(), nullptr), 0) << p1_fusion_last_error();
  EXPECT_EQ(std::memcmp(legacy_u0.data(), v2_u0.data(), 2 * sizeof(double)), 0);

  std::array<double, 6 * 21> legacy_x, v2_x;
  std::array<double, 2 * 20> legacy_u, v2_u;
  ASSERT_EQ(p1_fusion_get_prediction(static_cast<FusionHandle *>(legacy.get()),
    legacy_x.data(), legacy_u.data(), nullptr, 0), 0);
  ASSERT_EQ(p1_fusion_get_prediction(static_cast<FusionHandle *>(v2.get()),
    v2_x.data(), v2_u.data(), nullptr, 0), 0);
  EXPECT_EQ(std::memcmp(legacy_x.data(), v2_x.data(), sizeof(legacy_x)), 0);
  EXPECT_EQ(std::memcmp(legacy_u.data(), v2_u.data(), sizeof(legacy_u)), 0);

  auto bad_path = ref.row(2).eval();
  bad_path(20) = std::numeric_limits<double>::infinity();
  v2_u0.setConstant(123.0);
  EXPECT_NE(p1_fusion_solve_v2(v2.get(), state.data(), ref.data(), bad_path.data(),
    residuals.data(), q.data(), 0.005, v2_u0.data(), nullptr), 0);
  const char * error = p1_fusion_last_error();
  EXPECT_EQ(std::strncmp(error, "p1_fusion_solve: ", sizeof("p1_fusion_solve: ") - 1), 0);
  EXPECT_NE(std::strstr(error, "chi_path must be finite"), nullptr);
  EXPECT_EQ(v2_u0, Eigen::Vector2d::Constant(123.0));
  EXPECT_NE(p1_fusion_get_prediction(static_cast<FusionHandle *>(v2.get()),
    v2_x.data(), v2_u.data(), nullptr, 0), 0);
}

TEST(DynamicOcp, CrabbingHeadingDoesNotRotatePositionErrorWhenPathIsFixed)
{
  auto problem = DynamicProblem();
  problem.p_global(19) = 1.0;
  problem.p_global(20) = 100.0;
  Eigen::VectorXd state = Eigen::VectorXd::Zero(6);
  state(1) = 0.5;
  const double crab = std::acos(-1.0) / 3.0;
  Eigen::Matrix<double, 8, 1> state_aug = Eigen::Matrix<double, 8, 1>::Zero();
  state_aug.head<6>() = state;
  Eigen::Matrix<double, 13, 1> stage = Eigen::Matrix<double, 13, 1>::Zero();
  for (bool terminal : {false, true}) {
    stage(2) = 0.0;
    stage(12) = 0.0;
    const auto straight = EvaluateCost(problem.p_global, state_aug, Eigen::Vector2d::Zero(),
        stage, terminal);
    stage(2) = crab;
    const auto fixed = EvaluateCost(problem.p_global, state_aug, Eigen::Vector2d::Zero(),
        stage, terminal);
    const double scale = terminal ? problem.p_global(29) : 1.0;
    EXPECT_EQ(straight.residual.head<2>(), fixed.residual.head<2>());
    EXPECT_NEAR(0.5 * fixed.residual.head<2>().squaredNorm(), 25.0 * scale, 1e-12);
    EXPECT_NEAR(0.5 * fixed.residual.segment<2>(5).squaredNorm(),
      2.0 * scale * problem.p_global(21) * (1.0 - std::cos(crab)), 1e-12);
    stage(12) = crab;
    const auto rotated = EvaluateCost(problem.p_global, state_aug, Eigen::Vector2d::Zero(),
        stage, terminal);
    EXPECT_LT(rotated.residual.head<2>().squaredNorm(), fixed.residual.head<2>().squaredNorm());
    EXPECT_EQ(rotated.residual.segment<2>(5), fixed.residual.segment<2>(5));
  }

  Eigen::MatrixXd ref = StraightReference(6, 20, 0.2, 0.6);
  ref.row(2).setConstant(crab);
  const Eigen::MatrixXd residuals = Eigen::MatrixXd::Zero(3, 21);
  const Eigen::RowVectorXd chi_path = Eigen::RowVectorXd::Zero(21);
  usv_acados::AcadosBackend fixed(usv_acados::Model::Dynamic, problem);
  usv_acados::AcadosBackend rotated(usv_acados::Model::Dynamic, problem);
  const auto & a = fixed.solve(state, ref, residuals, Eigen::Vector2d::Zero(), 0.0,
      usv_acados::SolveHooks{}, chi_path.data());
  const auto & b = rotated.solve(state, ref, residuals, Eigen::Vector2d::Zero(), 0.0);
  ASSERT_TRUE(a.finite);
  ASSERT_TRUE(b.finite);
  EXPECT_GT(std::abs(fixed.candidate_cost() - rotated.candidate_cost()), 1e-3);
  EXPECT_GT((a.U.col(0) - b.U.col(0)).norm(), 1e-3);
}

TEST(AcadosInstanceIsolation, DimensionsFollowModel)
{
  usv_acados::AcadosBackend kinematic(
    usv_acados::Model::Kinematic, KinematicProblem());
  usv_acados::AcadosBackend dynamic(usv_acados::Model::Dynamic, DynamicProblem());

  EXPECT_EQ(kinematic.n_phys(), 5);
  EXPECT_EQ(kinematic.n_aug(), 7);
  EXPECT_EQ(dynamic.n_phys(), 6);
  EXPECT_EQ(dynamic.n_aug(), 8);
  EXPECT_EQ(kinematic.nu(), 2);
  EXPECT_EQ(dynamic.nu(), 2);
}

// 重置一个实例不得影响另一个实例的 warm 链与锚点。
TEST(AcadosInstanceIsolation, ResetDoesNotLeakAcrossInstances)
{
  usv_acados::AcadosBackend kinematic(
    usv_acados::Model::Kinematic, KinematicProblem());
  usv_acados::AcadosBackend dynamic(usv_acados::Model::Dynamic, DynamicProblem());

  const Eigen::Vector2d kin_anchor(1.2, 0.1);
  const Eigen::Vector2d dyn_anchor(5.0, -5.0);

  Eigen::VectorXd kin_state(5);
  kin_state << 0.0, 0.0, 0.0, 0.8, 0.0;
  Eigen::VectorXd dyn_state(6);
  dyn_state << 0.0, 0.0, 0.0, 0.8, 0.0, 0.0;

  const Eigen::MatrixXd kin_ref = StraightReference(3, 20, 0.2, 0.8);
  const Eigen::MatrixXd dyn_ref = StraightReference(6, 20, 0.2, 0.8);

  // 交错两拍, 两个实例各自建立 warm 链。
  kinematic.set_anchor(kin_anchor);
  dynamic.set_anchor(dyn_anchor);
  for (int tick = 0; tick < 2; ++tick) {
    const auto & kin_candidate = kinematic.solve(kin_state, kin_ref);
    ASSERT_TRUE(kin_candidate.finite) << "kin status=" << kin_candidate.status;
    ASSERT_TRUE(kin_candidate.status == 0) << "kin status=" << kin_candidate.status;
    kinematic.accept_candidate();

    const auto & dyn_candidate = dynamic.solve(dyn_state, dyn_ref);
    ASSERT_TRUE(dyn_candidate.finite) << "dyn status=" << dyn_candidate.status;
    ASSERT_TRUE(dyn_candidate.status == 0) << "dyn status=" << dyn_candidate.status;
    dynamic.accept_candidate();
  }

  ASSERT_TRUE(kinematic.has_warmstart());
  ASSERT_TRUE(dynamic.has_warmstart());
  const Eigen::Vector2d dyn_anchor_after = dynamic.anchor();
  const Eigen::MatrixXd dyn_warm_before = dynamic.warm_states();

  // 只重置运动学实例。
  kinematic.reset_warmstart();
  EXPECT_FALSE(kinematic.has_warmstart());
  EXPECT_TRUE(kinematic.anchor().isZero());

  // 动态实例的锚点/热启动必须逐位不变。
  EXPECT_TRUE(dynamic.has_warmstart());
  EXPECT_TRUE(dynamic.anchor() == dyn_anchor_after);
  EXPECT_TRUE(dynamic.warm_states() == dyn_warm_before);

  // 动态实例继续求解仍成功, 且首拍速率约束仍锚定在 reset 之前的锚点。
  const auto & next = dynamic.solve(dyn_state, dyn_ref);
  ASSERT_TRUE(next.finite);
  ASSERT_EQ(next.status, 0);
  const Eigen::Vector2d first_control = next.U.col(0);
  EXPECT_LE((first_control - dyn_anchor_after).cwiseAbs().maxCoeff(),
            80.0 * 0.2 + 1e-6);
  EXPECT_TRUE(next.X_aug.col(0).head(6).isApprox(dyn_state, 1e-9));
  // 增广尾部 = 本拍锚点 (未被 reset 影响)
  EXPECT_LE((next.X_aug.col(0).tail(2) - dyn_anchor_after).cwiseAbs().maxCoeff(),
            1e-12);
  dynamic.accept_candidate();

  // 运动学实例重置后重新建立 warm 链也不受影响。
  const auto & kin_next = kinematic.solve(kin_state, kin_ref);
  ASSERT_TRUE(kin_next.finite);
  ASSERT_EQ(kin_next.status, 0);
  EXPECT_TRUE(kin_next.X_aug.col(0).head(5).isApprox(kin_state, 1e-9));
}

TEST(AcadosInstanceIsolation, InvalidDimensionsAreRejected)
{
  usv_acados::Problem problem = KinematicProblem();
  problem.p_global.resize(7);
  EXPECT_THROW(
    usv_acados::AcadosBackend(usv_acados::Model::Kinematic, problem),
    std::invalid_argument);

  usv_acados::Problem wrong_n = KinematicProblem();
  wrong_n.N = 21;
  EXPECT_THROW(
    usv_acados::AcadosBackend(usv_acados::Model::Kinematic, wrong_n),
    std::runtime_error);

  usv_acados::Problem wrong_dt = KinematicProblem();
  wrong_dt.dt = 0.25;
  EXPECT_THROW(
    usv_acados::AcadosBackend(usv_acados::Model::Kinematic, wrong_dt),
    std::runtime_error);

  EXPECT_THROW(
    usv_acados::AcadosBackend(usv_acados::Model::Dynamic, KinematicProblem()),
    std::invalid_argument);

  usv_acados::AcadosBackend kinematic(
    usv_acados::Model::Kinematic, KinematicProblem());
  Eigen::VectorXd state5(5);
  state5 << 0.0, 0.0, 0.0, 0.8, 0.0;
  Eigen::VectorXd state6(6);
  state6 << 0.0, 0.0, 0.0, 0.8, 0.0, 0.0;
  EXPECT_THROW(
    kinematic.solve(state6, StraightReference(3, 20, 0.2, 0.8)),
    std::invalid_argument);
  EXPECT_THROW(
    kinematic.solve(state5, StraightReference(6, 20, 0.2, 0.8)),
    std::invalid_argument);

  Eigen::VectorXd nan_state(5);
  nan_state << std::nan(""), 0.0, 0.0, 0.8, 0.0;
  EXPECT_THROW(
    kinematic.solve(nan_state, StraightReference(3, 20, 0.2, 0.8)),
    std::invalid_argument);
}

// accept_candidate 之前不得有可提交候选: 这是适配器门禁的前提。
TEST(AcadosInstanceIsolation, CandidateCostRequiresFiniteCandidate)
{
  usv_acados::AcadosBackend kinematic(
    usv_acados::Model::Kinematic, KinematicProblem());
  EXPECT_THROW(kinematic.candidate_cost(), std::logic_error);
  EXPECT_THROW(kinematic.accept_candidate(), std::logic_error);
}

TEST(AcadosInstanceIsolation, StageResidualAndFirstStepPreferenceSemantics)
{
  usv_acados::AcadosBackend nominal(usv_acados::Model::Dynamic, DynamicProblem());
  usv_acados::AcadosBackend zero_res(usv_acados::Model::Dynamic, DynamicProblem());
  usv_acados::AcadosBackend gp_bias(usv_acados::Model::Dynamic, DynamicProblem());
  usv_acados::AcadosBackend ppo_pref(usv_acados::Model::Dynamic, DynamicProblem());
  usv_acados::AcadosBackend zero_lam(usv_acados::Model::Dynamic, DynamicProblem());

  Eigen::VectorXd state6(6);
  state6 << 0.0, 0.0, 0.0, 0.6, 0.0, 0.0;
  Eigen::MatrixXd ref6 = StraightReference(6, 20, 0.2, 0.8);
  Eigen::MatrixXd res_zero = Eigen::MatrixXd::Zero(3, 21);

  const auto c_nom = nominal.solve(state6, ref6);
  const auto c_zero = zero_res.solve(state6, ref6, res_zero, Eigen::Vector2d(10.0, 10.0), 0.0);
  ASSERT_TRUE(c_nom.finite && c_zero.finite);
  EXPECT_LT((c_nom.U - c_zero.U).cwiseAbs().maxCoeff(), 1e-12);
  EXPECT_LT((c_nom.X_aug - c_zero.X_aug).cwiseAbs().maxCoeff(), 1e-12);

  // Known positive surge velocity residual -> lower thrust required to match target speed.
  Eigen::MatrixXd res_surge = Eigen::MatrixXd::Zero(3, 21);
  res_surge.row(0).setConstant(0.08);
  const auto c_gp = gp_bias.solve(state6, ref6, res_surge, Eigen::Vector2d::Zero(), 0.0);
  ASSERT_TRUE(c_gp.finite);
  EXPECT_LT(c_gp.U(0, 0), c_nom.U(0, 0) - 0.1);

  // lambda_pi == 0 ignores q_pi; lambda_pi > 0 pulls U(:,0) toward q_pi within bounds.
  const Eigen::Vector2d q_target(12.0, -4.0);
  const auto c_l0 = zero_lam.solve(state6, ref6, res_zero, q_target, 0.0);
  EXPECT_LT((c_l0.U - c_nom.U).cwiseAbs().maxCoeff(), 1e-12);

  const auto c_pref = ppo_pref.solve(state6, ref6, res_zero, q_target, 5.0);
  ASSERT_TRUE(c_pref.finite);
  EXPECT_LT((c_pref.U.col(0) - q_target).norm(), (c_nom.U.col(0) - q_target).norm());
  for (int k = 0; k < 20; ++k) {
    EXPECT_GE(c_pref.U(0, k), -25.0 - 1e-6);
    EXPECT_LE(c_pref.U(0, k), 25.0 + 1e-6);
    EXPECT_GE(c_pref.U(1, k), -25.0 - 1e-6);
    EXPECT_LE(c_pref.U(1, k), 25.0 + 1e-6);
  }
  const double du0_l = std::abs(c_pref.U(0, 0) - 0.0);
  const double du0_r = std::abs(c_pref.U(1, 0) - 0.0);
  EXPECT_LE(du0_l, 16.0 + 1e-4);
  EXPECT_LE(du0_r, 16.0 + 1e-4);
}

TEST(FusionCapi, UpdateCostWeightsMatchesFreshSolverPreservesWarmstartAndEnforcesZ2)
{
  const auto base_problem = DynamicProblem();
  void * mod_raw = nullptr;
  ASSERT_EQ(
    p1_fusion_create_v2(
      base_problem.p_global.data(), static_cast<int>(base_problem.p_global.size()),
      -25.0, 25.0, 16.0, &mod_raw),
    0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> mod(mod_raw, p1_fusion_destroy);

  const std::array<double, 6> new_q = {30.0, 320.0, 22.0, 25.0, 1.0, 8.0};
  const std::array<double, 2> new_r = {0.08, 0.20};
  const std::array<double, 2> new_rd = {0.55, 0.55};
  const double new_qf = 8.0;

  auto fresh_problem = base_problem;
  for (int i = 0; i < 6; ++i) {
    fresh_problem.p_global(19 + i) = new_q[static_cast<std::size_t>(i)];
  }
  for (int i = 0; i < 2; ++i) {
    fresh_problem.p_global(25 + i) = new_r[static_cast<std::size_t>(i)];
    fresh_problem.p_global(27 + i) = new_rd[static_cast<std::size_t>(i)];
  }
  fresh_problem.p_global(29) = new_qf;
  void * fresh_raw = nullptr;
  ASSERT_EQ(
    p1_fusion_create_v2(
      fresh_problem.p_global.data(), static_cast<int>(fresh_problem.p_global.size()),
      -25.0, 25.0, 16.0, &fresh_raw),
    0);
  const std::unique_ptr<void, decltype(& p1_fusion_destroy)> fresh(fresh_raw, p1_fusion_destroy);

  // Reject invalid / asymmetric weights without mutating active state.
  const std::array<double, 2> asym_rd = {0.55, 0.75};
  const std::array<double, 6> neg_q = {30.0, -5.0, 22.0, 25.0, 1.0, 8.0};
  EXPECT_NE(
    p1_fusion_update_cost_weights(mod.get(), new_q.data(), new_r.data(), asym_rd.data(), new_qf),
    0);
  EXPECT_NE(
    p1_fusion_update_cost_weights(mod.get(), neg_q.data(), new_r.data(), new_rd.data(), new_qf),
    0);
  EXPECT_NE(
    p1_fusion_update_cost_weights(
      mod.get(), new_q.data(), new_r.data(), new_rd.data(),
      std::numeric_limits<double>::quiet_NaN()),
    0);

  // Valid update matches fresh-created solver bit-for-bit on cold start.
  ASSERT_EQ(
    p1_fusion_update_cost_weights(mod.get(), new_q.data(), new_r.data(), new_rd.data(), new_qf),
    0) << p1_fusion_last_error();

  std::array<double, 6> got_q{};
  std::array<double, 2> got_r{}, got_rd{};
  double got_qf = 0.0;
  ASSERT_EQ(
    p1_fusion_get_cost_weights(
      static_cast<FusionHandle *>(mod.get()), got_q.data(), got_r.data(), got_rd.data(), &got_qf),
    0);
  EXPECT_DOUBLE_EQ(got_q[1], 320.0);
  EXPECT_DOUBLE_EQ(got_q[2], 22.0);
  EXPECT_DOUBLE_EQ(got_rd[0], 0.55);
  EXPECT_DOUBLE_EQ(got_qf, 8.0);

  Eigen::VectorXd state(6);
  state << 0.05, 0.28, -0.14, 0.55, 0.06, -0.08;
  const Eigen::Matrix<double, 6, 21, Eigen::RowMajor> ref = StraightReference(6, 20, 0.2, 0.6);
  const Eigen::Matrix<double, 3, 21, Eigen::RowMajor> res =
    Eigen::Matrix<double, 3, 21, Eigen::RowMajor>::Zero();
  const Eigen::Vector2d q_zero(0.0, 0.0);
  Eigen::Vector2d u_mod, u_fresh;
  ASSERT_EQ(
    p1_fusion_solve_v2(
      mod.get(), state.data(), ref.data(), ref.row(2).data(), res.data(),
      q_zero.data(), 0.0, u_mod.data(), nullptr),
    0) << p1_fusion_last_error();
  ASSERT_EQ(
    p1_fusion_solve_v2(
      fresh.get(), state.data(), ref.data(), ref.row(2).data(), res.data(),
      q_zero.data(), 0.0, u_fresh.data(), nullptr),
    0) << p1_fusion_last_error();
  EXPECT_LT((u_mod - u_fresh).cwiseAbs().maxCoeff(), 1e-12);

  // Accept candidate to populate warmstart, then update weights again and confirm warmstart stays.
  p1_fusion_accept(mod.get(), u_mod.data());
  EXPECT_EQ(p1_fusion_has_warmstart(mod.get()), 1);
  const std::array<double, 6> next_q = {30.0, 180.0, 40.0, 25.0, 1.0, 8.0};
  const std::array<double, 2> next_rd = {0.95, 0.95};
  ASSERT_EQ(
    p1_fusion_update_cost_weights(mod.get(), next_q.data(), new_r.data(), next_rd.data(), new_qf),
    0);
  EXPECT_EQ(p1_fusion_has_warmstart(mod.get()), 1);

  // Verify exact Z2 port-starboard symmetry under updated weights on cold start.
  p1_fusion_reset_warmstart(mod.get());
  p1_fusion_reset_warmstart(fresh.get());
  ASSERT_EQ(
    p1_fusion_update_cost_weights(fresh.get(), next_q.data(), new_r.data(), next_rd.data(), new_qf),
    0);
  Eigen::VectorXd state_mir = state;
  state_mir(1) = -state(1);
  state_mir(2) = -state(2);
  state_mir(4) = -state(4);
  state_mir(5) = -state(5);
  Eigen::Vector2d u_orig, u_mir;
  ASSERT_EQ(
    p1_fusion_solve_v2(
      mod.get(), state.data(), ref.data(), ref.row(2).data(), res.data(),
      q_zero.data(), 0.0, u_orig.data(), nullptr),
    0);
  ASSERT_EQ(
    p1_fusion_solve_v2(
      fresh.get(), state_mir.data(), ref.data(), ref.row(2).data(), res.data(),
      q_zero.data(), 0.0, u_mir.data(), nullptr),
    0);
  EXPECT_LT(std::abs(u_mir(0) - u_orig(1)), 1e-12);
  EXPECT_LT(std::abs(u_mir(1) - u_orig(0)), 1e-12);

  // Reset restores baseline weights.
  ASSERT_EQ(p1_fusion_reset_cost_weights(mod.get()), 0);
  ASSERT_EQ(
    p1_fusion_get_cost_weights(
      static_cast<FusionHandle *>(mod.get()), got_q.data(), got_r.data(), got_rd.data(), &got_qf),
    0);
  EXPECT_DOUBLE_EQ(got_q[1], base_problem.p_global(20));
  EXPECT_DOUBLE_EQ(got_rd[0], base_problem.p_global(27));
}
