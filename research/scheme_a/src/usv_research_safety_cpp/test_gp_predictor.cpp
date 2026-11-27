// Copyright 2026 USV Developer
// SPDX-License-Identifier: MIT

#include <gtest/gtest.h>

#include <array>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string>

#include <openssl/evp.h>
#include <nlohmann/json.hpp>
#include "gp_predictor.hpp"

namespace
{

class TestBinaryHasher
{
public:
  TestBinaryHasher() : ctx_(EVP_MD_CTX_new())
  {
    EVP_DigestInit_ex(ctx_, EVP_sha256(), nullptr);
  }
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

std::string make_signed_snapshot_json(
    const std::string & id_override = "unit_test_gp", double y_std_scale = 0.04,
    double distance_threshold = 4.5)
{
  const nlohmann::json zm = {{-0.5, 0.0, 0.0, -0.5, -0.5}, {0.5, 0.1, -0.1, 0.5, 0.5}};
  const nlohmann::json ls = {1.2, 1.5, 1.0, 2.0, 2.0};
  const nlohmann::json am = {0.02, -0.015};
  const nlohmann::json lm = {{2.0, 0.0}, {-0.5, 2.1}};
  const nlohmann::json lb = {{0.8, 0.0}, {-0.2, 0.85}};
  nlohmann::json ch = {
      {"output_name", "delta_u_residual"},
      {"output_unit", "m/s"},
      {"M", 2},
      {"signal_std", 0.5},
      {"lengthscales", ls},
      {"noise_std", 0.05},
      {"y_std_scale", y_std_scale},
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
  const nlohmann::json xs = {0.25, 0.125, 0.125, 3.0, 3.0};
  const nlohmann::json fmin = {0.0, -0.4, -0.4, -5.0, -6.0};
  const nlohmann::json fmax = {1.2, 0.4, 0.4, 18.0, 15.0};
  const nlohmann::json clips = {{-0.35, 0.35}, {-0.35, 0.35}, {-0.35, 0.35}};

  nlohmann::json body = {
      {"schema", p1_gp::kExpectedSnapshotSchema},
      {"snapshot_id", id_override},
      {"nominal_model_hash", "nom_hash_1"},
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
          {"feature_q01", {0.05, -0.35, -0.35, -3.0, -3.0}},
          {"feature_q99", {1.1, 0.35, 0.35, 16.0, 16.0}},
          {"ood_max_nearest_std_dist", distance_threshold},
      }},
      {"residual_clip_bounds", clips},
      {"channels", {ch, ch2, ch3}},
      {"offline_metrics", nlohmann::json::object()},
  };
  TestBinaryHasher h;
  h.str0(p1_gp::kExpectedSnapshotSchema);
  h.str0(id_override);
  h.str0("nom_hash_1");
  h.str0(p1_gp::kExpectedCodegenLayout);
  h.u32(5);
  h.u32(3);
  h.u32(4);
  h.f64(0.2);
  for (const auto & v : xm) h.f64(v.get<double>());
  for (const auto & v : xs) h.f64(v.get<double>());
  for (const auto & v : fmin) h.f64(v.get<double>());
  for (const auto & v : fmax) h.f64(v.get<double>());
  h.f64(distance_threshold);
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
    h.f64(y_std_scale);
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
  return body.dump();
}

void expect_same_bits(const p1_gp::GpPrediction & lhs, const p1_gp::GpPrediction & rhs)
{
  for (std::size_t c = 0; c < lhs.mean.size(); ++c)
  {
    EXPECT_EQ(std::memcmp(&lhs.mean[c], &rhs.mean[c], sizeof(double)), 0);
    EXPECT_EQ(std::memcmp(&lhs.raw_mean[c], &rhs.raw_mean[c], sizeof(double)), 0);
    EXPECT_EQ(std::memcmp(&lhs.std[c], &rhs.std[c], sizeof(double)), 0);
    EXPECT_EQ(std::memcmp(&lhs.latent_std[c], &rhs.latent_std[c], sizeof(double)), 0);
  }
  EXPECT_EQ(std::memcmp(&lhs.nearest_std_dist, &rhs.nearest_std_dist, sizeof(double)), 0);
  EXPECT_EQ(lhs.ood, rhs.ood);
  EXPECT_EQ(lhs.clipped, rhs.clipped);
  EXPECT_EQ(lhs.fallback_zero, rhs.fallback_zero);
}

}  // namespace

TEST(GpPredictor, ParsesValidSnapshotPredictsAndEnforcesOodClip)
{
  const auto model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot_json(), "nom_hash_1");
  EXPECT_FALSE(model.is_zero_fallback());

  const auto p_in = model.predict({0.6, 0.0, 0.0, 6.0, 6.0});
  EXPECT_FALSE(p_in.ood);
  EXPECT_FALSE(p_in.fallback_zero);
  for (int c = 0; c < 3; ++c)
  {
    EXPECT_TRUE(std::isfinite(p_in.mean[c]));
    EXPECT_GT(p_in.std[c], 0.0);
  }

  // Far out-of-distribution input must set ood=true and zero-fallback mean.
  const auto p_ood = model.predict({5.0, 2.0, 2.0, 40.0, -40.0});
  EXPECT_TRUE(p_ood.ood);
  EXPECT_TRUE(p_ood.fallback_zero);
  EXPECT_DOUBLE_EQ(p_ood.mean[0], 0.0);
  EXPECT_DOUBLE_EQ(p_ood.mean[1], 0.0);
  EXPECT_DOUBLE_EQ(p_ood.mean[2], 0.0);
}

