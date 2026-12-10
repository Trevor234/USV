// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <gtest/gtest.h>

#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <limits>
#include <stdexcept>
#include <string>

#include <openssl/evp.h>
#include <nlohmann/json.hpp>

#include "p1_gp_snapshot.hpp"

namespace
{

class TestBinaryHasher
{
public:
  TestBinaryHasher() : ctx_(EVP_MD_CTX_new()) { EVP_DigestInit_ex(ctx_, EVP_sha256(), nullptr); }
  ~TestBinaryHasher() { EVP_MD_CTX_free(ctx_); }

  void str0(const std::string & s)
  {
    if (!s.empty()) EVP_DigestUpdate(ctx_, s.data(), s.size());
    const char nul = '\0';
    EVP_DigestUpdate(ctx_, &nul, 1);
  }
  void u32(std::uint32_t v)
  {
    const unsigned char b[4] = {
        static_cast<unsigned char>(v & 0xFFu),
        static_cast<unsigned char>((v >> 8) & 0xFFu),
        static_cast<unsigned char>((v >> 16) & 0xFFu),
        static_cast<unsigned char>((v >> 24) & 0xFFu),
    };
    EVP_DigestUpdate(ctx_, b, 4);
  }
  void f64(double val)
  {
    const double clean = (val == 0.0) ? 0.0 : val;
    std::uint64_t bits = 0;
    std::memcpy(&bits, &clean, 8);
    unsigned char b[8];
    for (int i = 0; i < 8; ++i) b[i] = static_cast<unsigned char>((bits >> (8 * i)) & 0xFFu);
    EVP_DigestUpdate(ctx_, b, 8);
  }
  std::string finalize()
  {
    unsigned char hash[EVP_MAX_MD_SIZE];
    unsigned int hash_len = 0;
    EVP_DigestFinal_ex(ctx_, hash, &hash_len);
    static constexpr char kHex[] = "0123456789abcdef";
    std::string out(hash_len * 2, '0');
    for (unsigned int i = 0; i < hash_len; ++i)
    {
      out[2 * i] = kHex[(hash[i] >> 4) & 0x0F];
      out[2 * i + 1] = kHex[hash[i] & 0x0F];
    }
    return out;
  }

private:
  EVP_MD_CTX * ctx_{nullptr};
};

nlohmann::json make_signed_snapshot(
    const std::string & id,
    const std::string & nom_sha,
    double am0)
{
  const nlohmann::json zm = {{-0.5, 0.0, 0.0, -0.5, -0.5}, {0.5, 0.1, -0.1, 0.5, 0.5}};
  const nlohmann::json ls = {1.2, 1.5, 1.0, 2.0, 2.0};
  const nlohmann::json am = {am0, -0.01};
  const nlohmann::json lm = {{2.0, 0.0}, {-0.5, 2.1}};
  const nlohmann::json lb = {{0.8, 0.0}, {-0.2, 0.85}};
  nlohmann::json ch = {
      {"output_name", "delta_u_residual"},
      {"output_unit", "m/s"},
      {"M", 2},
      {"signal_std", 0.5},
      {"lengthscales", ls},
      {"noise_std", 0.05},
      {"y_std_scale", 0.04},
      {"elbo", 10.0},
      {"Z_m_std", zm},
      {"alpha_mu_phys", am},
      {"L_m_inv", lm},
      {"L_B_inv", lb},
  };
  nlohmann::json ch2 = ch;
  ch2["output_name"] = "delta_v_residual";
  nlohmann::json ch3 = ch;
  ch3["output_name"] = "delta_r_residual";
  ch3["output_unit"] = "rad/s";

  const nlohmann::json xm = {0.6, 0.0, 0.0, 6.0, 6.0};
  const nlohmann::json xs = {0.25, 0.1, 0.1, 3.0, 3.0};
  const nlohmann::json fmin = {-0.5, -0.5, -0.5, -10.0, -10.0};
  const nlohmann::json fmax = {1.5, 0.5, 0.5, 20.0, 20.0};
  const nlohmann::json clips = {{-0.35, 0.35}, {-0.35, 0.35}, {-0.35, 0.35}};

  nlohmann::json body = {
      {"schema", p1_gp::kExpectedSnapshotSchema},
      {"snapshot_id", id},
      {"nominal_model_hash", nom_sha},
      {"codegen_layout_version", p1_gp::kExpectedCodegenLayout},
      {"dt_s", 0.2},
      {"rk4_substeps", 4},
      {"input_dim", 5},
      {"output_dim", 3},
      {"feature_names", {"u", "v", "r", "T_L_executed", "T_R_executed"}},
      {"feature_units", {"m/s", "m/s", "rad/s", "N", "N"}},
      {"output_names", {"delta_u_residual", "delta_v_residual", "delta_r_residual"}},
      {"output_units", {"m/s", "m/s", "rad/s"}},
      {"inducing_points_count", {2, 2, 2}},
      {"x_mean", xm},
      {"x_std", xs},
      {"envelope", {
          {"feature_min", fmin},
          {"feature_max", fmax},
          {"feature_q01", fmin},
          {"feature_q99", fmax},
          {"ood_max_nearest_std_dist", 4.5},
      }},
      {"residual_clip_bounds", clips},
      {"channels", {ch, ch2, ch3}},
      {"offline_metrics", nlohmann::json::object()},
  };
  TestBinaryHasher h;
  h.str0(p1_gp::kExpectedSnapshotSchema);
  h.str0(id);
  h.str0(nom_sha);
  h.str0(p1_gp::kExpectedCodegenLayout);
  h.u32(5);
  h.u32(3);
  h.u32(4);
  h.f64(0.2);
  for (const auto & v : xm) h.f64(v.get<double>());
  for (const auto & v : xs) h.f64(v.get<double>());
  for (const auto & v : fmin) h.f64(v.get<double>());
  for (const auto & v : fmax) h.f64(v.get<double>());
  h.f64(4.5);
  for (const auto & row : clips)
  {
    h.f64(row[0].get<double>());
    h.f64(row[1].get<double>());
  }
  for (int c = 0; c < 3; ++c)
  {
    h.u32(2);
    h.f64(0.5);
    h.f64(0.05);
    h.f64(0.04);
    for (const auto & v : ls) h.f64(v.get<double>());
    for (const auto & pt : zm)
      for (const auto & v : pt) h.f64(v.get<double>());
    for (const auto & v : am) h.f64(v.get<double>());
    for (const auto & r : lm)
      for (const auto & v : r) h.f64(v.get<double>());
    for (const auto & r : lb)
      for (const auto & v : r) h.f64(v.get<double>());
  }
  body["snapshot_sha256"] = h.finalize();
  return body;
}

std::string write_signed_snapshot_file(
    const std::string & path, const std::string & id, const std::string & nom_sha, double am0)
{
  const auto body = make_signed_snapshot(id, nom_sha, am0);
  std::ofstream ofs(path);
  ofs << body.dump();
  return body.at("snapshot_sha256").get<std::string>();
}

usv_mpc::HydroParams contract_hydro()
{
  usv_mpc::HydroParams h;
  h.mass = 14.2;
  h.Iz = 2.13;
  h.xg = 0.12;
  h.d_thruster = 0.25;
  h.Xu_dot = -2.0;
  h.Yv_dot = -8.0;
  h.Yr_dot = -0.1817725;
  h.Nv_dot = -0.1817725;
  h.Nr_dot = -3.41;
  h.Xu = -2.272063;
  h.Yv = -2.629019;
  h.Yr = 0.0;
  h.Nv = 0.0;
  h.Nr = -3.105;
  h.Xuu = -11.571784;
  h.Yvv = -0.05;
  h.Yrr = 0.0;
  h.Nvv = 0.0;
  h.Nrr = -0.71;
  return h;
}

TEST(GpSnapshotTest, NominalHydroShaMatchesDatasetBuilder)
{
  const std::string sha = p1_gp_snap::canonical_nominal_hydro_sha256(contract_hydro(), 0.2, 4);
  EXPECT_EQ(sha, "d35a427ae62e643940e04d055e6a1e9f21dbb6d8dace0fe13cd5ffbf366da84c");
}

TEST(GpSnapshotTest, FiniteScheduleSwitchZeroGp1Gp2Zero)
{
  const std::string nom_sha = p1_gp_snap::canonical_nominal_hydro_sha256(contract_hydro(), 0.2, 4);
  const std::string gp1_path = "/tmp/test_p1_gp1.json";
  const std::string gp2_path = "/tmp/test_p1_gp2.json";
  const std::string sched_path = "/tmp/test_p1_gp_schedule.json";
  const std::string sha1 = write_signed_snapshot_file(gp1_path, "gp_1", nom_sha, 0.05);
  const std::string sha2 = write_signed_snapshot_file(gp2_path, "gp_2", nom_sha, -0.04);

  {
    std::ofstream ofs(sched_path);
    ofs << R"JSON({
      "schema": "scheme-a-gp-schedule-v1",
      "entries": [
        {"generation": 1, "first_target_tick": 1, "last_target_tick": 10, "kind": "zero"},
        {"generation": 2, "first_target_tick": 11, "last_target_tick": 20, "kind": "file", "path": ")JSON"
        << gp1_path << R"JSON(", "sha256": ")JSON" << sha1 << R"JSON("},
        {"generation": 3, "first_target_tick": 21, "last_target_tick": 30, "kind": "file", "path": ")JSON"
        << gp2_path << R"JSON(", "sha256": ")JSON" << sha2 << R"JSON("},
        {"generation": 4, "first_target_tick": 31, "last_target_tick": null, "kind": "zero"}
      ]
    })JSON";
  }

  const auto reg = p1_gp_snap::GpSnapshotRegistry::create_from_schedule_json(sched_path, "", nom_sha);
  EXPECT_EQ(reg.size(), 4u);

  const auto s1 = reg.resolve(5);
  ASSERT_TRUE(bool(s1));
  EXPECT_EQ(s1.generation, 1u);
  EXPECT_TRUE(s1.entry->is_zero);

  const auto s2 = reg.resolve(15);
  ASSERT_TRUE(bool(s2));
  EXPECT_EQ(s2.generation, 2u);
  EXPECT_EQ(s2.entry->model.snapshot_sha256(), sha1);

  const auto s3 = reg.resolve(25);
  ASSERT_TRUE(bool(s3));
  EXPECT_EQ(s3.generation, 3u);
  EXPECT_EQ(s3.entry->model.snapshot_sha256(), sha2);

  // Returning to zero yields sequential generation 4 (distinct from generation 1).
  const auto s4 = reg.resolve(35);
  ASSERT_TRUE(bool(s4));
  EXPECT_EQ(s4.generation, 4u);
  EXPECT_TRUE(s4.entry->is_zero);
  EXPECT_EQ(s4.entry->model.snapshot_sha256(), s1.entry->model.snapshot_sha256());

  Eigen::MatrixXd x(6, 21), u(2, 20);
  x.setZero();
  x.row(3).setConstant(0.6);
  u.setConstant(6.0);
  const auto eval_zero = p1_gp_snap::evaluate_gp_horizon(s1.entry->model, x, u);
  for (double v : eval_zero.residuals) EXPECT_DOUBLE_EQ(v, 0.0);

  const auto eval_gp = p1_gp_snap::evaluate_gp_horizon(s2.entry->model, x, u);
  EXPECT_GT(std::abs(eval_gp.residuals[0]), 1e-6);
  EXPECT_DOUBLE_EQ(eval_gp.residuals[60], 0.0);
  EXPECT_DOUBLE_EQ(eval_gp.residuals[61], 0.0);
  EXPECT_DOUBLE_EQ(eval_gp.residuals[62], 0.0);
  EXPECT_EQ(eval_gp.digest, p1_gp_snap::compute_stage_residuals_digest(eval_gp.residuals));
}

