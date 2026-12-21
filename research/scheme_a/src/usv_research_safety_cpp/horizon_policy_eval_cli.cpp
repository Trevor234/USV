// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT
//
// Stdin/stdout JSON harness for C++/Python parity checks and single-threaded Release
// micro-benchmarking of p1_horizon::HorizonPolicySnapshot and reference shaping.
#include <algorithm>
#include <chrono>
#include <cmath>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "p1_gp_snapshot.hpp"
#include "p1_horizon_policy.hpp"
#include "p1_world_dob.hpp"
#include "usv_nmpc/p1_input_core.hpp"

namespace
{
using Json = nlohmann::json;

template<int N>
Eigen::Matrix<double, N, 1> vec_from_json(const Json & arr, const char * name)
{
  if (!arr.is_array() || static_cast<int>(arr.size()) != N)
  {
    throw std::invalid_argument(std::string("invalid vector shape for ") + name);
  }
  Eigen::Matrix<double, N, 1> out;
  for (int i = 0; i < N; ++i) out[i] = arr.at(static_cast<std::size_t>(i)).get<double>();
  return out;
}

template<int N>
Json vec_to_json(const Eigen::Matrix<double, N, 1> & vec)
{
  Json arr = Json::array();
  for (int i = 0; i < N; ++i) arr.push_back(vec[i]);
  return arr;
}

Json dyn_vec_to_json(const Eigen::VectorXd & vec)
{
  Json arr = Json::array();
  for (int i = 0; i < vec.size(); ++i) arr.push_back(vec[i]);
  return arr;
}

p1_horizon::TrustDiagnostics trust_from_json(const Json & j)
{
  p1_horizon::TrustDiagnostics d;
  d.force_world = vec_from_json<2>(j.at("force_world"), "force_world");
  d.moment_r = j.at("moment_r").get<double>();
  d.beta_gp = j.value("beta_gp", 0.5);
  d.score = j.value("score", 0.0);
  d.last_r0 = j.value("last_r0", 0.0);
  d.last_r1 = j.value("last_r1", 0.0);
  d.last_d2 = j.value("last_d2", 0.0);
  d.last_eps0 = vec_from_json<3>(j.at("last_eps0"), "last_eps0");
  return d;
}

usv_mpc::ReferenceInput ref_input_from_json(const Json & input)
{
  usv_mpc::ReferenceInput ref;
  if (input.contains("path") && !input.at("path").is_null())
  {
    for (const auto & row : input.at("path"))
    {
      ref.path.push_back({row.at(0).get<double>(), row.at(1).get<double>(), row.at(2).get<double>()});
    }
  }
  if (input.contains("profile") && !input.at("profile").is_null())
  {
    for (const auto & row : input.at("profile"))
    {
      ref.profile.push_back({
          row.at(0).get<double>(), row.at(1).get<double>(),
          row.at(2).get<double>(), row.at(3).get<double>()});
    }
    if (!ref.profile.empty())
    {
      ref.path_stamp = {1, 0};
      ref.profile_stamp = {1, 0};
    }
  }
  return ref;
}

Json latency_stats(std::vector<double> samples_us)
{
  if (samples_us.empty()) return Json::object();
  std::sort(samples_us.begin(), samples_us.end());
  double sum = 0.0;
  for (double v : samples_us) sum += v;
  const std::size_t n = samples_us.size();
  const std::size_t p99_idx = std::min(n - 1, static_cast<std::size_t>(std::floor(0.99 * (n - 1))));
  return {
      {"iters", n},
      {"mean_us", sum / static_cast<double>(n)},
      {"p50_us", samples_us[n / 2]},
      {"p99_us", samples_us[p99_idx]},
      {"max_us", samples_us.back()},
  };
}
}  // namespace

