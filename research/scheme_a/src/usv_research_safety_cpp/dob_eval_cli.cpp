// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
#include <array>
#include <iostream>

#include <nlohmann/json.hpp>

#include "p1_world_dob.hpp"

int main()
{
  using Json = nlohmann::json;
  try
  {
    const Json input = Json::parse(std::cin);
    p1_dob::WorldFrameDobConfig config;
    config.enabled = input.is_array();  // Keep the original enabled-by-request array format.
    if (input.is_object())
    {
      const auto settings = input.value("config", Json::object());
      config.enabled = settings.value("enabled", config.enabled);
      config.pole_force = settings.value("pole_force", config.pole_force);
      config.pole_moment = settings.value("pole_moment", config.pole_moment);
      config.filter_velocity_for_mpc =
          settings.value("filter_velocity_for_mpc", config.filter_velocity_for_mpc);
    }
    p1_dob::WorldFrameDob dob(usv_mpc::HydroParams{}, config);
    Json results = Json::array();
    for (const auto & step : input.is_array() ? input : input.at("steps"))
    {
      const auto prev = step.at("prev").get<std::array<double, 6>>();
      const auto command = step.at("command").get<std::array<double, 2>>();
      const auto curr = step.at("curr").get<std::array<double, 6>>();
      const auto gp = step.at("gp").get<std::array<double, 3>>();
      const auto dt = step.at("dt").get<double>();
      const bool updated = dob.update(
          Eigen::Map<const usv_mpc::Vector6d>(prev.data()),
          Eigen::Map<const Eigen::Vector2d>(command.data()),
          Eigen::Map<const usv_mpc::Vector6d>(curr.data()),
          Eigen::Map<const Eigen::Vector3d>(gp.data()), dt);
      const auto force = dob.force_world();
      const auto nu_hat = dob.filtered_velocity();
      const auto res = dob.stage_velocity_residual(step.at("query_psi").get<double>(), dt);
      results.push_back({{"updated", updated}, {"updates", dob.updates()},
                         {"has_velocity_estimate", dob.has_velocity_estimate()},
                         {"nu_hat", {nu_hat[0], nu_hat[1], nu_hat[2]}},
                         {"wrench", {force[0], force[1], dob.moment_r()}},
                         {"residual", {res[0], res[1], res[2]}}});
    }
    std::cout << results.dump() << '\n';
  }
  catch (const std::exception & error)
  {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