TEST(GpSnapshotTest, RolloutCollectsTheSameResidualsAsStandaloneEvaluation)
{
  const auto hydro = contract_hydro();
  const auto nom_sha = p1_gp_snap::canonical_nominal_hydro_sha256(hydro, 0.2, 4);
  const auto gp = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot("single_pass", nom_sha, 0.05).dump(), nom_sha);
  const auto zero = p1_gp::GpResidualModel::zero_fallback(nom_sha);
  usv_mpc::Vector6d x0 = usv_mpc::Vector6d::Zero();
  x0(3) = 0.6;
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21);
  ref.row(3).setConstant(0.6);
  const Eigen::Vector2d anchor = Eigen::Vector2d::Constant(6.0);
  const Eigen::MatrixXd prev_x = x0.replicate(1, 21);
  Eigen::MatrixXd prev_u = Eigen::MatrixXd::Constant(2, 20, 24.0);
  prev_u.leftCols(4).setConstant(6.0);

  p1_gp_snap::StageResidualEvalResult single_pass;
  const auto compare = [&](const p1_gp::GpResidualModel & model, int shift, bool fallback,
      const p1_gp_snap::OracleHydroSpec * oracle, p1_gp::GpPredictOptions options = {}) {
    Eigen::MatrixXd x, u, single_x, single_u;
    p1_gp_snap::build_gp_rollout_guess(
        x0, ref, anchor, hydro, 0.2, -25.0, 25.0, 80.0, model, fallback,
        &prev_x, &prev_u, shift, x, u, oracle, nullptr, options);
    const auto eval = p1_gp_snap::evaluate_gp_horizon(model, x, u, fallback, oracle, options);
    p1_gp_snap::build_gp_rollout_guess(
        x0, ref, anchor, hydro, 0.2, -25.0, 25.0, 80.0, model, fallback,
        &prev_x, &prev_u, shift, single_x, single_u, oracle, &single_pass, options);
    EXPECT_LE((single_x - x).cwiseAbs().maxCoeff(), 1e-15);
    EXPECT_LE((single_u - u).cwiseAbs().maxCoeff(), 1e-15);
    for (std::size_t i = 0; i < eval.residuals.size(); ++i)
    {
      EXPECT_NEAR(single_pass.residuals[i], eval.residuals[i], 1e-15) << i;
    }
    EXPECT_EQ(single_pass.digest, eval.digest);
    EXPECT_EQ(single_pass.ood_detected, eval.ood_detected);
    EXPECT_EQ(single_pass.ood_stage_count, eval.ood_stage_count);
  };

  compare(gp, 0, true, nullptr);
  EXPECT_GT(std::abs(single_pass.residuals[0]), 0.0);
  compare(gp, 1, true, nullptr);
  EXPECT_GT(single_pass.ood_stage_count, 0u);
  compare(gp, 1, false, nullptr);
  EXPECT_GT(single_pass.ood_stage_count, 0u);
  p1_gp::GpPredictOptions options;
  options.symmetrize_z2 = true;
  options.smooth_ood = true;
  options.smooth_ood_inner_ratio = 0.6;
  compare(gp, 1, true, nullptr, options);
  EXPECT_NE(single_pass.digest, p1_gp_snap::compute_stage_residuals_digest({}));
  EXPECT_GT(single_pass.ood_stage_count, 0u);
  EXPECT_DOUBLE_EQ(single_pass.residuals[1], 0.0);  // Odd channel on the mirror plane.
  EXPECT_DOUBLE_EQ(single_pass.residuals[2], 0.0);
  compare(zero, 0, true, nullptr);
  EXPECT_EQ(single_pass.ood_stage_count, 0u);
  EXPECT_DOUBLE_EQ(single_pass.residuals[0], 0.0);

  p1_gp_snap::OracleHydroSpec oracle{true, hydro, hydro, 0.2, 4};
  oracle.actual.mass *= 1.2;
  compare(zero, 1, true, &oracle);
  EXPECT_GT(std::abs(single_pass.residuals[0]), 0.0);
  oracle.rk4_substeps = 2;
  compare(zero, 1, true, &oracle);
}

