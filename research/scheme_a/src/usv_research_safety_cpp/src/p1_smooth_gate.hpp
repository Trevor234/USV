#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <stdexcept>

#include <Eigen/Core>

namespace p1_smooth_gate
{
struct SmoothGateConfig
{
  bool enabled = false;
  double kappa_lo = 0.02, kappa_hi = 0.08;
  double cte_lo = 0.015, cte_hi = 0.06;
  double psi_lo = 0.02, psi_hi = 0.10;
  double gp_std_lo = 0.04, gp_std_hi = 0.12;
  double gp_min_scale = 0.0;
  std::int64_t near_stages = 5;
};

inline bool valid_bounds(double lo, double hi)
{
  return std::isfinite(lo) && std::isfinite(hi) && 0.0 <= lo && lo < hi;
}

inline bool valid_config(const SmoothGateConfig & cfg)
{
  return valid_bounds(cfg.kappa_lo, cfg.kappa_hi) &&
         valid_bounds(cfg.cte_lo, cfg.cte_hi) && valid_bounds(cfg.psi_lo, cfg.psi_hi) &&
         valid_bounds(cfg.gp_std_lo, cfg.gp_std_hi) &&
         0.0 <= cfg.gp_min_scale && cfg.gp_min_scale <= 1.0 && cfg.near_stages >= 0;
}

inline double smoothstep_c1(double x, double lo, double hi)
{
  if (!std::isfinite(x) || !valid_bounds(lo, hi)) {
    throw std::invalid_argument("invalid smoothstep input or bounds");
  }
  if (x <= lo) return 0.0;
  if (x >= hi) return 1.0;
  const double t = (x - lo) / (hi - lo);
  return t * t * (3.0 - 2.0 * t);
}

inline double compute_smooth_gate_weight(
    const Eigen::Ref<const Eigen::Matrix<double, 6, 1>> & x0,
    const Eigen::Ref<const Eigen::MatrixXd> & ref,
    double stage0_std_rms, const SmoothGateConfig & cfg)
{
  if (!cfg.enabled) return 1.0;
  if (!valid_config(cfg) || ref.rows() != 6 || ref.cols() == 0) {
    throw std::invalid_argument("invalid PPO smooth gate configuration or reference shape");
  }
  double kappa_near = 0.0;
  const auto last = std::min<std::int64_t>(cfg.near_stages, ref.cols() - 1);
  for (Eigen::Index k = 0; k <= last; ++k) {
    const double speed = ref(3, k), yaw_rate = ref(5, k);
    if (!std::isfinite(speed) || !std::isfinite(yaw_rate)) {
      throw std::invalid_argument("nonfinite PPO smooth gate reference");
    }
    kappa_near = std::max(kappa_near, std::abs(yaw_rate) / std::max(std::abs(speed), 0.1));
  }
  const double dx = x0(0) - ref(0, 0), dy = x0(1) - ref(1, 0), psi_ref = ref(2, 0);
  const double dpsi = x0(2) - psi_ref;
  const double e_ct = std::abs(-std::sin(psi_ref) * dx + std::cos(psi_ref) * dy);
  const double e_psi = std::abs(std::atan2(std::sin(dpsi), std::cos(dpsi)));
  const double g_kappa = smoothstep_c1(kappa_near, cfg.kappa_lo, cfg.kappa_hi);
  const double g_cte = smoothstep_c1(e_ct, cfg.cte_lo, cfg.cte_hi);
  const double g_psi = smoothstep_c1(e_psi, cfg.psi_lo, cfg.psi_hi);
  const double g_geom = 1.0 - (1.0 - g_kappa) * (1.0 - g_cte) * (1.0 - g_psi);
  const double g_conf = 1.0 - (1.0 - cfg.gp_min_scale) *
    smoothstep_c1(stage0_std_rms, cfg.gp_std_lo, cfg.gp_std_hi);
  return g_geom * g_conf;
}
}  // namespace p1_smooth_gate
