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
    const Json steps = Json::parse(std::cin);
    p1_dob::WorldFrameDobConfig config;
    config.enabled = true;
    p1_dob::WorldFrameDob dob(usv_mpc::HydroParams{}, config);
    Json results = Json::array();
    for (const auto & step : steps)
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
      const auto res = dob.stage_velocity_residual(step.at("query_psi").get<double>(), dt);
      results.push_back({{"updated", updated}, {"updates", dob.updates()},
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