TEST(GpSnapshotTest, ZeroFallbackStillRollsOutHeadingRotatedDob)
{
  const auto hydro = contract_hydro();
  const auto model = p1_gp::GpResidualModel::zero_fallback(
      p1_gp_snap::canonical_nominal_hydro_sha256(hydro));
  p1_dob::WorldFrameDobConfig config;
  config.enabled = true;
  config.pole_force = config.pole_moment = 0.1;
  config.max_force_n = config.max_innov_force_n = 60.0;
  p1_dob::WorldFrameDob dob(hydro, config);
  usv_mpc::Vector6d x0;
  x0 << 0.0, 0.0, 0.3, 0.4, 0.0, 0.2;
  const Eigen::Vector2d anchor(5.0, 8.0);
  const usv_mpc::USVDynamicModel nominal(0.2, 4, hydro);
  auto disturbed = nominal.forward(x0, anchor);
  disturbed[3] += 0.6;
  ASSERT_TRUE(dob.update(x0, anchor, disturbed, Eigen::Vector3d::Zero(), 0.2));

  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21), x, u;
  ref.row(2).setLinSpaced(0.3, 2.7);
  ref.row(3).setConstant(0.6);
  ref.row(5).setConstant(0.6);
  p1_gp_snap::StageResidualEvalResult rollout;
  p1_gp_snap::build_gp_rollout_guess(
      x0, ref, anchor, hydro, 0.2, -25.0, 25.0, 80.0, model, true,
      nullptr, nullptr, 0, x, u, nullptr, &rollout, {}, &dob);
  const auto direct = p1_gp_snap::evaluate_gp_horizon(model, x, u, true, nullptr, {}, &dob);
  EXPECT_EQ(rollout.residuals, direct.residuals);
  EXPECT_EQ(rollout.digest, direct.digest);
  EXPECT_EQ(rollout.ood_stage_count, 0u);
  EXPECT_DOUBLE_EQ(rollout.residuals[0], 0.35);
  EXPECT_EQ((std::array<double, 3>{rollout.residuals[60], rollout.residuals[61], rollout.residuals[62]}),
            (std::array<double, 3>{0.0, 0.0, 0.0}));
  for (int k = 0; k < 20; ++k)
  {
    const auto step = nominal.forward(x.col(k), u.col(k));
    const auto expected = dob.stage_velocity_residual(x(2, k), 0.2);
    for (int c = 0; c < 3; ++c)
    {
      const double clipped = std::clamp(expected[c], -0.35, 0.35);
      EXPECT_NEAR(x(3 + c, k + 1), step[3 + c] + clipped, 1e-14);
    }
  }
  EXPECT_GT(std::abs(rollout.residuals[58]), 1e-3);
}

