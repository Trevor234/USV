// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
//
// Eigen-based Horizon-Level Physics-Informed Z2-Equivariant PPO runtime (v9 / WP-D1b).
// Evaluates frozen p1-horizon-policy-v2 snapshots over 56-D ppo-obs-v3 inputs,
// performs exact Z2 reflection averaging, and applies bounded horizon reference shaping.
#pragma once

#include <array>
#include <string>
#include <string_view>
#include <vector>

#include <Eigen/Dense>

#include "p1_gp_trust_gate.hpp"
#include "usv_nmpc/model_constants.hpp"
#include "usv_nmpc/p1_input_core.hpp"
#include "usv_nmpc/usv_model_dynamic.hpp"

namespace p1_horizon
{

inline constexpr int kObsV3Dim = 56;
inline constexpr int kLookaheadDim = 8;
inline constexpr std::array<double, kLookaheadDim> kDefaultLookaheadM = {
    0.4, 0.8, 1.4, 2.2, 3.2, 4.4, 5.8, 7.5};
inline constexpr int kProgressWindow = 8;
inline constexpr double kProgressGateM = 1.0;
inline constexpr double kCurvatureLookaheadM = 0.6;

inline constexpr bool valid_yaw_rate_consistency_mode(std::string_view mode) noexcept
{
  return mode == "legacy" || mode == "derived_from_psi" || mode == "bounded_soft";
}

struct HorizonShapingConfig
{
  double psi_decay = 1.0;
  double max_delta_psi_rad = 0.35;
  double min_rho_eso = 0.92;
  double min_lead_s = 0.14;
  double max_lead_s = 0.34;
  double dn_decay = 0.98;
  double max_delta_n_m = 0.25;
  double max_delta_r_radps = 0.25;
  double max_stage_kappa_psi_rad = 0.30;
  std::string yaw_rate_consistency_mode = "legacy";
  double max_yaw_rate_inconsistency_radps = 0.05;
};

struct HorizonShapingAction
{
  double delta_psi_rad = 0.0;
  double delta_beta_gp = 0.0;
  double rho_eso = 1.0;
  double delta_lead_s = 0.0;
  double delta_n_m = 0.0;
  double delta_r_radps = 0.0;
  double stage_kappa_gain = 0.0;

  double effective_lead_s(
      double base_lead_s,
      int offset,
      double dt,
      const HorizonShapingConfig & cfg) const noexcept;

  double effective_rho_eso(const HorizonShapingConfig & cfg) const noexcept;
};

struct TrustDiagnostics
{
  Eigen::Vector2d force_world = Eigen::Vector2d::Zero();
  double moment_r = 0.0;
  double beta_gp = 0.5;
  double score = 0.0;
  double last_r0 = 0.0;
  double last_r1 = 0.0;
  double last_d2 = 0.0;
  Eigen::Vector3d last_eps0 = Eigen::Vector3d::Zero();

  static TrustDiagnostics from_gate(const p1_gp_trust::DualHypothesisGpTrustGate & gate);
};

struct ReferenceCache
{
  std::vector<double> xs;
  std::vector<double> ys;
  std::vector<double> psis;
  std::vector<double> vs;
  std::vector<double> rs;
  std::vector<double> arcs;
  std::vector<double> kappas;
  std::vector<double> kappa_ahead;

  bool empty() const noexcept { return xs.empty(); }
  std::size_t size() const noexcept { return xs.size(); }