TEST(GpPredictor, MeanOnlyPreservesPredictionAndOodWithoutVariance)
{
  for (const double scale : {0.04, 0.0})
  {
    const auto model = p1_gp::GpResidualModel::from_json_string(
        make_signed_snapshot_json("mean_only", scale));
    const std::array<double, 5> queries[] = {
        {0.6, 0.0, 0.0, 6.0, 6.0}, {5.0, 2.0, 2.0, 40.0, -40.0}};
    for (const auto & z : queries)
    {
      const auto full = model.predict(z);
      const auto mean_only = model.predict(z, true, true, false);
      EXPECT_EQ(mean_only.mean, full.mean);
      EXPECT_EQ(mean_only.raw_mean, full.raw_mean);
      EXPECT_EQ(mean_only.ood, full.ood);
      EXPECT_EQ(mean_only.clipped, full.clipped);
      EXPECT_EQ(mean_only.fallback_zero, full.fallback_zero);
      EXPECT_DOUBLE_EQ(mean_only.nearest_std_dist, full.nearest_std_dist);
      for (std::size_t c = 0; c < mean_only.std.size(); ++c)
      {
        EXPECT_GT(full.std[c], 0.0);
        EXPECT_DOUBLE_EQ(mean_only.std[c], 0.0);
        EXPECT_DOUBLE_EQ(mean_only.latent_std[c], 0.0);
      }
    }
  }
}

TEST(GpPredictor, RejectsTamperedDigestAndMismatchedNominalHash)
{
  const auto valid_str = make_signed_snapshot_json();
  EXPECT_THROW(
      p1_gp::GpResidualModel::from_json_string(valid_str, "wrong_nominal_hash"),
      std::runtime_error);

  auto doc = nlohmann::json::parse(valid_str);
  doc["snapshot_id"] = "tampered_id";
  EXPECT_THROW(
      p1_gp::GpResidualModel::from_json_string(doc.dump()),
      std::runtime_error);
}

TEST(GpPredictor, RejectsSnapshotWithReorderedFeaturesOrChannels)
{
  const auto valid = nlohmann::json::parse(make_signed_snapshot_json());
  auto doc = valid;
  std::swap(doc["feature_names"][3], doc["feature_names"][4]);
  EXPECT_THROW(p1_gp::GpResidualModel::from_json_string(doc.dump()), std::runtime_error);
  doc = valid;
  std::swap(doc["channels"][1], doc["channels"][2]);
  EXPECT_THROW(p1_gp::GpResidualModel::from_json_string(doc.dump()), std::runtime_error);
}

TEST(GpPredictor, DefaultOptionsMatchLegacyBits)
{
  const auto model = p1_gp::GpResidualModel::from_json_string(make_signed_snapshot_json());
  for (const std::array<double, 5> z : {
      std::array<double, 5>{0.6, 0.0, 0.0, 6.0, 6.0},
      std::array<double, 5>{5.0, 2.0, 2.0, 40.0, -40.0},
      std::array<double, 5>{0.6, std::numeric_limits<double>::quiet_NaN(), 0.0, 6.0, 6.0}})
  {
    expect_same_bits(model.predict(z), model.predict(z, p1_gp::GpPredictOptions{}));
    expect_same_bits(model.predict(z, false, false, false),
                     model.predict(z, p1_gp::GpPredictOptions{false, false, false}));
  }
}

