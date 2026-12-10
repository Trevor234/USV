// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT

#include "p1_horizon_policy.hpp"

#include <algorithm>
#include <cmath>
#include <fstream>
#include <limits>
#include <sstream>
#include <stdexcept>

#include <nlohmann/json.hpp>
#include <openssl/evp.h>

namespace p1_horizon
{
namespace
{

double f32_round(double value, const char * label)
{
  if (!std::isfinite(value))
  {
    throw std::runtime_error(std::string("non-finite ppo-obs-v3 value at ") + label);
  }
  const float rounded = static_cast<float>(value);
  return static_cast<double>(rounded);
}

std::string sha256_bytes(const void * data, std::size_t size)
{
  EVP_MD_CTX * ctx = EVP_MD_CTX_new();
  if (!ctx) throw std::runtime_error("EVP_MD_CTX_new failed");
  unsigned char hash[EVP_MAX_MD_SIZE];
  unsigned int hash_len = 0;
  const bool ok =
      EVP_DigestInit_ex(ctx, EVP_sha256(), nullptr) == 1 &&
      EVP_DigestUpdate(ctx, data, size) == 1 &&
      EVP_DigestFinal_ex(ctx, hash, &hash_len) == 1;
  EVP_MD_CTX_free(ctx);
  if (!ok) throw std::runtime_error("EVP SHA256 digest failed");

  static constexpr char kHex[] = "0123456789abcdef";
  std::string out(hash_len * 2, '0');
  for (unsigned int i = 0; i < hash_len; ++i)
  {
    out[2 * i] = kHex[(hash[i] >> 4) & 0x0F];
    out[2 * i + 1] = kHex[hash[i] & 0x0F];
  }
  return out;
}

std::string read_file_bytes(const std::string & path)
{
  std::ifstream ifs(path, std::ios::binary);
  if (!ifs) throw std::runtime_error("cannot read horizon policy snapshot: " + path);
  std::ostringstream oss;
  oss << ifs.rdbuf();
  return oss.str();
}

bool is_valid_hex64(const std::string & hex) noexcept
{
  if (hex.size() != 64) return false;
  return std::all_of(hex.begin(), hex.end(), [](unsigned char c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
  });
}

void read_finite_vector(const nlohmann::json & arr, int expected_len, double * dst, const char * field)
{
  if (!arr.is_array() || static_cast<int>(arr.size()) != expected_len)
  {
    throw std::runtime_error(std::string("invalid vector length for ") + field);
  }
  for (int i = 0; i < expected_len; ++i)
  {
    const double val = arr.at(static_cast<std::size_t>(i)).get<double>();
    if (!std::isfinite(val))
    {
      throw std::runtime_error(std::string("non-finite element in ") + field);
    }
    dst[i] = val;
  }
}

void read_finite_matrix(
    const nlohmann::json & mat,
    int rows,
    int cols,
    Eigen::MatrixXd & out,
    const char * field)
{
  if (!mat.is_array() || static_cast<int>(mat.size()) != rows)
  {
    throw std::runtime_error(std::string("invalid row count for ") + field);
  }
  out.resize(rows, cols);
  for (int r = 0; r < rows; ++r)
  {
    const auto & row = mat.at(static_cast<std::size_t>(r));
    if (!row.is_array() || static_cast<int>(row.size()) != cols)
    {
      throw std::runtime_error(std::string("invalid column count for ") + field);
    }
    for (int c = 0; c < cols; ++c)
    {
      const double val = row.at(static_cast<std::size_t>(c)).get<double>();
      if (!std::isfinite(val))
      {
        throw std::runtime_error(std::string("non-finite matrix entry in ") + field);
      }
      out(r, c) = val;
    }
  }
}

}  // namespace

double HorizonShapingAction::effective_lead_s(
    double base_lead_s,
    int offset,
    double dt,
    const HorizonShapingConfig & cfg) const noexcept
{
  if (delta_lead_s == 0.0) return base_lead_s;
  const double base = (base_lead_s == -1.0) ? (static_cast<double>(std::max(1, offset)) * dt) : base_lead_s;
  return std::clamp(base + delta_lead_s, cfg.min_lead_s, cfg.max_lead_s);
}

double HorizonShapingAction::effective_rho_eso(const HorizonShapingConfig & cfg) const noexcept
{
  if (rho_eso == 1.0) return 1.0;
  return std::clamp(rho_eso, cfg.min_rho_eso, 1.0);
}

TrustDiagnostics TrustDiagnostics::from_gate(const p1_gp_trust::DualHypothesisGpTrustGate & gate)
{
  TrustDiagnostics diag;
  diag.force_world = gate.force_world();
  diag.moment_r = gate.moment_r();
  diag.beta_gp = gate.beta_gp();
  diag.score = gate.score();
  diag.last_r0 = gate.last_r0();
  diag.last_r1 = gate.last_r1();
  diag.last_d2 = gate.last_d2();
  diag.last_eps0 = gate.last_eps0();
  return diag;
}

ReferenceCache ReferenceCache::build(
    const usv_mpc::ReferenceInput & ref,
    double cruise_fallback,
    double curvature_lookahead_m)
{
  ReferenceCache cache;
  const std::size_t n = ref.path.size();
  if (n == 0) return cache;

  cache.xs.resize(n);
  cache.ys.resize(n);
  cache.psis.resize(n);
  cache.vs.resize(n);
  cache.rs.resize(n);
  cache.arcs.resize(n, 0.0);
  cache.kappas.resize(n, 0.0);
  cache.kappa_ahead.resize(n, 0.0);

  const bool has_profile = (ref.profile.size() == n);
  for (std::size_t i = 0; i < n; ++i)
  {
    cache.xs[i] = ref.path[i][0];
    cache.ys[i] = ref.path[i][1];
    cache.psis[i] = ref.path[i][2];
    cache.vs[i] = has_profile ? ref.profile[i][0] : cruise_fallback;
    cache.rs[i] = has_profile ? ref.profile[i][2] : 0.0;
    cache.kappas[i] = cache.rs[i] / std::max(std::abs(cache.vs[i]), 0.1);
  }

  std::vector<double> seg_curv(n, 0.0);
  for (std::size_t i = 0; i + 1 < n; ++i)
  {
    const double dx = cache.xs[i + 1] - cache.xs[i];
    const double dy = cache.ys[i + 1] - cache.ys[i];
    const double seg_len = std::hypot(dx, dy);
    cache.arcs[i + 1] = cache.arcs[i] + seg_len;
    if (seg_len > 1e-9)
    {
      const double dh = std::atan2(
          std::sin(cache.psis[i + 1] - cache.psis[i]),
          std::cos(cache.psis[i + 1] - cache.psis[i]));
      seg_curv[i] = dh / seg_len;
    }
  }

  for (std::size_t i = 0; i < n; ++i)
  {
    const double query = cache.arcs[i] + curvature_lookahead_m;
    const auto it = std::upper_bound(cache.arcs.begin() + 1, cache.arcs.end(), query);
    const std::size_t seg = static_cast<std::size_t>(it - (cache.arcs.begin() + 1));
    cache.kappa_ahead[i] = seg_curv[std::min(seg, n - 1)];
  }
  return cache;
}

int advance_progress(
    const ReferenceCache & cache,
    double x,
    double y,
    int prev_idx,
    int window,
    double gate_m)
{
  const int n = static_cast<int>(cache.size());
  if (n == 0) return 0;
  const int clamped_prev = std::clamp(prev_idx, 0, n - 1);
  const int hi = std::min(clamped_prev + std::max(0, window), n - 1);
  int best_i = clamped_prev;
  double best_d2 = std::numeric_limits<double>::infinity();
  for (int i = clamped_prev; i <= hi; ++i)
  {
    const std::size_t idx = static_cast<std::size_t>(i);
    const double dx = cache.xs[idx] - x;
    const double dy = cache.ys[idx] - y;
    const double d2 = dx * dx + dy * dy;
    if (d2 < best_d2)
    {
      best_d2 = d2;
      best_i = i;
    }
  }
  if (gate_m > 0.0 && best_d2 > gate_m * gate_m) return clamped_prev;
  return best_i;
}

Eigen::Matrix<double, kObsV3Dim, 1> compose_observation_v3(
    const usv_mpc::Vector6d & state6,
    const ReferenceCache & cache,
    int prog_idx,
    const Eigen::Vector2d & prev_thrust,
    const TrustDiagnostics & diag,
    const Eigen::Vector3d & gp_step_res,
    const std::array<double, kLookaheadDim> & lookahead)
{
  if (cache.empty())
  {
    throw std::runtime_error("compose_observation_v3 requires non-empty ReferenceCache");
  }
  const int n = static_cast<int>(cache.size());
  const std::size_t ip = static_cast<std::size_t>(std::clamp(prog_idx, 0, n - 1));
  const double xs = state6[0];
  const double ys = state6[1];
  const double psi = state6[2];
  const double u = state6[3];
  const double v = state6[4];
  const double r = state6[5];
  const double cos_p = std::cos(psi);
  const double sin_p = std::sin(psi);
  const double e_psi = usv_mpc::normalize_angle(psi - cache.psis[ip]);

  Eigen::Matrix<double, kObsV3Dim, 1> out;
  int idx = 0;
  auto push = [&](double val, const char * label) {
    out[idx++] = f32_round(val, label);
  };

  push(u, "u");
  push(v, "v");
  push(r, "r");
  push(sin_p, "sin_psi");
  push(cos_p, "cos_psi");
  push(std::sin(e_psi), "sin_e_psi");
  push(std::cos(e_psi), "cos_e_psi");
  push(cache.vs[ip], "v_ref_p");
  push(cache.rs[ip], "r_ref_p");

  const double s0 = cache.arcs[ip];
  for (int k = 0; k < kLookaheadDim; ++k)
  {
    const double arc = s0 + lookahead[static_cast<std::size_t>(k)];
    const auto it = std::upper_bound(cache.arcs.begin(), cache.arcs.end(), arc);
    const int raw_ik = static_cast<int>(it - cache.arcs.begin()) - 1;
    const std::size_t ik = static_cast<std::size_t>(std::clamp(raw_ik, 0, n - 1));
    const double dx_w = cache.xs[ik] - xs;
    const double dy_w = cache.ys[ik] - ys;
    push(cos_p * dx_w + sin_p * dy_w, "lookahead_dx_b");
    push(-sin_p * dx_w + cos_p * dy_w, "lookahead_dy_b");
    push(cache.kappas[ik], "lookahead_kappa");
    push(cache.vs[ik], "lookahead_v_ref");
  }

  push(prev_thrust[0], "prev_thrust_l");
  push(prev_thrust[1], "prev_thrust_r");

  const double fx_w = diag.force_world[0];
  const double fy_w = diag.force_world[1];
  const double w_bu = cos_p * fx_w + sin_p * fy_w;
  const double w_bv = -sin_p * fx_w + cos_p * fy_w;

  push(std::log1p(std::max(0.0, diag.last_r0)), "log1p_r0");
  push(std::log1p(std::max(0.0, diag.last_r1)), "log1p_r1");
  push(std::log1p(std::max(0.0, diag.last_d2)), "log1p_d2");
  push(diag.score, "trust_score");
  push(diag.beta_gp, "beta_gp");
  push(w_bu / 10.0, "w_bu");
  push(w_bv / 10.0, "w_bv");
  push(diag.moment_r / 2.0, "w_br");
  push(gp_step_res[0] / 0.1, "gp_res_u");
  push(gp_step_res[1] / 0.1, "gp_res_v");
  push(gp_step_res[2] / 0.1, "gp_res_r");
  push(diag.last_eps0[1] / 0.1, "eps0_v");
  push(diag.last_eps0[2] / 0.1, "eps0_r");
  return out;
}

void shape_and_unwrap_reference(
    Eigen::MatrixXd & ref,
    double state_psi,
    const HorizonShapingAction & action,
    const HorizonShapingConfig & config,
    bool unwrap_heading,
    double dt_s)
{
  if (ref.rows() != 6 || ref.cols() <= 0)
  {
    throw std::invalid_argument("shape_and_unwrap_reference requires 6 x (N+1) matrix");
  }
  const auto & yaw_rate_mode = config.yaw_rate_consistency_mode;
  const bool derived = yaw_rate_mode == "derived_from_psi";
  const bool bounded = yaw_rate_mode == "bounded_soft";
  const double bound = config.max_yaw_rate_inconsistency_radps;
  if (!valid_yaw_rate_consistency_mode(yaw_rate_mode) ||
      !std::isfinite(bound) || bound < 0.0)
  {
    throw std::invalid_argument("invalid yaw-rate consistency mode or bound");
  }
  if ((derived || bounded) && (!std::isfinite(dt_s) || dt_s <= 0.0))
  {
    throw std::invalid_argument("yaw-rate consistency requires a finite positive dt");
  }
  const double delta_psi = (action.delta_psi_rad != 0.0)
      ? std::clamp(action.delta_psi_rad, -config.max_delta_psi_rad, config.max_delta_psi_rad)
      : 0.0;
  const double delta_n = (action.delta_n_m != 0.0)
      ? std::clamp(action.delta_n_m, -config.max_delta_n_m, config.max_delta_n_m)
      : 0.0;
  const double delta_r = (action.delta_r_radps != 0.0)
      ? std::clamp(action.delta_r_radps, -config.max_delta_r_radps, config.max_delta_r_radps)
      : 0.0;
  const double stage_kappa = action.stage_kappa_gain;

  if (delta_psi != 0.0 || delta_n != 0.0 || delta_r != 0.0 || stage_kappa != 0.0)
  {
    for (int k = 0; k < ref.cols(); ++k)
    {
      // Capture unshaped tangent and yaw rate before mutating ref for exact Z2 symmetry.
      const double psi_path_k = ref(2, k);
      const double r_path_k = ref(5, k);
      if (delta_n != 0.0)
      {
        const double dk = delta_n * std::pow(config.dn_decay, k);
        ref(0, k) += -std::sin(psi_path_k) * dk;
        ref(1, k) += std::cos(psi_path_k) * dk;
      }
      if (delta_psi != 0.0)
      {
        ref(2, k) += delta_psi * std::pow(config.psi_decay, k);
      }
      if (stage_kappa != 0.0)
      {
        const double v_k = std::max(0.25, ref(3, k));
        const double kap_k = r_path_k / v_k;
        ref(2, k) += std::clamp(
            stage_kappa * kap_k, -config.max_stage_kappa_psi_rad, config.max_stage_kappa_psi_rad);
      }
      if (delta_r != 0.0)
      {
        ref(5, k) += delta_r;
      }
    }
  }

  if ((derived || bounded) && ref.cols() > 1)
  {
    double r_kin = 0.0;
    for (Eigen::Index k = 0; k < ref.cols(); ++k)
    {
      if (k + 1 < ref.cols())
      {
        r_kin = usv_mpc::normalize_angle(ref(2, k + 1) - ref(2, k)) / dt_s;
      }
      ref(5, k) = derived ? r_kin : std::clamp(ref(5, k), r_kin - bound, r_kin + bound);
    }
  }

  if (unwrap_heading)
  {
    double heading = state_psi;
    for (int k = 0; k < ref.cols(); ++k)
    {
      heading += usv_mpc::normalize_angle(ref(2, k) - heading);
      ref(2, k) = heading;
    }
  }
}

HorizonPolicySnapshot HorizonPolicySnapshot::from_json_file(
    const std::string & path,
    const std::string & expected_sha256)
{
  const std::string raw = read_file_bytes(path);
  const std::string actual_sha = sha256_bytes(raw.data(), raw.size());
  if (!expected_sha256.empty())
  {
    if (!is_valid_hex64(expected_sha256))
    {
      throw std::runtime_error("horizon_policy_sha256 must be 64 lowercase hex characters");
    }
    if (actual_sha != expected_sha256)
    {
      throw std::runtime_error(
          "horizon_policy sha256 mismatch: expected=" + expected_sha256 + " actual=" + actual_sha);
    }
  }

  nlohmann::json doc;
  try
  {
    doc = nlohmann::json::parse(raw);
  }
  catch (const nlohmann::json::exception & err)
  {
    throw std::runtime_error(std::string("invalid horizon policy JSON: ") + err.what());
  }
  if (doc.value("obs_contract_version", std::string()) != "ppo-obs-v3")
  {
    throw std::runtime_error("horizon_policy obs_contract_version must be ppo-obs-v3");
  }
  const int obs_dim = doc.at("obs_dim").get<int>();
  const int act_dim = doc.at("action_dim").get<int>();
  if (obs_dim != kObsV3Dim || (act_dim != 3 && act_dim != 4))
  {
    throw std::runtime_error("horizon_policy dimensions do not match ppo-obs-v3 / v9 contract");
  }
  if (doc.value("activation", std::string()) != "tanh")
  {
    throw std::runtime_error("horizon_policy activation must be tanh");
  }

  HorizonPolicySnapshot snap;
  snap.sha256_ = actual_sha;
  snap.obs_dim_ = obs_dim;
  snap.action_dim_ = act_dim;
  snap.clip_obs_ = doc.at("clip_obs").get<double>();
  snap.epsilon_ = doc.at("epsilon").get<double>();
  if (!(std::isfinite(snap.clip_obs_) && snap.clip_obs_ > 0.0) ||
      !(std::isfinite(snap.epsilon_) && snap.epsilon_ > 0.0))
  {
    throw std::runtime_error("horizon_policy clip_obs and epsilon must be positive finite values");
  }

  read_finite_vector(doc.at("obs_mean"), kObsV3Dim, snap.obs_mean_.data(), "obs_mean");
  read_finite_vector(doc.at("obs_var"), kObsV3Dim, snap.obs_var_.data(), "obs_var");
  if ((snap.obs_var_.array() < 0.0).any())
  {
    throw std::runtime_error("horizon_policy obs_var must be nonnegative");
  }
  read_finite_vector(doc.at("se2_mask"), kObsV3Dim, snap.se2_mask_.data(), "se2_mask");
  Eigen::MatrixXd z2_dyn;
  read_finite_matrix(doc.at("z2_perm_mat"), kObsV3Dim, kObsV3Dim, z2_dyn, "z2_perm_mat");
  snap.z2_perm_mat_ = z2_dyn;

  snap.action_parity_.resize(act_dim);
  read_finite_vector(doc.at("action_parity"), act_dim, snap.action_parity_.data(), "action_parity");

  const auto & layers = doc.at("actor_layers");
  if (!layers.is_array() || layers.empty())
  {
    throw std::runtime_error("horizon_policy actor_layers must be a non-empty array");
  }
  int expected_in = kObsV3Dim;
  snap.layers_.reserve(layers.size());
  for (std::size_t li = 0; li < layers.size(); ++li)
  {
    const auto & lyr_json = layers.at(li);
    const auto & w_json = lyr_json.at("weight");
    const auto & b_json = lyr_json.at("bias");
    if (!w_json.is_array() || w_json.empty())
    {
      throw std::runtime_error("horizon_policy actor_layer weight must be non-empty");
    }
    const int out_dim = static_cast<int>(w_json.size());
    Layer layer;
    read_finite_matrix(w_json, out_dim, expected_in, layer.weight, "actor_layers.weight");
    layer.bias.resize(out_dim);
    read_finite_vector(b_json, out_dim, layer.bias.data(), "actor_layers.bias");
    snap.layers_.push_back(std::move(layer));
    expected_in = out_dim;
  }
  if (expected_in != act_dim)
  {
    throw std::runtime_error("horizon_policy final layer output dimension does not match action_dim");
  }

  const auto mapping = doc.value("action_mapping", nlohmann::json::object());
  if (mapping.contains("yaw_rate_consistency_mode"))
  {
    const auto & mode = mapping.at("yaw_rate_consistency_mode");
    if (!mode.is_string() || !valid_yaw_rate_consistency_mode(mode.get_ref<const std::string &>()))
    {
      throw std::runtime_error("invalid action_mapping.yaw_rate_consistency_mode");
    }
    snap.yaw_rate_consistency_mode_ = mode.get<std::string>();
  }
  if (mapping.contains("max_yaw_rate_inconsistency_radps"))
  {
    const auto & bound = mapping.at("max_yaw_rate_inconsistency_radps");
    if (!bound.is_number())
    {
      throw std::runtime_error("action_mapping.max_yaw_rate_inconsistency_radps must be numeric");
    }
    snap.max_yaw_rate_inconsistency_radps_ = bound.get<double>();
    if (!std::isfinite(snap.max_yaw_rate_inconsistency_radps_) ||
        snap.max_yaw_rate_inconsistency_radps_ < 0.0)
    {
      throw std::runtime_error("action_mapping.max_yaw_rate_inconsistency_radps must be finite and nonnegative");
    }
  }
  const std::string default_mode = (act_dim == 4) ? "d12_residual_4d" : "absolute";
  snap.mode_ = mapping.value("mode", default_mode);
  const bool is_residual = (
      snap.mode_ == "d12_residual" ||
      snap.mode_ == "d12sk_residual_4d" ||
      snap.mode_ == "d12_residual_4d");
  const double default_psi_scale = is_residual ? 0.20 : 0.35;

  snap.max_delta_psi_rad_ = mapping.value("max_delta_psi_rad", snap.max_delta_psi_rad_);
  snap.delta_psi_scale_ = mapping.value("delta_psi_rad_scale", default_psi_scale);
  snap.max_delta_n_m_ = mapping.value("max_delta_n_m", snap.max_delta_n_m_);
  snap.delta_n_scale_ = mapping.value("delta_n_m_scale", snap.delta_n_scale_);
  snap.dn_decay_ = mapping.value("dn_decay", snap.dn_decay_);
  snap.max_delta_r_radps_ = mapping.value("max_delta_r_radps", snap.max_delta_r_radps_);
  snap.delta_r_scale_ = mapping.value("delta_r_radps_scale", snap.delta_r_scale_);
  const double default_sk = (snap.mode_ == "d12sk_residual_4d") ? 0.50 : 0.0;
  snap.stage_kappa_gain_ = mapping.value("stage_kappa_gain", default_sk);
  snap.max_stage_kappa_psi_rad_ = mapping.value("max_stage_kappa_psi_rad", snap.max_stage_kappa_psi_rad_);
  snap.d12_k_crab_ = mapping.value("d12_k_crab", snap.d12_k_crab_);
  snap.d12_k_kappa_ = mapping.value("d12_k_kappa", snap.d12_k_kappa_);
  snap.d12_psi_max_rad_ = mapping.value("d12_psi_max_rad", snap.d12_psi_max_rad_);
  snap.d12_rho_eso_ = mapping.value("d12_rho_eso", snap.d12_rho_eso_);
  const double fallback_rho_scale = mapping.value("rho_eso_half", snap.rho_eso_scale_);
  snap.rho_eso_scale_ = mapping.value("rho_eso_scale", fallback_rho_scale);
  snap.min_rho_eso_ = mapping.value("min_rho_eso", snap.min_rho_eso_);
  snap.max_rho_eso_ = mapping.value("max_rho_eso", snap.max_rho_eso_);
  snap.d12_lead_s_ = mapping.value("d12_lead_s", snap.d12_lead_s_);
  snap.lead_s_scale_ = mapping.value("delta_lead_s_scale", snap.lead_s_scale_);
  snap.min_lead_s_ = mapping.value("min_lead_s", snap.min_lead_s_);
  snap.max_lead_s_ = mapping.value("max_lead_s", snap.max_lead_s_);
  snap.frozen_lead_s_ = mapping.value("frozen_lead_s", snap.frozen_lead_s_);
  return snap;
}

HorizonShapingConfig HorizonPolicySnapshot::horizon_config() const
{
  HorizonShapingConfig cfg;
  cfg.psi_decay = 1.0;
  cfg.max_delta_psi_rad = max_delta_psi_rad_;
  cfg.min_rho_eso = min_rho_eso_;
  cfg.min_lead_s = min_lead_s_;
  cfg.max_lead_s = max_lead_s_;
  cfg.dn_decay = dn_decay_;
  cfg.max_delta_n_m = max_delta_n_m_;
  cfg.max_delta_r_radps = max_delta_r_radps_;
  cfg.max_stage_kappa_psi_rad = max_stage_kappa_psi_rad_;
  cfg.yaw_rate_consistency_mode = yaw_rate_consistency_mode_;
  cfg.max_yaw_rate_inconsistency_radps = max_yaw_rate_inconsistency_radps_;
  return cfg;
}

Eigen::VectorXd HorizonPolicySnapshot::mlp_forward(
    const Eigen::Matrix<double, kObsV3Dim, 1> & obs_norm_masked) const
{
  Eigen::VectorXd x = obs_norm_masked;
  const std::size_t n_layers = layers_.size();
  for (std::size_t i = 0; i + 1 < n_layers; ++i)
  {
    x = (layers_[i].weight * x + layers_[i].bias).array().tanh().matrix();
  }
  return layers_.back().weight * x + layers_.back().bias;
}

Eigen::VectorXd HorizonPolicySnapshot::predict_raw_action(
    const Eigen::Matrix<double, kObsV3Dim, 1> & obs_raw) const
{
  const Eigen::Matrix<double, kObsV3Dim, 1> norm =
      ((obs_raw - obs_mean_).array() / (obs_var_.array() + epsilon_).sqrt())
          .cwiseMax(-clip_obs_)
          .cwiseMin(clip_obs_)
          .matrix();
  const Eigen::Matrix<double, kObsV3Dim, 1> obs_c = norm.cwiseProduct(se2_mask_);
  const Eigen::Matrix<double, kObsV3Dim, 1> obs_m = z2_perm_mat_.transpose() * obs_c;
  const Eigen::VectorXd mean_c = mlp_forward(obs_c);
  const Eigen::VectorXd mean_m = mlp_forward(obs_m);
  return (0.5 * (mean_c + mean_m.cwiseProduct(action_parity_))).cwiseMax(-1.0).cwiseMin(1.0);
}

double HorizonPolicySnapshot::analytic_base_delta_psi(
    const usv_mpc::Vector6d & state6,
    const TrustDiagnostics & diag,
    double kappa_ahead,
    bool include_kappa) const noexcept
{
  const double psi = state6[2];
  const double w_bv = -std::sin(psi) * diag.force_world[0] + std::cos(psi) * diag.force_world[1];
  const double raw = d12_k_crab_ * w_bv + (include_kappa ? d12_k_kappa_ * kappa_ahead : 0.0);
  return std::clamp(raw, -d12_psi_max_rad_, d12_psi_max_rad_);
}

HorizonShapingAction HorizonPolicySnapshot::raw_to_horizon_action(
    const Eigen::VectorXd & raw_act,
    const usv_mpc::Vector6d & state6,
    const TrustDiagnostics & diag,
    double kappa_ahead) const
{
  HorizonShapingAction out;
  if (mode_ == "d12_residual_4d" || mode_ == "d12sk_residual_4d")
  {
    if (raw_act.size() != 4)
    {
      throw std::invalid_argument("4-D residual horizon mode requires 4 raw actions");
    }
    const double a0 = std::clamp(raw_act[0], -1.0, 1.0);
    const double a1 = std::clamp(raw_act[1], -1.0, 1.0);
    const double a2 = std::clamp(raw_act[2], -1.0, 1.0);
    const double a3 = std::clamp(raw_act[3], -1.0, 1.0);
    const bool include_kappa = (mode_ == "d12_residual_4d");
    const double base_delta_psi = analytic_base_delta_psi(state6, diag, kappa_ahead, include_kappa);

    out.delta_psi_rad = std::clamp(
        base_delta_psi + delta_psi_scale_ * a0, -max_delta_psi_rad_, max_delta_psi_rad_);
    out.delta_beta_gp = 0.0;
    out.rho_eso = d12_rho_eso_;
    const double lead_s = std::clamp(d12_lead_s_ + lead_s_scale_ * a3, min_lead_s_, max_lead_s_);
    out.delta_lead_s = lead_s - frozen_lead_s_;
    out.delta_n_m = std::clamp(delta_n_scale_ * a1, -max_delta_n_m_, max_delta_n_m_);
    out.delta_r_radps = std::clamp(delta_r_scale_ * a2, -max_delta_r_radps_, max_delta_r_radps_);
    out.stage_kappa_gain = (mode_ == "d12sk_residual_4d") ? stage_kappa_gain_ : 0.0;
    return out;
  }

  if (raw_act.size() != 3)
  {
    throw std::invalid_argument("3-D horizon mode requires 3 raw actions");
  }
  const double a0 = std::clamp(raw_act[0], -1.0, 1.0);
  const double a1 = std::clamp(raw_act[1], -1.0, 1.0);
  const double a2 = std::clamp(raw_act[2], -1.0, 1.0);
  if (mode_ == "d12_residual")
  {
    const double base_delta_psi = analytic_base_delta_psi(state6, diag, kappa_ahead, true);
    out.delta_psi_rad = std::clamp(
        base_delta_psi + delta_psi_scale_ * a0, -max_delta_psi_rad_, max_delta_psi_rad_);
    out.rho_eso = std::clamp(d12_rho_eso_ + rho_eso_scale_ * a1, min_rho_eso_, max_rho_eso_);
    const double lead_s = std::clamp(d12_lead_s_ + lead_s_scale_ * a2, min_lead_s_, max_lead_s_);
    out.delta_lead_s = lead_s - frozen_lead_s_;
    return out;
  }

  // Legacy absolute mode.
  out.delta_psi_rad = delta_psi_scale_ * a0;
  out.rho_eso = 0.96 + 0.04 * a1;
  out.delta_lead_s = 0.12 * a2;
  return out;
}

}  // namespace p1_horizon