TEST(GpSnapshotTest, ScalesGpAndOracleBeforeDobClippingAndRollout)
{
  const auto hydro = contract_hydro();
  const auto nom_sha = p1_gp_snap::canonical_nominal_hydro_sha256(hydro);
  const auto model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot("scaled", nom_sha, 0.22).dump(), nom_sha);
  const auto dob = p1_dob::WorldFrameDob::from_wrench_estimate(hydro, {20.0, 0.0, 0.1});
  p1_gp_snap::OracleHydroSpec oracle{true, hydro, hydro, 0.2, 4};
  oracle.actual.mass *= 0.8;
  const usv_mpc::USVDynamicModel nominal(0.2, 4, hydro);
  const usv_mpc::USVDynamicModel actual(0.2, 4, oracle.actual);
  const Eigen::Vector2d anchor(6.0, 6.0);
  usv_mpc::Vector6d x0 = usv_mpc::Vector6d::Zero();
  x0[3] = 0.6;
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21);
  ref.row(3).setConstant(0.6);
  Eigen::MatrixXd x, u;
  p1_gp_snap::StageResidualEvalResult rollout;
  const auto build = [&](const p1_gp_snap::OracleHydroSpec * source,
      const p1_dob::WorldFrameDob * observer, double scale) {
    p1_gp_snap::build_gp_rollout_guess(x0, ref, anchor, hydro, 0.2, -25.0, 25.0, 80.0,
      model, true, nullptr, nullptr, 0, x, u, source, &rollout, {}, observer, scale);
  };
  for (const auto * source : {static_cast<const p1_gp_snap::OracleHydroSpec *>(nullptr),
      static_cast<const p1_gp_snap::OracleHydroSpec *>(&oracle)})
  {
    constexpr double scale = 0.25;
    build(source, &dob, scale);
    const auto direct = p1_gp_snap::evaluate_gp_horizon(model, x, u, true, source, {}, &dob, scale);
    EXPECT_EQ(direct.digest, rollout.digest);
    for (int k = 0; k < p1_gp_snap::kHorizonSteps; ++k)
    {
      const auto xk = x.col(k);
      const auto uk = u.col(k);
      const auto next_nominal = nominal.forward(xk, uk);
      Eigen::Vector3d raw;
      if (source != nullptr) {
        raw = actual.forward(xk, uk).tail<3>() - next_nominal.tail<3>();
      } else {
        const auto pred = model.predict({xk[3], xk[4], xk[5], uk[0], uk[1]});
        raw = Eigen::Map<const Eigen::Vector3d>(pred.mean.data());
      }
      const auto disturbance = dob.stage_velocity_residual(xk[2], 0.2);
      for (int c = 0; c < 3; ++c)
      {
        const double expected = std::clamp(scale * raw[c] + disturbance[c], -0.35, 0.35);
        EXPECT_NEAR(rollout.residuals[3 * k + c], expected, 1e-14);
        EXPECT_NEAR(x(3 + c, k + 1), next_nominal[3 + c] + expected, 1e-14);
      }
    }
  }
  build(&oracle, nullptr, 0.0);
  EXPECT_EQ((x.col(1) - nominal.forward(x0, u.col(0))).norm(), 0.0);
  EXPECT_EQ(rollout.residuals, (std::array<double, p1_gp_snap::kStageResidualFloats>{}));
  for (double invalid : {-0.01, 1.01, std::numeric_limits<double>::infinity(),
      std::numeric_limits<double>::quiet_NaN()})
  {
    EXPECT_THROW(build(nullptr, &dob, invalid), std::invalid_argument);
    EXPECT_THROW(p1_gp_snap::evaluate_gp_horizon(model, x, u, true, nullptr, {}, &dob, invalid),
      std::invalid_argument);
  }
}

