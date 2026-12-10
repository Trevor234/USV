// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <iostream>
#include <limits>

#include <nlohmann/json.hpp>

#include "p1_gp_trust_gate.hpp"
#include "plant/p1_plant_model_loader.hpp"

namespace
{
using Json = nlohmann::json;

// JSON has no NaN literal. Null represents an invalid observation component.
double number_or_nan(const Json & value)
{
  return value.is_null() ? std::numeric_limits<double>::quiet_NaN() : value.get<double>();
}

template<int N>
Eigen::Matrix<double, N, 1> vector_from_json(const Json & values)
{
  if (!values.is_array() || values.size() != N) throw std::invalid_argument("wrong vector shape");
  Eigen::Matrix<double, N, 1> result;
  for (int i = 0; i < N; ++i) result[i] = number_or_nan(values[i]);
  return result;
}

Json vector_json(const Eigen::Vector3d & vector)
{
  return {vector[0], vector[1], vector[2]};
}

template<typename Observer>
Json wrench_json(const Observer & observer)
{
  const auto force = observer.force_world();
  return {force[0], force[1], observer.moment_r()};
}
}  // namespace

int main()
{
  try
  {
    const auto input = Json::parse(std::cin);
    const auto settings = input.value("config", Json::object());
    const auto dob_settings = input.value("dob_config", Json::object());
    p1_gp_trust::GpTrustGateConfig config;
    config.enabled = settings.value("enabled", config.enabled);
    config.alpha_max = settings.value("alpha_max", config.alpha_max);
    config.d0 = settings.value("d0", config.d0);
    config.s_score = settings.value("s_score", config.s_score);
    config.tau0 = settings.value("tau0", config.tau0);
    config.alpha_beta = settings.value("alpha_beta", config.alpha_beta);
    config.beta_min = settings.value("beta_min", config.beta_min);
    config.beta_init = settings.value("beta_init", config.beta_init);
    config.score_clip = settings.value("score_clip", config.score_clip);
    config.sigma_u = settings.value("sigma_u", config.sigma_u);
    config.sigma_v = settings.value("sigma_v", config.sigma_v);
    config.sigma_r = settings.value("sigma_r", config.sigma_r);
    config.gamma_d = settings.value("gamma_d", config.gamma_d);
    config.alpha_min_wrench = settings.value("alpha_min_wrench", config.alpha_min_wrench);
    config.f_ref_n = settings.value("f_ref_n", config.f_ref_n);
    config.m_ref_nm = settings.value("m_ref_nm", config.m_ref_nm);
    p1_dob::WorldFrameDobConfig dob_config;
    dob_config.enabled = dob_settings.value("enabled", dob_config.enabled);
    dob_config.pole_force = dob_settings.value("pole_force", dob_config.pole_force);
    dob_config.pole_moment = dob_settings.value("pole_moment", dob_config.pole_moment);
    dob_config.max_force_n = dob_settings.value("max_force_n", dob_config.max_force_n);
    dob_config.max_moment_nm = dob_settings.value("max_moment_nm", dob_config.max_moment_nm);
    dob_config.max_innov_force_n = dob_settings.value("max_innov_force_n", dob_config.max_innov_force_n);
    dob_config.max_innov_moment_nm = dob_settings.value("max_innov_moment_nm", dob_config.max_innov_moment_nm);
    dob_config.min_dt_s = dob_settings.value("min_dt_s", dob_config.min_dt_s);
    dob_config.max_dt_s = dob_settings.value("max_dt_s", dob_config.max_dt_s);
    dob_config.compensate_delay_prediction = dob_settings.value("compensate_delay_prediction", dob_config.compensate_delay_prediction);
    dob_config.filter_velocity_for_mpc = dob_settings.value("filter_velocity_for_mpc", dob_config.filter_velocity_for_mpc);
    usv_mpc::HydroParams hydro;
    p1_plant::apply_hydro_overrides(hydro, input.value("hydro", Json::object()));
    p1_gp_trust::DualHypothesisGpTrustGate gate(hydro, dob_config, config);
    Json results = Json::array();
    for (const auto & step : input.at("steps"))
    {
      if (step.value("reset", false)) gate.reset();
      const auto dt = number_or_nan(step.at("dt"));
      const bool updated = gate.update(
        vector_from_json<6>(step.at("prev")), vector_from_json<2>(step.at("command")),
        vector_from_json<6>(step.at("curr")), vector_from_json<3>(step.at("gp")), dt);
      results.push_back({
        {"updated", updated}, {"updates", gate.updates()},
        {"has_velocity_estimate", gate.has_velocity_estimate()},
        {"beta_gp", gate.beta_gp()}, {"score", gate.score()}, {"j0", gate.j0()}, {"j1", gate.j1()},
        {"d2", gate.last_d2()}, {"delta", gate.last_delta()},
        {"nu_hat", vector_json(gate.filtered_velocity())}, {"wrench", wrench_json(gate)},
        {"residual", vector_json(gate.stage_velocity_residual(number_or_nan(step.at("query_psi")), dt))},
        {"wrench_no_gp", wrench_json(gate.dob_no_gp())},
        {"wrench_with_gp", wrench_json(gate.dob_with_gp())},
      });
    }
    std::cout << results.dump() << '\n';
  }
  catch (const std::exception & error)
  {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
