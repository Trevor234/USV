// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <iostream>
#include <limits>
#include <string_view>

#include <nlohmann/json.hpp>

#include "p1_gp_snapshot.hpp"
#include "p1_smooth_gate.hpp"

namespace
{
using p1_smooth_gate::SmoothGateConfig;
using p1_smooth_gate::compute_smooth_gate_weight;
using p1_smooth_gate::smoothstep_c1;

TEST(SmoothGate, SmoothstepClampsAndHasZeroEndpointSlopes)
{
  EXPECT_EQ(smoothstep_c1(-1.0, 0.02, 0.08), 0.0);
  EXPECT_EQ(smoothstep_c1(0.02, 0.02, 0.08), 0.0);
  EXPECT_NEAR(smoothstep_c1(0.05, 0.02, 0.08), 0.5, 1e-15);
  EXPECT_EQ(smoothstep_c1(0.08, 0.02, 0.08), 1.0);
  EXPECT_EQ(smoothstep_c1(1.0, 0.02, 0.08), 1.0);
  constexpr double h = 1e-8;
  EXPECT_LT(smoothstep_c1(0.02 + h, 0.02, 0.08) / h, 1e-5);
  EXPECT_LT((1.0 - smoothstep_c1(0.08 - h, 0.02, 0.08)) / h, 1e-5);
  EXPECT_THROW(smoothstep_c1(std::numeric_limits<double>::quiet_NaN(), 0.0, 1.0),
               std::invalid_argument);
  EXPECT_THROW(smoothstep_c1(0.0, -1.0, 1.0), std::invalid_argument);
  EXPECT_THROW(smoothstep_c1(0.0, 1.0, 1.0), std::invalid_argument);
  EXPECT_THROW(smoothstep_c1(0.0, 0.0, std::numeric_limits<double>::infinity()),
               std::invalid_argument);
}

TEST(SmoothGate, InclusiveLookaheadAndConfidence)
{
  SmoothGateConfig cfg;
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21);
  usv_mpc::Vector6d state = usv_mpc::Vector6d::Zero();
  ref(5, 5) = 0.005;  // Speed floor gives curvature 0.05.
  ref(5, 6) = 1.0;
  EXPECT_EQ(compute_smooth_gate_weight(state, ref, 0.08, cfg), 1.0);
  cfg.enabled = true;
  EXPECT_NEAR(compute_smooth_gate_weight(state, ref, 0.08, cfg), 0.25, 1e-15);
  cfg.near_stages = 4;
  EXPECT_EQ(compute_smooth_gate_weight(state, ref, 0.08, cfg), 0.0);
  cfg.near_stages = 500;
  ref(5, 20) = 1.0;
  EXPECT_EQ(compute_smooth_gate_weight(state, ref, 0.04, cfg), 1.0);
  cfg.gp_min_scale = 0.2;
  EXPECT_NEAR(compute_smooth_gate_weight(state, ref, 0.2, cfg), 0.2, 1e-15);
  cfg.gp_min_scale = 1.1;
  EXPECT_THROW(compute_smooth_gate_weight(state, ref, 0.04, cfg), std::invalid_argument);
}

TEST(SmoothGate, ReflectedStateReferenceAndWrappedHeading)
{
  SmoothGateConfig cfg;
  cfg.enabled = true;
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21);
  ref.row(2).setConstant(-3.13);
  ref.row(3).setConstant(0.6);
  ref.row(5).setConstant(0.024);
  usv_mpc::Vector6d state;
  state << 0.03, -0.02, 3.11, 0.7, 0.06, -0.3;
  const double weight = compute_smooth_gate_weight(state, ref, 0.07, cfg);
  EXPECT_GT(weight, 0.0);
  EXPECT_LT(weight, 1.0);
  for (int row : {1, 2, 4, 5}) {
    state(row) = -state(row);
    ref.row(row) *= -1.0;
  }
  EXPECT_EQ(compute_smooth_gate_weight(state, ref, 0.07, cfg), weight);
}

TEST(SmoothGate, ZeroAndOracleHaveNoPosteriorUncertainty)
{
  const auto model = p1_gp::GpResidualModel::zero_fallback();
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21), x, u;
  p1_gp_snap::StageResidualEvalResult result;
  p1_gp_snap::OracleHydroSpec oracle;
  oracle.enabled = true;
  for (const auto * spec : {static_cast<const p1_gp_snap::OracleHydroSpec *>(nullptr),
                            static_cast<const p1_gp_snap::OracleHydroSpec *>(&oracle)}) {
    p1_gp_snap::build_gp_rollout_guess(
      usv_mpc::Vector6d::Zero(), ref, Eigen::Vector2d::Zero(), {}, 0.2, -25.0, 25.0, 80.0,
      model, true, nullptr, nullptr, 0, x, u, spec, &result);
    EXPECT_EQ(result.stage0_std_rms, 0.0);
  }
}

// Test-only bridge for driving the same compiled production code from pytest.
int parity(const char * snapshot)
{
  using Json = nlohmann::json;
  const auto model = p1_gp::GpResidualModel::from_json_file(snapshot);
  p1_gp::GpPredictOptions options;
  options.symmetrize_z2 = true;
  options.smooth_ood = true;
  SmoothGateConfig cfg;
  cfg.enabled = true;
  SmoothGateConfig confidence_config = cfg;
  confidence_config.gp_std_lo = 0.0;
  confidence_config.gp_std_hi = 0.04;
  Json input;
  std::cin >> input;
  Json output = Json::array();
  for (const auto & row : input) {
    const auto state = row.at("state").get<std::array<double, 6>>();
    const auto held = row.at("held").get<std::array<double, 2>>();
    const Eigen::Map<const usv_mpc::Vector6d> x0(state.data());
    const Eigen::Map<const Eigen::Vector2d> anchor(held.data());
    Eigen::MatrixXd ref(6, 21), x, u;
    for (int j = 0; j < 6; ++j) {
      for (int k = 0; k <= 20; ++k) {
        ref(j, k) = row.at("ref").at(j).at(k).get<double>();
      }
    }
    const Eigen::MatrixXd prev_x = x0.replicate(1, 21);
    const Eigen::MatrixXd prev_u = anchor.replicate(1, 20);
    p1_gp_snap::StageResidualEvalResult result;
    p1_gp_snap::build_gp_rollout_guess(
      x0, ref, anchor, {}, 0.2, -25.0, 25.0, 80.0, model, true,
      &prev_x, &prev_u, 1, x, u, nullptr, &result, options);
    const auto pred = model.predict({x0(3), x0(4), x0(5), anchor(0), anchor(1)}, options);
    output.push_back({
      {"stage0_std_rms", result.stage0_std_rms}, {"latent_std", pred.latent_std},
      {"gate", compute_smooth_gate_weight(x0, ref, result.stage0_std_rms, cfg)},
      {"geometry_gate", compute_smooth_gate_weight(x0, ref, 0.0, cfg)},
      {"confidence_gate", compute_smooth_gate_weight(x0, ref, result.stage0_std_rms, confidence_config)},
    });
  }
  std::cout << output.dump() << '\n';
  return 0;
}
}  // namespace

int main(int argc, char ** argv)
{
  if (argc == 3 && std::string_view(argv[1]) == "--parity") {
    return parity(argv[2]);
  }
  testing::InitGoogleTest(&argc, argv);
  return RUN_ALL_TESTS();
}