TEST(GpSnapshotTest, FrozenDobBasisMatchesRolloutExactlyOnIdenticalTrajectory)
{
  const auto hydro = contract_hydro();
  const auto nom_sha = p1_gp_snap::canonical_nominal_hydro_sha256(hydro);
  const auto model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot("same_basis", nom_sha, 0.22).dump(), nom_sha);
  const Eigen::Vector3d wrench(100.0, -2.0, 0.1);
  const auto regulator_dob = p1_dob::WorldFrameDob::from_wrench_estimate(hydro, wrench);
  const auto worker_dob = p1_dob::WorldFrameDob::from_wrench_estimate(
      hydro, {regulator_dob.force_world()[0], regulator_dob.force_world()[1], regulator_dob.moment_r()});
  constexpr double beta = 0.25;
  constexpr double decay = 0.9;
  usv_mpc::Vector6d x0 = usv_mpc::Vector6d::Zero();
  x0[3] = 0.6;
  Eigen::MatrixXd ref = Eigen::MatrixXd::Zero(6, 21);
  ref.row(3).setConstant(0.6);
  Eigen::MatrixXd x, u;
  p1_gp_snap::StageResidualEvalResult rollout;
  p1_gp_snap::build_gp_rollout_guess(
      x0, ref, {6.0, 6.0}, hydro, 0.2, -25.0, 25.0, 80.0,
      model, true, nullptr, nullptr, 0, x, u, nullptr, &rollout, {}, &regulator_dob, beta, decay);
  const auto same_basis = p1_gp_snap::evaluate_gp_horizon(
      model, x, u, true, nullptr, {}, &worker_dob, beta, decay);
  EXPECT_EQ(same_basis.residuals, rollout.residuals);
  EXPECT_EQ(same_basis.digest, rollout.digest);
  EXPECT_EQ(rollout.residuals[0], model.clip_bounds()[0][1]);
  const auto no_decay = p1_gp_snap::evaluate_gp_horizon(
      model, x, u, true, nullptr, {}, &worker_dob, beta, 1.0);
  EXPECT_NE(no_decay.residuals, rollout.residuals);
}

