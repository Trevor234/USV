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
  if (doc.value("activation", std::string()) != "tanh")
  {
    throw std::runtime_error("horizon_policy activation must be tanh");
  }

  const std::string obs_ver = doc.value("obs_contract_version", std::string());
  const std::string schema_ver = doc.value("schema_version", std::string());
  const bool is_route_b = (
      obs_ver == "ppo-obs-v4" || obs_ver == "ppo-obs-v5" ||
      schema_ver == "p1-horizon-policy-v3" || schema_ver == "p1-horizon-policy-v4");
  const bool is_obs_v5 = (obs_ver == "ppo-obs-v5");
  const int obs_dim = doc.at("obs_dim").get<int>();
  const int act_dim = doc.at("action_dim").get<int>();
  if (is_route_b)
  {
    const int expected_dim = is_obs_v5 ? kObsV5Dim : kObsV4Dim;
    if ((obs_ver != "ppo-obs-v4" && obs_ver != "ppo-obs-v5") ||
        obs_dim != expected_dim || (act_dim != 4 && act_dim != 6))
    {
      throw std::runtime_error("horizon_policy dimensions do not match ppo-obs-v4/v5 / Route B contract");
    }
  }
  else
  {
    if (obs_ver != "ppo-obs-v3")
    {
      throw std::runtime_error("horizon_policy obs_contract_version must be ppo-obs-v3");
    }
    if (obs_dim != kObsV3Dim || (act_dim != 3 && act_dim != 4))
    {
      throw std::runtime_error("horizon_policy dimensions do not match ppo-obs-v3 / v9 contract");
    }
  }

  HorizonPolicySnapshot snap;
  snap.sha256_ = actual_sha;
  snap.is_route_b_ = is_route_b;
  snap.is_obs_v5_ = is_obs_v5;
  snap.output_squash_ = doc.value("output_squash", std::string("clip"));
  if (snap.output_squash_ != "clip" && snap.output_squash_ != "tanh")
  {
    throw std::runtime_error("horizon_policy output_squash must be 'clip' or 'tanh'");
  }
  snap.history_window_v5_ticks_ = doc.value("history_window_v5_ticks", kHistoryWindowV5Ticks);
  if (snap.history_window_v5_ticks_ < 1 || snap.history_window_v5_ticks_ > 64)
  {
    throw std::runtime_error("horizon_policy history_window_v5_ticks out of range");
  }
  snap.obs_dim_ = obs_dim;
  snap.action_dim_ = act_dim;
  snap.clip_obs_ = doc.at("clip_obs").get<double>();
  snap.epsilon_ = doc.at("epsilon").get<double>();
  if (!(std::isfinite(snap.clip_obs_) && snap.clip_obs_ > 0.0) ||
      !(std::isfinite(snap.epsilon_) && snap.epsilon_ > 0.0))
  {
    throw std::runtime_error("horizon_policy clip_obs and epsilon must be positive finite values");
  }

  snap.obs_mean_.resize(obs_dim);
  snap.obs_var_.resize(obs_dim);
  snap.se2_mask_.resize(obs_dim);
  read_finite_vector(doc.at("obs_mean"), obs_dim, snap.obs_mean_.data(), "obs_mean");
  read_finite_vector(doc.at("obs_var"), obs_dim, snap.obs_var_.data(), "obs_var");
  if ((snap.obs_var_.array() < 0.0).any())
  {
    throw std::runtime_error("horizon_policy obs_var must be nonnegative");
  }
  read_finite_vector(doc.at("se2_mask"), obs_dim, snap.se2_mask_.data(), "se2_mask");
  read_finite_matrix(doc.at("z2_perm_mat"), obs_dim, obs_dim, snap.z2_perm_mat_, "z2_perm_mat");

  snap.action_parity_.resize(act_dim);
  read_finite_vector(doc.at("action_parity"), act_dim, snap.action_parity_.data(), "action_parity");

  const auto & layers = doc.at("actor_layers");
  if (!layers.is_array() || layers.empty())
  {
    throw std::runtime_error("horizon_policy actor_layers must be a non-empty array");
  }
  int expected_in = obs_dim;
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

  if (is_route_b)
  {
    snap.mode_ = doc.at("mode").get<std::string>();
    if (snap.mode_ != "route_b_pure_4d" && snap.mode_ != "route_b_hybrid_6d")
    {
      throw std::runtime_error("invalid Route B mode: " + snap.mode_);
    }
    snap.yaw_rate_consistency_mode_ = doc.value("yaw_rate_consistency_mode", std::string("derived_from_psi"));
    if (!valid_yaw_rate_consistency_mode(snap.yaw_rate_consistency_mode_))
    {
      throw std::runtime_error("invalid yaw_rate_consistency_mode in Route B snapshot");
    }
    const auto & wb = doc.at("weight_box");
    auto & box = snap.weight_box_;
    box.q_ct_min = wb.at("q_ct_min").get<double>();
    box.q_ct_max = wb.at("q_ct_max").get<double>();
    box.q_psi_min = wb.at("q_psi_min").get<double>();
    box.q_psi_max = wb.at("q_psi_max").get<double>();
    box.rd_min = wb.at("rd_min").get<double>();
    box.rd_max = wb.at("rd_max").get<double>();
    box.rho_eso_min = wb.at("rho_eso_min").get<double>();
    box.rho_eso_max = wb.at("rho_eso_max").get<double>();
    box.init_q_ct = wb.at("init_q_ct").get<double>();
    box.init_q_psi = wb.at("init_q_psi").get<double>();
    box.init_rd = wb.at("init_rd").get<double>();
    box.init_rho_eso = wb.at("init_rho_eso").get<double>();
    box.max_delta_action = wb.at("max_delta_action").get<double>();
    box.max_q_ct_to_q_psi_ratio = wb.value("max_q_ct_to_q_psi_ratio", 0.0);
    box.hybrid_delta_psi_scale = wb.value("hybrid_delta_psi_scale", box.hybrid_delta_psi_scale);
    box.hybrid_delta_n_scale = wb.value("hybrid_delta_n_scale", box.hybrid_delta_n_scale);
    box.d12_k_crab = wb.value("d12_k_crab", box.d12_k_crab);
    box.d12_k_kappa = wb.value("d12_k_kappa", box.d12_k_kappa);
    box.d12_psi_max_rad = wb.value("d12_psi_max_rad", box.d12_psi_max_rad);
    box.d12_lead_s = wb.value("d12_lead_s", box.d12_lead_s);
    box.frozen_lead_s = wb.value("frozen_lead_s", box.frozen_lead_s);
    if (!(box.q_ct_min > 0.0 && box.q_ct_min < box.q_ct_max) ||
        !(box.q_psi_min > 0.0 && box.q_psi_min < box.q_psi_max) ||
        !(box.rd_min > 0.0 && box.rd_min < box.rd_max) ||
        !(box.rho_eso_min >= 0.5 && box.rho_eso_min < box.rho_eso_max && box.rho_eso_max <= 1.0) ||
        !(box.max_delta_action > 0.0 && box.max_delta_action <= 2.0) ||
        !(std::isfinite(box.max_q_ct_to_q_psi_ratio) && box.max_q_ct_to_q_psi_ratio >= 0.0))
    {
      throw std::runtime_error("invalid Route B weight_box bounds");
    }
    snap.d12_k_crab_ = box.d12_k_crab;
    snap.d12_k_kappa_ = box.d12_k_kappa;
    snap.d12_psi_max_rad_ = box.d12_psi_max_rad;
    snap.d12_lead_s_ = box.d12_lead_s;
    snap.frozen_lead_s_ = box.frozen_lead_s;
    snap.min_rho_eso_ = box.rho_eso_min;
    snap.max_rho_eso_ = box.rho_eso_max;
    return snap;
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
    const Eigen::VectorXd & obs_norm_masked) const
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
  return predict_raw_action_dyn(Eigen::VectorXd(obs_raw));
}

