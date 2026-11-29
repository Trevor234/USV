// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <cmath>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>

#include <nlohmann/json.hpp>

#include "p1_gp_snapshot.hpp"
#include "p1_horizon_policy.hpp"
#include "usv_nmpc/model_constants.hpp"

namespace
{
using nlohmann::json;

std::string write_temp_json(const std::string & name, const json & doc)
{
  const auto path = std::filesystem::temp_directory_path() / name;
  std::ofstream ofs(path, std::ios::binary);
  ofs << doc.dump();
  ofs.close();
  return path.string();
}

json make_linear_equivariant_snapshot_json()
{
  const int obs_dim = p1_horizon::kObsV3Dim;
  const int act_dim = 4;
  std::vector<double> zeros_obs(obs_dim, 0.0);
  std::vector<double> ones_obs(obs_dim, 1.0);
  std::vector<double> se2_mask(obs_dim, 1.0);
  se2_mask[3] = 0.0;
  se2_mask[4] = 0.0;

  std::vector<std::vector<double>> perm(obs_dim, std::vector<double>(obs_dim, 0.0));
  for (int i = 0; i < obs_dim; ++i) perm[i][i] = 1.0;
  for (int idx : {1, 2, 5, 8, 49, 50, 52, 53, 54, 55}) perm[idx][idx] = -1.0;
  for (int k = 0; k < 8; ++k)
  {
    perm[9 + 4 * k + 1][9 + 4 * k + 1] = -1.0;
    perm[9 + 4 * k + 2][9 + 4 * k + 2] = -1.0;
  }
  perm[41][41] = 0.0;
  perm[42][42] = 0.0;
  perm[41][42] = 1.0;
  perm[42][41] = 1.0;

  // 2-layer tanh MLP with intentional asymmetric bias so Z2 averaging is exercised.
  const int hid = 8;
  std::vector<std::vector<double>> w0(hid, std::vector<double>(obs_dim, 0.0));
  for (int h = 0; h < hid; ++h)
  {
    w0[h][0] = 0.05 * (h + 1);
    w0[h][1] = 0.15;
    w0[h][49] = -0.10;
  }
  std::vector<double> b0(hid, 0.02);
  b0[1] = -0.05;

  std::vector<std::vector<double>> w1(act_dim, std::vector<double>(hid, 0.12));
  w1[3][0] = 0.25;
  std::vector<double> b1 = {0.30, -0.20, 0.15, 0.10};

  return json{
      {"schema_version", "p1-horizon-policy-v2"},
      {"obs_contract_version", "ppo-obs-v3"},
      {"obs_dim", obs_dim},
      {"action_dim", act_dim},
      {"clip_obs", 10.0},
      {"epsilon", 1e-8},
      {"obs_mean", zeros_obs},
      {"obs_var", ones_obs},
      {"se2_mask", se2_mask},
      {"z2_perm_mat", perm},
      {"action_parity", {-1.0, -1.0, -1.0, 1.0}},
      {"activation", "tanh"},
      {"action_mapping", {
          {"mode", "d12_residual_4d"},
          {"d12_k_crab", 0.05},
          {"d12_k_kappa", 0.50},
          {"d12_psi_max_rad", 0.25},
          {"d12_rho_eso", 0.98},
          {"d12_lead_s", 0.20},
          {"frozen_lead_s", 0.26},
          {"delta_psi_rad_scale", 0.20},
          {"max_delta_psi_rad", 0.35},
          {"delta_n_m_scale", 0.25},
          {"max_delta_n_m", 0.25},
          {"dn_decay", 0.98},
          {"delta_r_radps_scale", 0.25},
          {"max_delta_r_radps", 0.25},
          {"delta_lead_s_scale", 0.08},
          {"min_lead_s", 0.14},
          {"max_lead_s", 0.34},
      }},
      {"actor_layers", {
          {{"weight", w0}, {"bias", b0}},
          {{"weight", w1}, {"bias", b1}},
      }},
  };
}

TEST(HorizonPolicy, ValidatesSchemaAndSha256)
{
  const auto path = write_temp_json("test_horizon_policy_valid.json", make_linear_equivariant_snapshot_json());
  const auto snap = p1_horizon::HorizonPolicySnapshot::from_json_file(path);
  EXPECT_EQ(snap.obs_dim(), 56);
  EXPECT_EQ(snap.action_dim(), 4);
  EXPECT_EQ(snap.mode(), "d12_residual_4d");
  EXPECT_EQ(snap.sha256().size(), 64u);

  const auto snap_verified = p1_horizon::HorizonPolicySnapshot::from_json_file(path, snap.sha256());
  EXPECT_EQ(snap_verified.sha256(), snap.sha256());

  EXPECT_THROW(
      p1_horizon::HorizonPolicySnapshot::from_json_file(path, std::string(64, '0')),
      std::runtime_error);

  auto bad = make_linear_equivariant_snapshot_json();
  bad["obs_contract_version"] = "ppo-obs-v2";
  const auto bad_path = write_temp_json("test_horizon_policy_bad.json", bad);
  EXPECT_THROW(p1_horizon::HorizonPolicySnapshot::from_json_file(bad_path), std::runtime_error);
}

TEST(HorizonPolicy, EnforcesExactSE2AndZ2Symmetry)
{
  const auto path = write_temp_json("test_horizon_policy_sym.json", make_linear_equivariant_snapshot_json());
  const auto snap = p1_horizon::HorizonPolicySnapshot::from_json_file(path);

  usv_mpc::ReferenceInput ref_in;
  for (int i = 0; i < 60; ++i)
  {
    const double s = 0.25 * i;
    const double yaw = 0.15 * std::sin(0.08 * s);
    ref_in.path.push_back({s, 0.3 * std::sin(0.1 * s), yaw});
    ref_in.profile.push_back({0.6, 0.0, 0.04 * std::cos(0.1 * s), i * 0.4});
  }
  const auto cache = p1_horizon::ReferenceCache::build(ref_in);

  usv_mpc::Vector6d state;
  state << 1.2, -0.15, 0.22, 0.58, -0.07, 0.11;
  const int prog = p1_horizon::advance_progress(cache, state[0], state[1], 0);
  EXPECT_GT(prog, 0);

  p1_horizon::TrustDiagnostics diag;
  diag.force_world << 1.8, -0.9;
  diag.moment_r = 0.12;
  diag.beta_gp = 0.7;
  diag.score = 0.25;
  diag.last_r0 = 0.4;
  diag.last_r1 = 0.1;
  diag.last_d2 = 0.3;
  diag.last_eps0 << 0.01, -0.02, 0.015;

  const Eigen::Vector2d prev_u(3.2, 4.1);
  const Eigen::Vector3d gp_res(0.01, -0.015, 0.008);
  const auto obs = p1_horizon::compose_observation_v3(state, cache, prog, prev_u, diag, gp_res);
  const auto act = snap.predict_raw_action(obs);

  // Exact SE(2) invariance: perturbing global heading channels obs[3..4] has zero effect.
  auto obs_rot = obs;
  obs_rot[3] = 0.99;
  obs_rot[4] = -0.14;
  const auto act_rot = snap.predict_raw_action(obs_rot);
  EXPECT_EQ((act - act_rot).cwiseAbs().maxCoeff(), 0.0);

  // Exact Z2 equivariance across port-starboard reflection.
  usv_mpc::ReferenceInput ref_m;
  for (std::size_t i = 0; i < ref_in.path.size(); ++i)
  {
    ref_m.path.push_back({ref_in.path[i][0], -ref_in.path[i][1], -ref_in.path[i][2]});
    ref_m.profile.push_back({ref_in.profile[i][0], 0.0, -ref_in.profile[i][2], ref_in.profile[i][3]});
  }
  const auto cache_m = p1_horizon::ReferenceCache::build(ref_m);
  usv_mpc::Vector6d state_m;
  state_m << state[0], -state[1], -state[2], state[3], -state[4], -state[5];
  p1_horizon::TrustDiagnostics diag_m = diag;
  diag_m.force_world[1] = -diag.force_world[1];
  diag_m.moment_r = -diag.moment_r;
  diag_m.last_eps0[1] = -diag.last_eps0[1];
  diag_m.last_eps0[2] = -diag.last_eps0[2];
  const auto obs_m = p1_horizon::compose_observation_v3(
      state_m, cache_m, prog, Eigen::Vector2d(prev_u[1], prev_u[0]), diag_m,
      Eigen::Vector3d(gp_res[0], -gp_res[1], -gp_res[2]));
  const auto act_m = snap.predict_raw_action(obs_m);
  const Eigen::Vector4d parity(-1.0, -1.0, -1.0, 1.0);
  EXPECT_LE((act_m - act.cwiseProduct(parity)).cwiseAbs().maxCoeff(), 1e-12);
}

TEST(HorizonPolicy, EsoDecayMatchesPowAndRejectsOutOfRange)
{
  const p1_gp::GpResidualModel zero_gp{};
  p1_dob::WorldFrameDobConfig dob_cfg;
  dob_cfg.enabled = true;
  const auto dob = p1_dob::WorldFrameDob::from_wrench_estimate(
      usv_mpc::HydroParams{}, {1.5, -0.8, 0.25}, dob_cfg);
  const Eigen::MatrixXd traj_x = Eigen::MatrixXd::Zero(6, p1_gp_snap::kHorizonSteps + 1);
  const Eigen::MatrixXd traj_u = Eigen::MatrixXd::Zero(2, p1_gp_snap::kHorizonSteps);
  const auto eval = p1_gp_snap::evaluate_gp_horizon(
      zero_gp, traj_x, traj_u, true, nullptr, {}, &dob, 1.0, 0.98);
  for (int k = 0; k < p1_gp_snap::kHorizonSteps; ++k)
  {
    const Eigen::Vector3d expected = p1_gp_snap::add_dob_residual(
        zero_gp, Eigen::Vector3d::Zero(), dob, 0.0, usv_nmpc::kDynamicDt, std::pow(0.98, k));
    for (int c = 0; c < 3; ++c)
    {
      EXPECT_NEAR(eval.residuals[static_cast<std::size_t>(3 * k + c)], expected[c], 1e-12);
    }
  }
  EXPECT_THROW(
      p1_gp_snap::evaluate_gp_horizon(zero_gp, traj_x, traj_u, true, nullptr, {}, &dob, 1.0, 0.0),
      std::invalid_argument);
  EXPECT_THROW(
      p1_gp_snap::evaluate_gp_horizon(zero_gp, traj_x, traj_u, true, nullptr, {}, &dob, 1.0, 1.05),
      std::invalid_argument);
}
}  // namespace