TEST(GpPredictor, ReflectionAveragesRawPredictionsAndPreservesParity)
{
  const auto model = p1_gp::GpResidualModel::from_json_string(make_signed_snapshot_json());
  std::mt19937 rng(82);
  std::uniform_real_distribution<double> uniform(-1.0, 1.0);
  for (const bool smooth : {false, true})
  {
    p1_gp::GpPredictOptions options;
    options.symmetrize_z2 = true;
    options.smooth_ood = smooth;
    for (int i = 0; i < 256; ++i)
    {
      const std::array<double, 5> z{
          0.6 + uniform(rng), 0.5 * uniform(rng), 0.5 * uniform(rng),
          6.0 + 20.0 * uniform(rng), 6.0 + 20.0 * uniform(rng)};
      const std::array<double, 5> mirror{z[0], -z[1], -z[2], z[4], z[3]};
      const auto p = model.predict(z, options);
      const auto reflected = model.predict(mirror, options);
      const auto raw = model.predict(z, false, false);
      const auto raw_mirror = model.predict(mirror, false, false);
      for (std::size_t c = 0; c < p.mean.size(); ++c)
      {
        const double parity = c == 0 ? 1.0 : -1.0;
        EXPECT_NEAR(p.raw_mean[c], 0.5 * (raw.raw_mean[c] + parity * raw_mirror.raw_mean[c]), 1e-15);
        const double total_var = 0.5 * (
            raw.std[c] * raw.std[c] + raw_mirror.std[c] * raw_mirror.std[c]);
        const double latent_var = 0.5 * (
            raw.latent_std[c] * raw.latent_std[c] + raw_mirror.latent_std[c] * raw_mirror.latent_std[c]);
        EXPECT_NEAR(p.std[c], std::sqrt(total_var), 1e-15);
        EXPECT_NEAR(p.latent_std[c], std::sqrt(latent_var), 1e-15);
        EXPECT_EQ(p.raw_mean[c], parity * reflected.raw_mean[c]);
        EXPECT_EQ(p.mean[c], parity * reflected.mean[c]);
        EXPECT_EQ(p.std[c], reflected.std[c]);
        EXPECT_EQ(p.latent_std[c], reflected.latent_std[c]);
      }
      EXPECT_EQ(p.nearest_std_dist, std::min(raw.nearest_std_dist, raw_mirror.nearest_std_dist));
      EXPECT_EQ(p.nearest_std_dist, reflected.nearest_std_dist);
      EXPECT_EQ(p.ood, reflected.ood);
      EXPECT_EQ(p.clipped, reflected.clipped);
      EXPECT_EQ(p.fallback_zero, reflected.fallback_zero);
    }
  }
}

TEST(GpPredictor, SmoothConfidenceHasFlatEndpointsAtDistanceAndBoxLimits)
{
  const auto distance_model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot_json("distance_ramp", 0.04, 1.0));
  const auto box_model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot_json("box_ramp", 0.04, 100.0));
  for (const bool box : {false, true})
  {
    const auto & model = box ? box_model : distance_model;
    p1_gp::GpPredictOptions options;
    options.smooth_ood = true;
    const auto predict = [&](double t) {
        return model.predict(
            box ? std::array<double, 5>{1.2 + 0.3 * t, 0.0, 0.0, 4.5, 4.5} :
            std::array<double, 5>{0.475, -(0.75 + 0.25 * t) * 0.125, 0.0, 4.5, 4.5},
            options);
      };
    const auto weight = [](const p1_gp::GpPrediction & pred) {
        EXPECT_NE(pred.raw_mean[0], 0.0);
        return pred.mean[0] / pred.raw_mean[0];
      };
    const auto inner = predict(0.0);
    const auto outer = predict(1.0);
    EXPECT_EQ(weight(inner), 1.0);
    EXPECT_FALSE(inner.ood);
    EXPECT_EQ(weight(outer), 0.0);
    EXPECT_TRUE(outer.ood);
    EXPECT_TRUE(outer.fallback_zero);
    double previous = 1.0;
    for (int i = 1; i <= 20; ++i)
    {
      const double t = i / 20.0;
      const double current = weight(predict(t));
      EXPECT_LT(current, previous);
      EXPECT_NEAR(current, 1.0 - t * t * (3.0 - 2.0 * t), 1e-14);
      previous = current;
    }
    const double h = 1e-5;
    EXPECT_NEAR((weight(predict(h)) - weight(inner)) / h, 0.0, 4e-5);
    EXPECT_NEAR((weight(outer) - weight(predict(1.0 - h))) / h, 0.0, 4e-5);
    EXPECT_NEAR(predict(1.0 - h).mean[0], predict(1.0 + h).mean[0], 1e-11);
    options.smooth_ood_inner_ratio = std::numeric_limits<double>::quiet_NaN();
    EXPECT_NEAR(weight(predict(0.5)), 0.5, 1e-14);
    options.ood_fallback_zero = false;
    const auto no_fallback = predict(1.0);
    EXPECT_EQ(no_fallback.mean, no_fallback.raw_mean);
    EXPECT_TRUE(no_fallback.ood);
    EXPECT_FALSE(no_fallback.fallback_zero);
  }
}

TEST(GpPredictor, HardBoxUsesExpandedBoundsAtFloatingPointEdges)
{
  const auto model = p1_gp::GpResidualModel::from_json_string(
      make_signed_snapshot_json("hard_box", 0.04, 100.0));
  const double edge = 0.4 + (0.4 - (-0.4)) * 0.25;
  const double outside = std::nextafter(edge, std::numeric_limits<double>::infinity());
  for (const bool symmetrize : {false, true})
  {
    p1_gp::GpPredictOptions options;
    options.symmetrize_z2 = symmetrize;
    EXPECT_FALSE(model.predict({0.6, edge, 0.0, 6.0, 6.0}, options).ood);
    EXPECT_TRUE(model.predict({0.6, outside, 0.0, 6.0, 6.0}, options).ood);
    // Only the port-side expanded box admits 21 N.
    EXPECT_FALSE(model.predict({0.6, 0.0, 0.0, 21.0, 6.0}, options).ood);
    EXPECT_EQ(model.predict({0.6, 0.0, 0.0, 6.0, 21.0}, options).ood, !symmetrize);
  }
}