  static ReferenceCache build(
      const usv_mpc::ReferenceInput & ref,
      double cruise_fallback = 0.6,
      double curvature_lookahead_m = kCurvatureLookaheadM);
};

/// Monotonic bounded nearest-waypoint progress update matching Python advance_progress.
int advance_progress(
    const ReferenceCache & cache,
    double x,
    double y,
    int prev_idx,
    int window = kProgressWindow,
    double gate_m = kProgressGateM);

/// Assemble 56-D ppo-obs-v3 vector (float32-rounded per element to match Python obs contract).
Eigen::Matrix<double, kObsV3Dim, 1> compose_observation_v3(
    const usv_mpc::Vector6d & state6,
    const ReferenceCache & cache,
    int prog_idx,
    const Eigen::Vector2d & prev_thrust,
    const TrustDiagnostics & diag,
    const Eigen::Vector3d & gp_step_res,
    const std::array<double, kLookaheadDim> & lookahead = kDefaultLookaheadM);

/// Apply bounded horizon shaping to a (6 x N+1) reference matrix and unwrap yaw continuously.
void shape_and_unwrap_reference(
    Eigen::MatrixXd & ref,
    double state_psi,
    const HorizonShapingAction & action,
    const HorizonShapingConfig & config,
    bool unwrap_heading = true,
    double dt_s = usv_nmpc::kDynamicDt);

class HorizonPolicySnapshot
{
public:
  struct Layer
  {
    Eigen::MatrixXd weight;
    Eigen::VectorXd bias;
  };

  static HorizonPolicySnapshot from_json_file(
      const std::string & path,
      const std::string & expected_sha256 = "");

  /// Compute deterministic clipped [-1, 1]^{3 or 4} action with exact Z2 reflection averaging.
  Eigen::VectorXd predict_raw_action(const Eigen::Matrix<double, kObsV3Dim, 1> & obs_raw) const;

  HorizonShapingAction raw_to_horizon_action(
      const Eigen::VectorXd & raw_act,
      const usv_mpc::Vector6d & state6,
      const TrustDiagnostics & diag,
      double kappa_ahead) const;

  const std::string & sha256() const noexcept { return sha256_; }
  const std::string & mode() const noexcept { return mode_; }
  int obs_dim() const noexcept { return obs_dim_; }
  int action_dim() const noexcept { return action_dim_; }
  HorizonShapingConfig horizon_config() const;

private:
  Eigen::VectorXd mlp_forward(const Eigen::Matrix<double, kObsV3Dim, 1> & obs_norm_masked) const;
  double analytic_base_delta_psi(
      const usv_mpc::Vector6d & state6,
      const TrustDiagnostics & diag,
      double kappa_ahead,
      bool include_kappa) const noexcept;

  std::string sha256_;
  std::string mode_ = "d12_residual_4d";
  int obs_dim_ = kObsV3Dim;
  int action_dim_ = 4;
  double clip_obs_ = 10.0;
  double epsilon_ = 1e-8;
  Eigen::Matrix<double, kObsV3Dim, 1> obs_mean_ = Eigen::Matrix<double, kObsV3Dim, 1>::Zero();
  Eigen::Matrix<double, kObsV3Dim, 1> obs_var_ = Eigen::Matrix<double, kObsV3Dim, 1>::Ones();
  Eigen::Matrix<double, kObsV3Dim, 1> se2_mask_ = Eigen::Matrix<double, kObsV3Dim, 1>::Ones();
  Eigen::Matrix<double, kObsV3Dim, kObsV3Dim> z2_perm_mat_ =
      Eigen::Matrix<double, kObsV3Dim, kObsV3Dim>::Identity();
  Eigen::VectorXd action_parity_;
  std::vector<Layer> layers_;

  double max_delta_psi_rad_ = 0.35;
  double delta_psi_scale_ = 0.20;
  double max_delta_n_m_ = 0.25;
  double delta_n_scale_ = 0.25;
  double dn_decay_ = 0.98;
  double max_delta_r_radps_ = 0.25;
  double delta_r_scale_ = 0.25;
  double stage_kappa_gain_ = 0.0;
  double max_stage_kappa_psi_rad_ = 0.30;
  std::string yaw_rate_consistency_mode_ = "legacy";
  double max_yaw_rate_inconsistency_radps_ = 0.05;
  double d12_k_crab_ = 0.05;
  double d12_k_kappa_ = 0.50;
  double d12_psi_max_rad_ = 0.25;
  double d12_rho_eso_ = 0.98;
  double rho_eso_scale_ = 0.04;
  double min_rho_eso_ = 0.92;
  double max_rho_eso_ = 1.00;
  double d12_lead_s_ = 0.20;
  double lead_s_scale_ = 0.08;
  double min_lead_s_ = 0.14;
  double max_lead_s_ = 0.34;
  double frozen_lead_s_ = 0.26;
};

}  // namespace p1_horizon
