// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <stdexcept>

#include "usv_nmpc/usv_model_dynamic.hpp"

namespace p1_dob
{

struct WorldFrameDobConfig
{
  bool enabled = false;
  double alpha_force = 0.15;
  double alpha_moment = 0.15;
  double max_force_n = 8.0;
  double max_moment_nm = 2.0;
  double max_innov_force_n = 15.0;
  double max_innov_moment_nm = 4.0;
  double min_dt_s = 0.05;
  double max_dt_s = 0.5;
  bool compensate_delay_prediction = true;
};

class WorldFrameDob
{
public:
  explicit WorldFrameDob(
      const usv_mpc::HydroParams & hydro = {}, const WorldFrameDobConfig & config = {})
  : hydro_(hydro), config_(config),
    m11_(hydro.mass - hydro.Xu_dot), m22_(hydro.mass - hydro.Yv_dot),
    m23_(hydro.mass * hydro.xg - hydro.Yr_dot), m32_(hydro.mass * hydro.xg - hydro.Nv_dot),
    m33_(hydro.Iz - hydro.Nr_dot), det2_(m22_ * m33_ - m23_ * m32_)
  {
    if (enabled() &&
        (!(config_.alpha_force >= 0.0 && config_.alpha_force <= 1.0) ||
         !(config_.alpha_moment >= 0.0 && config_.alpha_moment <= 1.0) ||
         !nonnegative(config_.max_force_n) || !nonnegative(config_.max_moment_nm) ||
         !nonnegative(config_.max_innov_force_n) || !nonnegative(config_.max_innov_moment_nm) ||
         !(config_.min_dt_s > 0.0 && config_.min_dt_s <= config_.max_dt_s &&
           std::isfinite(config_.max_dt_s)) ||
         !std::isfinite(m11_) || !std::isfinite(det2_) || m11_ == 0.0 || det2_ == 0.0))
    {
      throw std::invalid_argument("invalid world-frame DOB configuration or mass matrix");
    }
  }

  bool update(
      const usv_mpc::Vector6d & prev_state, const Eigen::Vector2d & prev_control,
      const usv_mpc::Vector6d & curr_state, const Eigen::Vector3d & gp_residual_prev,
      double dt_s)
  {
    if (!enabled() || !std::isfinite(dt_s) || dt_s < config_.min_dt_s ||
        dt_s > config_.max_dt_s || !prev_state.allFinite() || !prev_control.allFinite() ||
        !curr_state.allFinite() || !gp_residual_prev.allFinite())
    {
      return false;
    }
    const auto nominal = usv_mpc::USVDynamicModel(dt_s, 4, hydro_).forward(prev_state, prev_control);
    const Eigen::Vector3d e = curr_state.tail<3>() - (nominal.tail<3>() + gp_residual_prev);
    const double f_u = m11_ * e(0) / dt_s;
    const double f_v = (m22_ * e(1) + m23_ * e(2)) / dt_s;
    double moment = (m32_ * e(1) + m33_ * e(2)) / dt_s;
    const double c = std::cos(prev_state(2));
    const double s = std::sin(prev_state(2));
    double fx = c * f_u - s * f_v;
    double fy = s * f_u + c * f_v;
    if (!std::isfinite(std::hypot(fx, fy)) || !std::isfinite(moment)) return false;

    clamp_force(fx, fy, config_.max_innov_force_n);
    moment = std::clamp(moment, -config_.max_innov_moment_nm, config_.max_innov_moment_nm);
    fx_world_ = (1.0 - config_.alpha_force) * fx_world_ + config_.alpha_force * fx;
    fy_world_ = (1.0 - config_.alpha_force) * fy_world_ + config_.alpha_force * fy;
    moment_r_ = (1.0 - config_.alpha_moment) * moment_r_ + config_.alpha_moment * moment;
    clamp_force(fx_world_, fy_world_, config_.max_force_n);
    moment_r_ = std::clamp(moment_r_, -config_.max_moment_nm, config_.max_moment_nm);
    ++updates_;
    return true;
  }

  Eigen::Vector3d stage_velocity_residual(double psi_rad, double dt_s) const
  {
    if (!enabled() || !std::isfinite(psi_rad) || !std::isfinite(dt_s) || dt_s <= 0.0)
    {
      return Eigen::Vector3d::Zero();
    }
    const double c = std::cos(psi_rad);
    const double s = std::sin(psi_rad);
    const double f_u = c * fx_world_ + s * fy_world_;
    const double f_v = -s * fx_world_ + c * fy_world_;
    return {dt_s * f_u / m11_,
            dt_s * (m33_ * f_v - m23_ * moment_r_) / det2_,
            dt_s * (-m32_ * f_v + m22_ * moment_r_) / det2_};
  }

  void reset()
  {
    fx_world_ = fy_world_ = moment_r_ = 0.0;
    updates_ = 0;
  }

  bool enabled() const { return config_.enabled; }
  Eigen::Vector2d force_world() const { return {fx_world_, fy_world_}; }
  double moment_r() const { return moment_r_; }
  std::uint64_t updates() const { return updates_; }
  const WorldFrameDobConfig & config() const { return config_; }

private:
  static bool nonnegative(double v) { return std::isfinite(v) && v >= 0.0; }

  static void clamp_force(double & fx, double & fy, double limit)
  {
    const double norm = std::hypot(fx, fy);
    if (norm > limit)
    {
      const double scale = limit / norm;
      fx *= scale;
      fy *= scale;
    }
  }

  usv_mpc::HydroParams hydro_;
  WorldFrameDobConfig config_;
  double m11_, m22_, m23_, m32_, m33_, det2_;
  double fx_world_ = 0.0, fy_world_ = 0.0, moment_r_ = 0.0;
  std::uint64_t updates_ = 0;
};

}  // namespace p1_dob