int main()
{
  try
  {
    const auto input = Json::parse(std::cin);
    const auto snap = p1_horizon::HorizonPolicySnapshot::from_json_file(
        input.at("snapshot_file").get<std::string>(),
        input.value("expected_sha256", std::string()));
    const auto cfg = snap.horizon_config();
    const auto ref_input = ref_input_from_json(input);
    const auto cache = p1_horizon::ReferenceCache::build(ref_input);

    Json out;
    out["sha256"] = snap.sha256();
    out["mode"] = snap.mode();
    out["obs_dim"] = snap.obs_dim();
    out["action_dim"] = snap.action_dim();

    int running_prog = 0;
    p1_horizon::ObsV4HistoryBuffer v4_hist(
        p1_horizon::kHistoryWindowTicks, snap.history_window_v5_ticks());
    p1_horizon::WeightModulationState v4_wstate(snap.weight_box());
    if (snap.is_route_b()) v4_wstate.reset();
    Json steps_out = Json::array();
    if (input.contains("steps"))
    {
      for (const auto & st : input.at("steps"))
      {
        Json rec;
        Eigen::VectorXd obs = Eigen::VectorXd::Zero(snap.obs_dim());
        int prog_idx = st.value("prog_idx", -1);
        double kappa_ahead = st.value("kappa_ahead", 0.0);

        if (st.contains("obs_80") && !st.at("obs_80").is_null())
        {
          obs = vec_from_json<p1_horizon::kObsV5Dim>(st.at("obs_80"), "obs_80");
          const auto direct_raw = snap.predict_raw_action_dyn(obs);
          rec["direct_raw_action"] = dyn_vec_to_json(direct_raw);
        }
        else if (st.contains("obs_72") && !st.at("obs_72").is_null())
        {
          obs = vec_from_json<p1_horizon::kObsV4Dim>(st.at("obs_72"), "obs_72");
          const auto direct_raw = snap.predict_raw_action_dyn(obs);
          rec["direct_raw_action"] = dyn_vec_to_json(direct_raw);
        }
        else if (st.contains("obs_56") && !st.at("obs_56").is_null())
        {
          obs = vec_from_json<p1_horizon::kObsV3Dim>(st.at("obs_56"), "obs_56");
          const auto direct_raw = snap.predict_raw_action_dyn(obs);
          rec["direct_raw_action"] = dyn_vec_to_json(direct_raw);
        }

        if (st.contains("state6") && !st.at("state6").is_null())
        {
          const auto state6 = vec_from_json<6>(st.at("state6"), "state6");
          const auto prev_u = vec_from_json<2>(st.at("prev_thrust"), "prev_thrust");
          const auto diag = trust_from_json(st.at("trust_diag"));
          const auto gp_res = vec_from_json<3>(st.at("gp_step_res"), "gp_step_res");
          if (prog_idx < 0)
          {
            prog_idx = p1_horizon::advance_progress(cache, state6[0], state6[1], running_prog);
          }
          running_prog = prog_idx;
          if (!cache.empty() && !st.contains("kappa_ahead"))
          {
            kappa_ahead = cache.kappa_ahead[static_cast<std::size_t>(prog_idx)];
          }
          if (!cache.empty())
          {
            if (snap.is_obs_v5())
            {
              const auto obs80 = p1_horizon::compose_observation_v5(
                  state6, cache, prog_idx, prev_u, diag, gp_res, v4_hist, v4_wstate.eff_a());
              obs = obs80;
              rec["obs_80"] = vec_to_json<p1_horizon::kObsV5Dim>(obs80);
            }
            else if (snap.is_route_b())
            {
              const auto obs72 = p1_horizon::compose_observation_v4(
                  state6, cache, prog_idx, prev_u, diag, gp_res, v4_hist, v4_wstate.eff_a());
              obs = obs72;
              rec["obs_72"] = vec_to_json<p1_horizon::kObsV4Dim>(obs72);
            }
            else
            {
              const auto obs56 = p1_horizon::compose_observation_v3(
                  state6, cache, prog_idx, prev_u, diag, gp_res);
              obs = obs56;
              rec["obs_56"] = vec_to_json<p1_horizon::kObsV3Dim>(obs56);
            }
          }
          rec["prog_idx"] = prog_idx;
          rec["kappa_ahead"] = kappa_ahead;

          const auto raw_act = snap.predict_raw_action_dyn(obs);
          const auto act = snap.is_route_b()
              ? snap.step_route_b_action(raw_act, state6, diag, kappa_ahead, v4_wstate)
              : snap.raw_to_horizon_action(raw_act, state6, diag, kappa_ahead);
          const double dt = st.value("dt", 0.2);
          const int offset = st.value("offset", 2);
          const double base_lead_s = st.value("base_lead_s", 0.26);
          const double eff_lead = act.effective_lead_s(base_lead_s, offset, dt, cfg);
          const double eff_rho = act.effective_rho_eso(cfg);

          rec["raw_action"] = dyn_vec_to_json(raw_act);
          rec["horizon_action"] = {
              {"delta_psi_rad", act.delta_psi_rad},
              {"delta_beta_gp", act.delta_beta_gp},
              {"rho_eso", act.rho_eso},
              {"delta_lead_s", act.delta_lead_s},
              {"delta_n_m", act.delta_n_m},
              {"delta_r_radps", act.delta_r_radps},
              {"stage_kappa_gain", act.stage_kappa_gain},
              {"effective_lead_s", eff_lead},
              {"effective_rho_eso", eff_rho},
              {"has_cost_weights", act.has_cost_weights},
              {"q_ct", act.q_ct},
              {"q_psi", act.q_psi},
              {"rd", act.rd},
          };

          if (!ref_input.path.empty())
          {
            usv_mpc::ReferenceOptions ref_opts;
            ref_opts.projection_mode = st.value("projection_mode", std::string("polyline_time"));
            ref_opts.lead_s = eff_lead;
            Eigen::MatrixXd ref_mat = usv_mpc::build_frozen_reference(
                state6, ref_input, 20, dt, offset, st.value("cruise", 0.6), ref_opts, nullptr);
            p1_horizon::shape_and_unwrap_reference(
                ref_mat, state6[2], act, cfg, ref_opts.projection_mode == "polyline_time", dt);
            Json rows = Json::array();
            for (int r = 0; r < ref_mat.rows(); ++r)
            {
              Json row = Json::array();
              for (int c = 0; c < ref_mat.cols(); ++c) row.push_back(ref_mat(r, c));
              rows.push_back(std::move(row));
            }
            rec["ref"] = std::move(rows);
          }
        }
        steps_out.push_back(std::move(rec));
      }
    }
    out["steps"] = std::move(steps_out);

    if (input.contains("eso_decay_check") && !input.at("eso_decay_check").is_null())
    {
      const auto & ec = input.at("eso_decay_check");
      p1_dob::WorldFrameDobConfig dob_cfg;
      dob_cfg.enabled = true;
      auto dob = p1_dob::WorldFrameDob::from_wrench_estimate(
          usv_mpc::HydroParams{},
          {ec.at("force_world").at(0).get<double>(),
           ec.at("force_world").at(1).get<double>(),
           ec.at("moment_r").get<double>()},
          dob_cfg);
      const p1_gp::GpResidualModel zero_gp{};
      const double rho_eso = ec.at("rho_eso").get<double>();
      const double psi = ec.at("state_psi").get<double>();
      const double dt = ec.value("dt", 0.2);
      const auto & res_in = ec.at("residuals_in");
      Json res_out = Json::array();
      for (int k = 0; k < static_cast<int>(res_in.size()); ++k)
      {
        const Eigen::Vector3d r_in = vec_from_json<3>(res_in.at(static_cast<std::size_t>(k)), "residual");
        const double eso_scale = std::pow(rho_eso, k);
        const auto combined = p1_gp_snap::add_dob_residual(zero_gp, r_in, dob, psi, dt, eso_scale);
        res_out.push_back(vec_to_json<3>(combined));
      }
      out["eso_decay_residuals"] = std::move(res_out);
    }

    const int bench_iters = input.value("benchmark_iters", 0);
    if (bench_iters > 0 && !cache.empty() && input.contains("steps") && !input.at("steps").empty())
    {
      const auto & s0 = input.at("steps").at(0);
      const auto state6 = vec_from_json<6>(s0.at("state6"), "bench.state6");
      const auto prev_u = vec_from_json<2>(s0.at("prev_thrust"), "bench.prev_thrust");
      const auto diag = trust_from_json(s0.at("trust_diag"));
      const auto gp_res = vec_from_json<3>(s0.at("gp_step_res"), "bench.gp_step_res");
      const double dt = s0.value("dt", 0.2);
      const int offset = s0.value("offset", 2);
      const double base_lead_s = s0.value("base_lead_s", 0.26);
      const double cruise = s0.value("cruise", 0.6);
      p1_horizon::ObsV4HistoryBuffer bench_hist(
          p1_horizon::kHistoryWindowTicks, snap.history_window_v5_ticks());
      p1_horizon::WeightModulationState bench_wstate(snap.weight_box());
      if (snap.is_route_b()) bench_wstate.reset();
      const Eigen::VectorXd obs0 = snap.is_obs_v5()
          ? Eigen::VectorXd(p1_horizon::compose_observation_v5(
                state6, cache, 0, prev_u, diag, gp_res, bench_hist, bench_wstate.eff_a()))
          : (snap.is_route_b()
              ? Eigen::VectorXd(p1_horizon::compose_observation_v4(
                    state6, cache, 0, prev_u, diag, gp_res, bench_hist, bench_wstate.eff_a()))
              : Eigen::VectorXd(p1_horizon::compose_observation_v3(
                    state6, cache, 0, prev_u, diag, gp_res)));

      // Warmup
      double checksum = 0.0;
      for (int i = 0; i < 100; ++i)
      {
        const auto a = snap.predict_raw_action_dyn(obs0);
        checksum += a[0];
      }

      std::vector<double> mlp_us;
      mlp_us.reserve(static_cast<std::size_t>(bench_iters));
      for (int i = 0; i < bench_iters; ++i)
      {
        const auto t0 = std::chrono::steady_clock::now();
        const auto a = snap.predict_raw_action_dyn(obs0);
        const auto t1 = std::chrono::steady_clock::now();
        checksum += a[0];
        mlp_us.push_back(std::chrono::duration<double, std::micro>(t1 - t0).count());
      }

      std::vector<double> pipe_us;
      pipe_us.reserve(static_cast<std::size_t>(bench_iters));
      for (int i = 0; i < bench_iters; ++i)
      {
        const auto t0 = std::chrono::steady_clock::now();
        const int prog = p1_horizon::advance_progress(cache, state6[0], state6[1], 0);
        Eigen::VectorXd obs;
        p1_horizon::HorizonShapingAction act;
        if (snap.is_obs_v5())
        {
          obs = p1_horizon::compose_observation_v5(
              state6, cache, prog, prev_u, diag, gp_res, bench_hist, bench_wstate.eff_a());
          const auto raw = snap.predict_raw_action_dyn(obs);
          act = snap.step_route_b_action(
              raw, state6, diag, cache.kappa_ahead[static_cast<std::size_t>(prog)], bench_wstate);
        }
        else if (snap.is_route_b())
        {
          obs = p1_horizon::compose_observation_v4(
              state6, cache, prog, prev_u, diag, gp_res, bench_hist, bench_wstate.eff_a());
          const auto raw = snap.predict_raw_action_dyn(obs);
          act = snap.step_route_b_action(
              raw, state6, diag, cache.kappa_ahead[static_cast<std::size_t>(prog)], bench_wstate);
        }
        else
        {
          obs = p1_horizon::compose_observation_v3(state6, cache, prog, prev_u, diag, gp_res);
          const auto raw = snap.predict_raw_action_dyn(obs);
          act = snap.raw_to_horizon_action(
              raw, state6, diag, cache.kappa_ahead[static_cast<std::size_t>(prog)]);
        }
        usv_mpc::ReferenceOptions ref_opts;
        ref_opts.projection_mode = "polyline_time";
        ref_opts.lead_s = act.effective_lead_s(base_lead_s, offset, dt, cfg);
        auto ref_mat = usv_mpc::build_frozen_reference(
            state6, ref_input, 20, dt, offset, cruise, ref_opts, nullptr);
        p1_horizon::shape_and_unwrap_reference(ref_mat, state6[2], act, cfg, true, dt);
        const auto t1 = std::chrono::steady_clock::now();
        checksum += ref_mat(2, 0) + (act.has_cost_weights ? act.q_ct * 1e-6 : 0.0);
        pipe_us.push_back(std::chrono::duration<double, std::micro>(t1 - t0).count());
      }

      out["benchmark"] = {
          {"mlp_only", latency_stats(std::move(mlp_us))},
          {"full_pipeline", latency_stats(std::move(pipe_us))},
          {"checksum", checksum},
      };
    }

    std::cout << out.dump() << '\n';
    return 0;
  }
  catch (const std::exception & err)
  {
    std::cerr << err.what() << '\n';
    return 1;
  }
}