TEST(GpSnapshotTest, RejectsMismatchedNominalHashExpectedShaAndOverlap)
{
  const std::string nom_sha = p1_gp_snap::canonical_nominal_hydro_sha256(contract_hydro(), 0.2, 4);
  const std::string gp_path = "/tmp/test_p1_gp_bad.json";
  const std::string sha = write_signed_snapshot_file(gp_path, "gp_bad", nom_sha, 0.03);
  (void)sha;

  EXPECT_THROW(
      p1_gp_snap::GpSnapshotRegistry::create_single_file(gp_path, "", std::string(64, 'a')),
      std::runtime_error);
  EXPECT_THROW(
      p1_gp_snap::GpSnapshotRegistry::create_single_file(gp_path, std::string(64, 'b'), nom_sha),
      std::runtime_error);

  const std::string bad_sched = "/tmp/test_p1_gp_overlap.json";
  {
    std::ofstream ofs(bad_sched);
    ofs << R"JSON({
      "schema": "scheme-a-gp-schedule-v1",
      "entries": [
        {"generation": 1, "first_target_tick": 1, "last_target_tick": 12, "kind": "zero"},
        {"generation": 2, "first_target_tick": 10, "last_target_tick": null, "kind": "zero"}
      ]
    })JSON";
  }
  EXPECT_THROW(
      p1_gp_snap::GpSnapshotRegistry::create_from_schedule_json(bad_sched, "", nom_sha),
      std::runtime_error);
}

}  // namespace
