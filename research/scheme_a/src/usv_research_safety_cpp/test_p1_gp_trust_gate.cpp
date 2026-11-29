// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <limits>

#include "p1_gp_trust_gate.hpp"

namespace
{
using p1_gp_trust::DualHypothesisGpTrustGate;
using p1_gp_trust::GpTrustGateConfig;
using p1_dob::WorldFrameDobConfig;
using usv_mpc::Vector6d;

WorldFrameDobConfig enabled_dob()
{
  WorldFrameDobConfig config;
  config.enabled = true;
  return config;
}

TEST(GpTrustGate, ValidatesEnabledConfigurations)
{
  GpTrustGateConfig config;
  config.sigma_u = 0.0;
  EXPECT_NO_THROW(DualHypothesisGpTrustGate({}, {}, config));
  config.enabled = true;
  EXPECT_THROW(DualHypothesisGpTrustGate({}, enabled_dob(), config), std::invalid_argument);
  config.sigma_u = 0.02;
  EXPECT_THROW(DualHypothesisGpTrustGate({}, {}, config), std::invalid_argument);
  EXPECT_NO_THROW(DualHypothesisGpTrustGate({}, enabled_dob(), config));

  const double nan = std::numeric_limits<double>::quiet_NaN();
  for (const auto field : {&GpTrustGateConfig::alpha_max, &GpTrustGateConfig::d0,
      &GpTrustGateConfig::s_score, &GpTrustGateConfig::tau0, &GpTrustGateConfig::alpha_beta,
      &GpTrustGateConfig::beta_min, &GpTrustGateConfig::beta_init, &GpTrustGateConfig::score_clip,
      &GpTrustGateConfig::sigma_u, &GpTrustGateConfig::sigma_v, &GpTrustGateConfig::sigma_r,
      &GpTrustGateConfig::gamma_d, &GpTrustGateConfig::alpha_min_wrench,
      &GpTrustGateConfig::f_ref_n, &GpTrustGateConfig::m_ref_nm})
  {
    auto invalid = config;
    invalid.*field = nan;
    EXPECT_THROW(DualHypothesisGpTrustGate({}, enabled_dob(), invalid), std::invalid_argument);
  }
}

TEST(GpTrustGate, InvalidStepsAreAtomicAndResetClearsBothObservers)
{
  GpTrustGateConfig config;
  config.enabled = true;
  DualHypothesisGpTrustGate gate({}, enabled_dob(), config);
  const Vector6d prev = Vector6d::Zero();
  const Eigen::Vector2d command = Eigen::Vector2d::Zero();
  Vector6d curr = prev;
  curr.tail<3>() << 0.05, -0.03, 0.02;
  const Eigen::Vector3d gp(0.05, -0.02, 0.01);
  ASSERT_TRUE(gate.update(prev, command, curr, gp, 0.2));
  const auto before = gate;

  auto invalid_gp = gp;
  invalid_gp[0] = std::numeric_limits<double>::infinity();
  EXPECT_FALSE(gate.update(prev, command, curr, invalid_gp, 0.2));
  EXPECT_FALSE(gate.update(prev, command, curr, gp, 0.01));
  for (const auto * dob : {&gate.dob_no_gp(), &gate.dob_with_gp()}) EXPECT_EQ(dob->updates(), 1u);
  EXPECT_EQ(gate.dob_no_gp().force_world(), before.dob_no_gp().force_world());
  EXPECT_EQ(gate.dob_with_gp().force_world(), before.dob_with_gp().force_world());
  EXPECT_EQ(gate.filtered_velocity(), before.filtered_velocity());
  EXPECT_EQ(gate.updates(), before.updates());
  EXPECT_EQ(gate.beta_gp(), before.beta_gp());
  EXPECT_EQ(gate.score(), before.score());
  EXPECT_EQ(gate.j0(), before.j0());
  EXPECT_EQ(gate.j1(), before.j1());
  EXPECT_EQ(gate.last_d2(), before.last_d2());
  EXPECT_EQ(gate.last_delta(), before.last_delta());
  EXPECT_EQ(gate.last_r0(), before.last_r0());
  EXPECT_EQ(gate.last_r1(), before.last_r1());
  EXPECT_EQ(gate.last_eps0(), before.last_eps0());

  auto dob = gate.dob_no_gp();
  Eigen::Vector3d innovation = Eigen::Vector3d::Ones();
  EXPECT_FALSE(dob.update(prev, command, curr, invalid_gp, 0.2, &innovation));
  EXPECT_EQ(innovation, Eigen::Vector3d::Ones());
  ASSERT_TRUE(dob.update(prev, command, curr, gp, 0.2, &innovation));
  EXPECT_FALSE(innovation.isOnes());

  const auto blended = gate.blended_dob();
  EXPECT_TRUE(blended.has_velocity_estimate());
  EXPECT_EQ(blended.filtered_velocity(), gate.filtered_velocity());
  EXPECT_LT((blended.stage_velocity_residual(0.7, 0.2) -
    gate.stage_velocity_residual(0.7, 0.2)).cwiseAbs().maxCoeff(), 1e-12);

  gate.reset();
  EXPECT_FALSE(gate.blended_dob().has_velocity_estimate());
  EXPECT_TRUE(gate.force_world().isZero());
  EXPECT_EQ(gate.moment_r(), 0.0);
  EXPECT_EQ(gate.beta_gp(), config.beta_init);
  EXPECT_EQ(gate.score(), 0.0);
  EXPECT_EQ(gate.last_r0(), 0.0);
  EXPECT_EQ(gate.last_r1(), 0.0);
  EXPECT_TRUE(gate.last_eps0().isZero());
  EXPECT_EQ(gate.updates(), 0u);
  EXPECT_EQ(gate.dob_no_gp().updates(), 0u);
  EXPECT_EQ(gate.dob_with_gp().updates(), 0u);
}

TEST(GpTrustGate, ReflectionPreservesEvidenceAndReflectsObserverOutputs)
{
  GpTrustGateConfig config;
  config.enabled = true;
  config.gamma_d = 0.4;
  usv_mpc::HydroParams hydro;
  hydro.Yr_dot = 0.7;
  DualHypothesisGpTrustGate left(hydro, enabled_dob(), config), right(hydro, enabled_dob(), config);
  usv_mpc::USVDynamicModel nominal(0.2, 4, hydro);
  const Eigen::Vector3d reflect_velocity(1.0, -1.0, -1.0);
  Vector6d reflect_state, prev;
  reflect_state << 1, -1, -1, 1, -1, -1;
  prev << 1., -2., 0.3, 0.5, 0.1, -0.2;
  double max_error = 0.;
  for (int k = 0; k < 80; ++k)
  {
    const Eigen::Vector2d command(4.0 + std::sin(k * 0.1), 5.0 + std::cos(k * 0.2));
    const Eigen::Vector3d gp(0.04, 0.02 * std::cos(k * 0.15), -0.01);
    auto curr = nominal.forward(prev, command);
    curr.tail<3>() += gp + Eigen::Vector3d(0.01, -0.02, 0.01);
    ASSERT_TRUE(left.update(prev, command, curr, gp, 0.2));
    ASSERT_TRUE(right.update(prev.cwiseProduct(reflect_state), command.reverse(),
      curr.cwiseProduct(reflect_state), gp.cwiseProduct(reflect_velocity), 0.2));
    for (auto accessor : {&DualHypothesisGpTrustGate::beta_gp, &DualHypothesisGpTrustGate::score,
        &DualHypothesisGpTrustGate::j0, &DualHypothesisGpTrustGate::j1,
        &DualHypothesisGpTrustGate::last_d2, &DualHypothesisGpTrustGate::last_delta})
    {
      max_error = std::max(max_error, std::abs((left.*accessor)() - (right.*accessor)()));
    }
    for (const auto & observers : {std::make_pair(&left.dob_no_gp(), &right.dob_no_gp()),
        std::make_pair(&left.dob_with_gp(), &right.dob_with_gp())})
    {
      const Eigen::Vector3d a(observers.first->force_world()[0], observers.first->force_world()[1],
        observers.first->moment_r());
      const Eigen::Vector3d b(observers.second->force_world()[0], observers.second->force_world()[1],
        observers.second->moment_r());
      max_error = std::max(max_error, (a - b.cwiseProduct(reflect_velocity)).cwiseAbs().maxCoeff());
    }
    max_error = std::max(max_error, (left.filtered_velocity() -
      right.filtered_velocity().cwiseProduct(reflect_velocity)).cwiseAbs().maxCoeff());
    max_error = std::max(max_error, (left.stage_velocity_residual(prev[2], 0.2) -
      right.stage_velocity_residual(-prev[2], 0.2).cwiseProduct(reflect_velocity)).cwiseAbs().maxCoeff());
    prev = curr;
  }
  EXPECT_LE(max_error, 1e-12);
  RecordProperty("max_z2_difference", max_error == 0.0 ? "0" : std::to_string(max_error * 1e15) + "e-15");
}

TEST(GpTrustGate, ZeroExcitationLeavesScoreAndEnergyUnchanged)
{
  GpTrustGateConfig config;
  config.enabled = true;
  DualHypothesisGpTrustGate gate({}, enabled_dob(), config);
  Vector6d prev = Vector6d::Zero();
  prev[3] = 0.6;
  const Eigen::Vector2d command(3., 3.);
  const usv_mpc::USVDynamicModel nominal;
  for (int k = 0; k < 40; ++k)
  {
    const auto curr = nominal.forward(prev, command);
    ASSERT_TRUE(gate.update(prev, command, curr, Eigen::Vector3d::Zero(), 0.2));
    EXPECT_EQ(gate.last_d2(), 0.0);
    EXPECT_EQ(gate.score(), 0.0);
    EXPECT_EQ(gate.j0(), 0.0);
    EXPECT_EQ(gate.j1(), 0.0);
    EXPECT_EQ(gate.beta_gp(), config.beta_init);
    prev = curr;
  }
}

TEST(GpTrustGate, ConvergesToTheConsistentHypothesisAfterMismatchSwitch)
{
  GpTrustGateConfig config;
  config.enabled = true;
  usv_mpc::HydroParams hydro;
  hydro.Xu = hydro.Xuu = 0.0;
  DualHypothesisGpTrustGate gate(hydro, enabled_dob(), config);
  Vector6d prev = Vector6d::Zero();
  const Eigen::Vector2d command = Eigen::Vector2d::Zero();
  for (int k = 0; k < 160; ++k)
  {
    const Eigen::Vector3d gp(k % 2 == 0 ? 0.06 : -0.06, 0., 0.);
    auto curr = prev;
    if (k < 80) curr.tail<3>() += gp;
    ASSERT_TRUE(gate.update(prev, command, curr, gp, 0.2));
    if (k == 79) {
      EXPECT_GT(gate.beta_gp(), 0.95);
      EXPECT_GT(gate.j0(), gate.j1());
    }
    prev = curr;
  }
  EXPECT_LT(gate.beta_gp(), 0.05);
  EXPECT_LT(gate.j0(), gate.j1());
}
}  // namespace
