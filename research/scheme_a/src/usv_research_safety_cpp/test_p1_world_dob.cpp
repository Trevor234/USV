// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <limits>

#include "p1_world_dob.hpp"

namespace
{

// Use a full linear solve so swapped or missing cross terms fail the test.
Eigen::Vector3d velocity_increment(
    const usv_mpc::HydroParams & p, const Eigen::Vector3d & wrench, double psi, double dt)
{
  Eigen::Matrix3d mass;
  mass << p.mass - p.Xu_dot, 0.0, 0.0,
      0.0, p.mass - p.Yv_dot, p.mass * p.xg - p.Yr_dot,
      0.0, p.mass * p.xg - p.Nv_dot, p.Iz - p.Nr_dot;
  const Eigen::Vector2d body_force = Eigen::Rotation2Dd(-psi) * wrench.head<2>();
  return mass.fullPivLu().solve(Eigen::Vector3d(body_force[0], body_force[1], wrench[2])) * dt;
}

TEST(WorldFrameDob, TracksConstantWorldWrenchAcrossHeadingsAndSubtractsGp)
{
  usv_mpc::HydroParams hydro;
  hydro.Yr_dot = 0.8;
  hydro.Nv_dot = -1.0;
  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  p1_dob::WorldFrameDob dob(hydro, config);
  constexpr double dt = 0.2;
  const usv_mpc::USVDynamicModel nominal(dt, 4, hydro);
  const Eigen::Vector2d u(4.0, 6.0);
  const Eigen::Vector3d gp(0.018, -0.012, 0.02);
  const Eigen::Vector3d wrench(4.0, -3.0, 0.7);
  usv_mpc::Vector6d prev;
  prev << 1.0, 2.0, -2.0, 0.7, -0.1, 0.3;
  for (int k = 1; k <= 600; ++k)
  {
    usv_mpc::Vector6d curr = nominal.forward(prev, u);
    curr.tail<3>() += gp + velocity_increment(hydro, wrench, prev[2], dt);
    ASSERT_TRUE(dob.update(prev, u, curr, gp, dt));
    EXPECT_EQ(dob.updates(), static_cast<unsigned>(k));
    if (k == 1)
    {
      const double gain = (1.0 - config.pole_force) * (1.0 - config.pole_force);
      EXPECT_LT((dob.force_world() - gain * wrench.head<2>()).norm(), 1e-14);
      EXPECT_NEAR(dob.moment_r(), gain * wrench[2], 1e-14);
    }
    prev = curr;
    prev[2] = 0.17 * k;
  }
  EXPECT_LT((dob.force_world() - wrench.head<2>()).norm(), 1e-8);
  EXPECT_NEAR(dob.moment_r(), wrench[2], 1e-8);
  EXPECT_LT((dob.stage_velocity_residual(prev[2], dt) -
      velocity_increment(hydro, wrench, prev[2], dt)).norm(), 1e-9);
  EXPECT_LT((dob.filtered_velocity() - prev.tail<3>()).norm(), 1e-9);
}

TEST(WorldFrameDob, SurgeStepFollowsTheRepeatedDiscretePole)
{
  usv_mpc::HydroParams hydro;
  hydro.Xu = hydro.Xuu = 0.0;
  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  config.pole_force = 0.8;
  p1_dob::WorldFrameDob dob(hydro, config);
  usv_mpc::Vector6d prev = usv_mpc::Vector6d::Zero();
  constexpr double dt = 0.2, force = 2.0;
  const double dv = dt * force / (hydro.mass - hydro.Xu_dot);
  for (int k = 1; k <= 40; ++k)
  {
    auto curr = prev;
    curr[3] = k * dv;
    ASSERT_TRUE(dob.update(prev, Eigen::Vector2d::Zero(), curr, Eigen::Vector3d::Zero(), dt));
    const double p = config.pole_force;
    EXPECT_NEAR(dob.force_world()[0], force * (1.0 - (1.0 + k * (1.0 - p)) * std::pow(p, k)),
                1e-14);
    EXPECT_NEAR(dob.filtered_velocity()[0], curr[3] - k * std::pow(p, k + 1) * dv, 1e-14);
    prev = curr;
  }
}

TEST(WorldFrameDob, SaturationIsRadialAndReflectionEquivariant)
{
  const usv_mpc::HydroParams hydro;
  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  config.pole_force = config.pole_moment = 0.5;
  p1_dob::WorldFrameDob left(hydro, config), right(hydro, config);
  const usv_mpc::USVDynamicModel nominal(0.2, 4, hydro);
  const Eigen::Vector3d reflect_wrench(1.0, -1.0, -1.0);
  const Eigen::Vector3d wrench(30.0, -40.0, 10.0);
  usv_mpc::Vector6d reflect_state, prev;
  reflect_state << 1, -1, -1, 1, -1, -1;
  prev << -1.0, 2.0, 0.0, 0.5, 0.1, 0.4;
  const Eigen::Vector2d u(2.0, 8.0);
  const Eigen::Vector3d gp(0.02, -0.01, -0.03);
  for (int k = 0; k < 30; ++k)
  {
    prev[2] = k * 0.21;
    auto curr = nominal.forward(prev, u);
    curr.tail<3>() += gp + velocity_increment(hydro, wrench, prev[2], 0.2);
    ASSERT_TRUE(left.update(prev, u, curr, gp, 0.2));
    ASSERT_TRUE(right.update(prev.cwiseProduct(reflect_state), u.reverse(),
                             curr.cwiseProduct(reflect_state), gp.cwiseProduct(reflect_wrench), 0.2));
    EXPECT_LE(left.force_world().norm(), 8.0 + 1e-14);
    EXPECT_LE(std::abs(left.moment_r()), 2.0);
    if (k == 0)
    {
      EXPECT_LT((left.force_world() - Eigen::Vector2d(2.25, -3.0)).norm(), 1e-14);
      EXPECT_DOUBLE_EQ(left.moment_r(), 1.0);
    }
    EXPECT_NEAR(left.force_world()[0], right.force_world()[0], 1e-14);
    EXPECT_NEAR(left.force_world()[1], -right.force_world()[1], 1e-14);
    EXPECT_LT(std::abs(left.moment_r() + right.moment_r()), 1e-14);
    EXPECT_LT((left.filtered_velocity() -
        right.filtered_velocity().cwiseProduct(reflect_wrench)).cwiseAbs().maxCoeff(), 1e-14);
    const auto res = left.stage_velocity_residual(prev[2] + 0.2, 0.2);
    const auto mirrored = right.stage_velocity_residual(-prev[2] - 0.2, 0.2);
    EXPECT_LT((res - mirrored.cwiseProduct(reflect_wrench)).cwiseAbs().maxCoeff(), 1e-14);
  }
}

TEST(WorldFrameDob, InvalidUpdatesLeaveTheEstimateUntouched)
{
  const auto x = usv_mpc::Vector6d::Zero().eval();
  const auto u = Eigen::Vector2d::Zero().eval();
  const auto gp = Eigen::Vector3d::Zero().eval();
  p1_dob::WorldFrameDob disabled;
  EXPECT_FALSE(disabled.update(x, u, x, gp, 0.2));
  EXPECT_FALSE(disabled.has_velocity_estimate());

  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  p1_dob::WorldFrameDob dob({}, config);
  auto curr = x;
  curr[4] = 0.02;
  EXPECT_FALSE(dob.update(x, u, curr, gp, 0.02));
  EXPECT_FALSE(dob.has_velocity_estimate());
  ASSERT_TRUE(dob.update(x, u, curr, gp, 0.2));
  EXPECT_TRUE(dob.has_velocity_estimate());
  const auto force = dob.force_world();
  const auto moment = dob.moment_r();
  const auto velocity = dob.filtered_velocity();
  for (const double dt : {0.02, 0.6, std::numeric_limits<double>::quiet_NaN()})
    EXPECT_FALSE(dob.update(x, u, curr, gp, dt));
  curr[0] = std::numeric_limits<double>::infinity();
  EXPECT_FALSE(dob.update(x, u, curr, gp, 0.2));
  EXPECT_EQ(dob.updates(), 1u);
  EXPECT_EQ(dob.force_world(), force);
  EXPECT_EQ(dob.moment_r(), moment);
  EXPECT_EQ(dob.filtered_velocity(), velocity);
  EXPECT_TRUE(dob.stage_velocity_residual(0.0, -0.1).isZero(0.0));
  dob.reset();
  EXPECT_EQ(dob.updates(), 0u);
  EXPECT_FALSE(dob.has_velocity_estimate());
  EXPECT_TRUE(dob.filtered_velocity().isZero(0.0));
  EXPECT_TRUE(dob.stage_velocity_residual(0.2, 0.2).isZero(0.0));
}

TEST(WorldFrameDob, EnabledConfigurationRequiresStrictlyStablePoles)
{
  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  for (const double pole : {-0.1, 0.0, 1.0, 1.1, std::numeric_limits<double>::infinity(),
                           std::numeric_limits<double>::quiet_NaN()})
  {
    config.pole_force = pole;
    EXPECT_THROW(p1_dob::WorldFrameDob({}, config), std::invalid_argument);
    config.pole_force = 0.85;
    config.pole_moment = pole;
    EXPECT_THROW(p1_dob::WorldFrameDob({}, config), std::invalid_argument);
    config.pole_moment = 0.85;
  }
}

}  // namespace