Eigen::VectorXd HorizonPolicySnapshot::predict_raw_action_dyn(
    const Eigen::VectorXd & obs_raw) const
{
  if (obs_raw.size() != obs_dim_)
  {
    throw std::invalid_argument("horizon_policy obs_raw dimension mismatch");
  }
  const Eigen::VectorXd norm =
      ((obs_raw - obs_mean_).array() / (obs_var_.array() + epsilon_).sqrt())
          .cwiseMax(-clip_obs_)
          .cwiseMin(clip_obs_)
          .matrix();
  const Eigen::VectorXd obs_c = norm.cwiseProduct(se2_mask_);
  const Eigen::VectorXd obs_m = z2_perm_mat_.transpose() * obs_c;
  const Eigen::VectorXd mean_c = mlp_forward(obs_c);
  const Eigen::VectorXd mean_m = mlp_forward(obs_m);
  const Eigen::VectorXd mean = 0.5 * (mean_c + mean_m.cwiseProduct(action_parity_));
  if (output_squash_ == "tanh")
  {
    return mean.array().tanh().matrix();
  }
  return mean.cwiseMax(-1.0).cwiseMin(1.0);
}

HorizonShapingAction HorizonPolicySnapshot::step_route_b_action(
    const Eigen::VectorXd & raw_act,
    const usv_mpc::Vector6d & state6,
    const TrustDiagnostics & diag,
    double kappa_ahead,
    WeightModulationState & state) const
{
  if (!is_route_b_)
  {
    throw std::logic_error("step_route_b_action called on non-Route-B snapshot");
  }
  const double base_delta_psi = analytic_base_delta_psi(state6, diag, kappa_ahead, true);
  return state.step(raw_act, mode_, base_delta_psi);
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

namespace
{
double log_encode(double val, double lo, double hi) noexcept
{
  const double mid = 0.5 * (std::log(lo) + std::log(hi));
  const double half = 0.5 * (std::log(hi) - std::log(lo));
  return std::clamp((std::log(val) - mid) / half, -1.0, 1.0);
}

double log_decode(double a, double lo, double hi) noexcept
{
  const double ac = std::clamp(a, -1.0, 1.0);
  const double mid = 0.5 * (std::log(lo) + std::log(hi));
  const double half = 0.5 * (std::log(hi) - std::log(lo));
  return std::exp(mid + ac * half);
}

double lin_encode(double val, double lo, double hi) noexcept
{
  const double mid = 0.5 * (lo + hi);
  const double half = 0.5 * (hi - lo);
  return std::clamp((val - mid) / half, -1.0, 1.0);
}

double lin_decode(double a, double lo, double hi) noexcept
{
  const double ac = std::clamp(a, -1.0, 1.0);
  const double mid = 0.5 * (lo + hi);
  const double half = 0.5 * (hi - lo);
  return mid + ac * half;
}

double f32_clip20(double v) noexcept
{
  const float fv = static_cast<float>(v);
  const float clamped = std::max(-20.0f, std::min(20.0f, fv));
  return static_cast<double>(clamped);
}

double f32_clip10(double v) noexcept
{
  const float fv = static_cast<float>(v);
  const float clamped = std::max(-10.0f, std::min(10.0f, fv));
  return static_cast<double>(clamped);
}
}  // namespace

Eigen::Vector4d WeightBoxConfig::init_weight_action() const noexcept
{
  return Eigen::Vector4d(
      log_encode(init_q_ct, q_ct_min, q_ct_max),
      log_encode(init_q_psi, q_psi_min, q_psi_max),
      log_encode(init_rd, rd_min, rd_max),
      lin_encode(init_rho_eso, rho_eso_min, rho_eso_max));
}

void WeightBoxConfig::decode_weights(
    const Eigen::Vector4d & a_w,
    double & q_ct,
    double & q_psi,
    double & rd,
    double & rho_eso) const noexcept
{
  q_ct = log_decode(a_w[0], q_ct_min, q_ct_max);
  q_psi = log_decode(a_w[1], q_psi_min, q_psi_max);
  if (max_q_ct_to_q_psi_ratio > 0.0)
  {
    const double min_q_psi = q_ct / max_q_ct_to_q_psi_ratio;
    if (q_psi < min_q_psi)
    {
      q_psi = std::min(q_psi_max, min_q_psi);
    }
  }
  rd = log_decode(a_w[2], rd_min, rd_max);
  rho_eso = lin_decode(a_w[3], rho_eso_min, rho_eso_max);
}

WeightModulationState::WeightModulationState(const WeightBoxConfig & box)
    : box_(box), eff_a_(box.init_weight_action())
{
}

Eigen::Vector4d WeightModulationState::reset()
{
  eff_a_ = box_.init_weight_action();
  return eff_a_;
}

HorizonShapingAction WeightModulationState::step(
    const Eigen::VectorXd & raw_action,
    const std::string & mode,
    double base_delta_psi)
{
  if (raw_action.size() < 4)
  {
    throw std::invalid_argument("Route B weight action requires at least 4 elements");
  }
  Eigen::Vector4d target_w;
  for (int i = 0; i < 4; ++i) target_w[i] = std::clamp(raw_action[i], -1.0, 1.0);
  for (int i = 0; i < 4; ++i)
  {
    const double delta = std::clamp(target_w[i] - eff_a_[i], -box_.max_delta_action, box_.max_delta_action);
    eff_a_[i] = std::clamp(eff_a_[i] + delta, -1.0, 1.0);
  }
  double q_ct = 85.0, q_psi = 60.0, rd = 0.75, rho_eso = 0.98;
  box_.decode_weights(eff_a_, q_ct, q_psi, rd, rho_eso);

  double delta_psi = std::clamp(base_delta_psi, -0.35, 0.35);
  double delta_n = 0.0;
  if (mode == "route_b_hybrid_6d" && raw_action.size() >= 6)
  {
    const double a4 = std::clamp(raw_action[4], -1.0, 1.0);
    const double a5 = std::clamp(raw_action[5], -1.0, 1.0);
    delta_psi = std::clamp(delta_psi + box_.hybrid_delta_psi_scale * a4, -0.35, 0.35);
    delta_n = std::clamp(box_.hybrid_delta_n_scale * a5, -0.25, 0.25);
  }
  HorizonShapingAction out;
  out.delta_psi_rad = delta_psi;
  out.delta_beta_gp = 0.0;
  out.rho_eso = rho_eso;
  out.delta_lead_s = box_.d12_lead_s - box_.frozen_lead_s;
  out.delta_n_m = delta_n;
  out.delta_r_radps = 0.0;
  out.stage_kappa_gain = 0.0;
  out.has_cost_weights = true;
  out.q_ct = q_ct;
  out.q_psi = q_psi;
  out.rd = rd;
  return out;
}

ObsV4HistoryBuffer::ObsV4HistoryBuffer(int window, int window_v5)
    : window_(std::max(1, window)),
      window_v5_(std::max(1, window_v5)),
      v5_maxlen_(std::max(std::max(1, window) + 2, std::max(1, window_v5) + 3))
{
}

void ObsV4HistoryBuffer::reset()
{
  u_hist_.clear();
  eps0_hist_.clear();
  wbr_hist_.clear();
  vr_hist_.clear();
  ect_hist_.clear();
  wb_hist_.clear();
}

void ObsV4HistoryBuffer::push(
    const Eigen::Vector2d & u_applied,
    double v_meas,
    double r_meas,
    double e_ct,
    double w_bu,
    double w_bv)
{
  push_v5(u_applied, v_meas, r_meas, e_ct, w_bu, w_bv, Eigen::Vector3d::Zero(), 0.0);
}

void ObsV4HistoryBuffer::push_v5(
    const Eigen::Vector2d & u_applied,
    double v_meas,
    double r_meas,
    double e_ct,
    double w_bu,
    double w_bv,
    const Eigen::Vector3d & eps0,
    double w_br)
{
  u_hist_.push_back(u_applied);
  while (static_cast<int>(u_hist_.size()) > v5_maxlen_) u_hist_.pop_front();
  eps0_hist_.push_back(eps0);
  while (static_cast<int>(eps0_hist_.size()) > v5_maxlen_) eps0_hist_.pop_front();
  wbr_hist_.push_back(w_br);
  while (static_cast<int>(wbr_hist_.size()) > v5_maxlen_) wbr_hist_.pop_front();
  vr_hist_.push_back(Eigen::Vector2d(v_meas, r_meas));
  while (static_cast<int>(vr_hist_.size()) > window_ + 1) vr_hist_.pop_front();
  ect_hist_.push_back(e_ct);
  while (static_cast<int>(ect_hist_.size()) > window_ + 1) ect_hist_.pop_front();
  wb_hist_.push_back(Eigen::Vector2d(w_bu, w_bv));
  while (static_cast<int>(wb_hist_.size()) > window_ + 1) wb_hist_.pop_front();
}

Eigen::Matrix<double, kObsV4ExtraDim, 1> ObsV4HistoryBuffer::compute_extra_16(
    double e_ct,
    double e_lag,
    const Eigen::Vector4d & eff_weight_action,
    double kappa_now,
    double kappa_ahead) const
{
  double tv_rms = 0.0;
  double jerk_rms = 0.0;
  double flip_rate = 0.0;
  std::vector<Eigen::Vector2d> du;
  if (u_hist_.size() >= 2)
  {
    const std::size_t n_diff = u_hist_.size() - 1;
    const std::size_t start = (n_diff > static_cast<std::size_t>(window_))
        ? (n_diff - static_cast<std::size_t>(window_)) : 0;
    double sq_sum = 0.0;
    for (std::size_t i = start; i < n_diff; ++i)
    {
      const Eigen::Vector2d d = u_hist_[i + 1] - u_hist_[i];
      du.push_back(d);
      sq_sum += d[0] * d[0] + d[1] * d[1];
    }
    tv_rms = std::sqrt(sq_sum / static_cast<double>(2 * du.size()));
  }
  if (du.size() >= 2)
  {
    double j_sq = 0.0;
    int flips = 0;
    const std::size_t m = du.size() - 1;
    for (std::size_t i = 0; i < m; ++i)
    {
      const Eigen::Vector2d dd = du[i + 1] - du[i];
      j_sq += dd[0] * dd[0] + dd[1] * dd[1];
      if (du[i][0] * du[i + 1][0] < -1e-4) ++flips;
      if (du[i][1] * du[i + 1][1] < -1e-4) ++flips;
    }
    jerk_rms = std::sqrt(j_sq / static_cast<double>(2 * m));
    flip_rate = static_cast<double>(flips) / static_cast<double>(2 * m);
  }

  double vr_jitter = 0.0;
  if (vr_hist_.size() >= 2)
  {
    const std::size_t n_diff = vr_hist_.size() - 1;
    const std::size_t start = (n_diff > static_cast<std::size_t>(window_))
        ? (n_diff - static_cast<std::size_t>(window_)) : 0;
    double sq_sum = 0.0;
    std::size_t cnt = 0;
    for (std::size_t i = start; i < n_diff; ++i)
    {
      const Eigen::Vector2d d = vr_hist_[i + 1] - vr_hist_[i];
      const double dr_scaled = 2.0 * d[1];
      sq_sum += d[0] * d[0] + dr_scaled * dr_scaled;
      ++cnt;
    }
    vr_jitter = std::sqrt(sq_sum / static_cast<double>(2 * cnt));
  }

  double ect_abs_mean = std::abs(e_ct);
  if (!ect_hist_.empty())
  {
    const std::size_t start = (ect_hist_.size() > static_cast<std::size_t>(window_))
        ? (ect_hist_.size() - static_cast<std::size_t>(window_)) : 0;
    double sum = 0.0;
    for (std::size_t i = start; i < ect_hist_.size(); ++i) sum += std::abs(ect_hist_[i]);
    ect_abs_mean = sum / static_cast<double>(ect_hist_.size() - start);
  }
  const double delta_ect = (ect_hist_.size() >= 2)
      ? (ect_hist_.back() - ect_hist_[ect_hist_.size() - 2]) : 0.0;

  double wb_mag = 0.0;
  if (!wb_hist_.empty())
  {
    const std::size_t start = (wb_hist_.size() > static_cast<std::size_t>(window_))
        ? (wb_hist_.size() - static_cast<std::size_t>(window_)) : 0;
    double sum = 0.0;
    for (std::size_t i = start; i < wb_hist_.size(); ++i) sum += wb_hist_[i].norm();
    wb_mag = sum / static_cast<double>(wb_hist_.size() - start);
  }
  double delta_w_bu = 0.0;
  double delta_w_bv = 0.0;
  if (wb_hist_.size() >= 2)
  {
    const Eigen::Vector2d dw = wb_hist_.back() - wb_hist_[wb_hist_.size() - 2];
    delta_w_bu = dw[0];
    delta_w_bv = dw[1];
  }

  Eigen::Matrix<double, kObsV4ExtraDim, 1> extra;
  extra[0] = f32_clip20(e_ct / 0.25);
  extra[1] = f32_clip20(e_lag / 0.50);
  extra[2] = f32_clip20(eff_weight_action[0]);
  extra[3] = f32_clip20(eff_weight_action[1]);
  extra[4] = f32_clip20(eff_weight_action[2]);
  extra[5] = f32_clip20(eff_weight_action[3]);
  extra[6] = f32_clip20(tv_rms / 5.0);
  extra[7] = f32_clip20(jerk_rms / 5.0);
  extra[8] = f32_clip20(flip_rate);
  extra[9] = f32_clip20(vr_jitter / 0.25);
  extra[10] = f32_clip20(ect_abs_mean / 0.25);
  extra[11] = f32_clip20(delta_ect / 0.10);
  extra[12] = f32_clip20(wb_mag / 10.0);
  extra[13] = f32_clip20(delta_w_bu / 5.0);
  extra[14] = f32_clip20(delta_w_bv / 5.0);
  extra[15] = f32_clip20(std::abs(kappa_ahead - kappa_now) / 0.25);
  return extra;
}

Eigen::Matrix<double, kObsV5ExtraDim, 1> ObsV4HistoryBuffer::compute_v5_delay_8() const
{
  Eigen::Matrix<double, kObsV5ExtraDim, 1> vals = Eigen::Matrix<double, kObsV5ExtraDim, 1>::Zero();
  const int k_len = static_cast<int>(
      std::min({u_hist_.size(), eps0_hist_.size(), wbr_hist_.size()}));
  if (k_len >= 4)
  {
    const int j0 = std::max(3, k_len - window_v5_);
    const int n_j = k_len - j0;
    double num_u0 = 0.0, den_u0 = 0.0;
    double num_r0 = 0.0, den_r0 = 0.0;
    double num_r1 = 0.0, den_r1 = 0.0;
    double num_asym = 0.0, den_asym = 0.0;
    double e_sq_sum = 0.0;

    std::vector<Eigen::Vector3d> e_sc;
    e_sc.reserve(static_cast<std::size_t>(n_j));
    for (int j = j0; j < k_len; ++j)
    {
      const std::size_t sj = static_cast<std::size_t>(j);
      const Eigen::Vector3d & eps = eps0_hist_[sj];
      const double e_u = eps[0] / 0.05;
      const double e_v = eps[1] / 0.05;
      const double e_r = eps[2] / 0.05;
      e_sc.emplace_back(e_u, e_v, e_r);
      e_sq_sum += e_u * e_u + e_v * e_v + e_r * e_r;

      const Eigen::Vector2d & u1 = u_hist_[sj - 1];
      const Eigen::Vector2d & u2 = u_hist_[sj - 2];
      const Eigen::Vector2d & u3 = u_hist_[sj - 3];
      const double df0 = ((u1[0] + u1[1]) - (u2[0] + u2[1])) / 10.0;
      const double dt0 = ((u1[1] - u1[0]) - (u2[1] - u2[0])) / 10.0;
      const double dt1 = ((u2[1] - u2[0]) - (u3[1] - u3[0])) / 10.0;
      const double f_cm = (u1[0] + u1[1]) / 20.0;

      num_u0 += e_u * df0;
      den_u0 += df0 * df0;
      num_r0 += e_r * dt0;
      den_r0 += dt0 * dt0;
      num_r1 += e_r * dt1;
      den_r1 += dt1 * dt1;
      num_asym += (wbr_hist_[sj] / 2.0) * f_cm;
      den_asym += f_cm * f_cm;
    }

    vals[0] = num_u0 / (den_u0 + 0.25);
    vals[1] = num_r0 / (den_r0 + 0.25);
    vals[2] = num_r1 / (den_r1 + 0.25);
    vals[3] = num_asym / (den_asym + 0.25);
    vals[4] = std::sqrt(e_sq_sum / static_cast<double>(3 * n_j));

    if (n_j >= 2)
    {
      int flips = 0;
      double ac_num = 0.0;
      double ac_den = 0.0;
      for (int i = 0; i + 1 < n_j; ++i)
      {
        const Eigen::Vector3d & ep0 = eps0_hist_[static_cast<std::size_t>(j0 + i)];
        const Eigen::Vector3d & ep1 = eps0_hist_[static_cast<std::size_t>(j0 + i + 1)];
        for (int c = 0; c < 3; ++c)
        {
          if (ep0[c] * ep1[c] < -1e-6) ++flips;
        }
        ac_num += e_sc[static_cast<std::size_t>(i)].dot(e_sc[static_cast<std::size_t>(i + 1)]);
        ac_den += e_sc[static_cast<std::size_t>(i)].squaredNorm();
      }
      vals[5] = static_cast<double>(flips) / static_cast<double>(3 * (n_j - 1));
      vals[6] = ac_num / (ac_den + 0.25);

      const int u_start = std::max(0, k_len - window_v5_ - 1);
      std::vector<Eigen::Vector2d> du_w;
      for (int i = u_start; i + 1 < k_len; ++i)
      {
        du_w.push_back(
            u_hist_[static_cast<std::size_t>(i + 1)] - u_hist_[static_cast<std::size_t>(i)]);
      }
      if (du_w.size() >= 2)
      {
        double du_num = 0.0;
        double du_den = 0.0;
        for (std::size_t i = 0; i + 1 < du_w.size(); ++i)
        {
          du_num += du_w[i].dot(du_w[i + 1]);
          du_den += du_w[i].squaredNorm();
        }
        vals[7] = du_num / (du_den + 1.0);
      }
    }
  }
  for (int i = 0; i < kObsV5ExtraDim; ++i)
  {
    vals[i] = f32_clip10(vals[i]);
  }
  return vals;
}

Eigen::Matrix<double, kObsV4ExtraDim + kObsV5ExtraDim, 1> ObsV4HistoryBuffer::compute_extra_24(
    double e_ct,
    double e_lag,
    const Eigen::Vector4d & eff_weight_action,
    double kappa_now,
    double kappa_ahead) const
{
  Eigen::Matrix<double, kObsV4ExtraDim + kObsV5ExtraDim, 1> out;
  out.head<kObsV4ExtraDim>() = compute_extra_16(e_ct, e_lag, eff_weight_action, kappa_now, kappa_ahead);
  out.tail<kObsV5ExtraDim>() = compute_v5_delay_8();
  return out;
}

std::pair<double, double> compute_path_geometry_errors(
    const usv_mpc::Vector6d & state6,
    const ReferenceCache & cache,
    int prog_idx) noexcept
{
  if (cache.empty()) return {0.0, 0.0};
  const int n = static_cast<int>(cache.size());
  const std::size_t idx = static_cast<std::size_t>(std::clamp(prog_idx, 0, n - 1));
  const double dx = state6[0] - cache.xs[idx];
  const double dy = state6[1] - cache.ys[idx];
  const double c_p = std::cos(cache.psis[idx]);
  const double s_p = std::sin(cache.psis[idx]);
  const double e_lag = c_p * dx + s_p * dy;
  const double e_ct = -s_p * dx + c_p * dy;
  return {e_ct, e_lag};
}

Eigen::Matrix<double, kObsV4Dim, 1> compose_observation_v4(
    const usv_mpc::Vector6d & state6,
    const ReferenceCache & cache,
    int prog_idx,
    const Eigen::Vector2d & prev_thrust,
    const TrustDiagnostics & diag,
    const Eigen::Vector3d & gp_step_res,
    ObsV4HistoryBuffer & hist,
    const Eigen::Vector4d & eff_weight_action,
    const std::array<double, kLookaheadDim> & lookahead)
{
  const auto obs_v3 = compose_observation_v3(
      state6, cache, prog_idx, prev_thrust, diag, gp_step_res, lookahead);
  const auto [e_ct, e_lag] = compute_path_geometry_errors(state6, cache, prog_idx);
  const double psi = state6[2];
  const double c_psi = std::cos(psi);
  const double s_psi = std::sin(psi);
  const double w_bu = c_psi * diag.force_world[0] + s_psi * diag.force_world[1];
  const double w_bv = -s_psi * diag.force_world[0] + c_psi * diag.force_world[1];
  hist.push(prev_thrust, state6[4], state6[5], e_ct, w_bu, w_bv);
  const std::size_t idx = static_cast<std::size_t>(
      std::clamp(prog_idx, 0, static_cast<int>(cache.size()) - 1));
  const auto extra16 = hist.compute_extra_16(
      e_ct, e_lag, eff_weight_action, cache.kappas[idx], cache.kappa_ahead[idx]);
  Eigen::Matrix<double, kObsV4Dim, 1> out;
  out.head<kObsV3Dim>() = obs_v3;
  out.tail<kObsV4ExtraDim>() = extra16;
  return out;
}

Eigen::Matrix<double, kObsV5Dim, 1> compose_observation_v5(
    const usv_mpc::Vector6d & state6,
    const ReferenceCache & cache,
    int prog_idx,
    const Eigen::Vector2d & prev_thrust,
    const TrustDiagnostics & diag,
    const Eigen::Vector3d & gp_step_res,
    ObsV4HistoryBuffer & hist,
    const Eigen::Vector4d & eff_weight_action,
    const std::array<double, kLookaheadDim> & lookahead)
{
  const auto obs_v3 = compose_observation_v3(
      state6, cache, prog_idx, prev_thrust, diag, gp_step_res, lookahead);
  const auto [e_ct, e_lag] = compute_path_geometry_errors(state6, cache, prog_idx);
  const double psi = state6[2];
  const double c_psi = std::cos(psi);
  const double s_psi = std::sin(psi);
  const double w_bu = c_psi * diag.force_world[0] + s_psi * diag.force_world[1];
  const double w_bv = -s_psi * diag.force_world[0] + c_psi * diag.force_world[1];
  hist.push_v5(prev_thrust, state6[4], state6[5], e_ct, w_bu, w_bv, diag.last_eps0, diag.moment_r);
  const std::size_t idx = static_cast<std::size_t>(
      std::clamp(prog_idx, 0, static_cast<int>(cache.size()) - 1));
  const auto extra24 = hist.compute_extra_24(
      e_ct, e_lag, eff_weight_action, cache.kappas[idx], cache.kappa_ahead[idx]);
  Eigen::Matrix<double, kObsV5Dim, 1> out;
  out.head<kObsV3Dim>() = obs_v3;
  out.tail<kObsV4ExtraDim + kObsV5ExtraDim>() = extra24;
  return out;
}

}  // namespace p1_horizon
