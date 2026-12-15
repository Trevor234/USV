// Copyright 2026 USV Developer
//
// Permission is hereby granted, free of charge, to any person obtaining a copy
// of this software and associated documentation files (the "Software"), to deal
// in the Software without restriction, including without limitation the rights
// to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
// copies of the Software, and to permit persons to whom the Software is
// furnished to do so, subject to the following conditions:
//
// The above copyright notice and this permission notice shall be included in
// all copies or substantial portions of the Software.
//
// THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
// IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
// FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
// THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
// LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
// FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
// IN THE SOFTWARE.

/**
 * @file fusion_capi.cpp
 * @brief 融合求解器的 C ABI 包装：只做参数搬运与异常翻译，不含任何 OCP 语义。
 *
 * 每个 handle 独占一个 AcadosBackend(Model::Dynamic) 实例；融合项（GP 残差、
 * PPO 首拍偏好）全部由 AcadosBackend::solve 实现，这里不重复。
 */

#include "usv_acados/fusion_capi.h"

#include <Eigen/Dense>

#include <cmath>
#include <cstdio>
#include <exception>
#include <new>
#include <string>

#include "usv_acados/acados_backend.hpp"

namespace
{

constexpr int kLegacyPGlobal = 30;
constexpr int kPGlobal = 31;
constexpr int kHydroLen = 19;
constexpr int kQLen = 6;
constexpr int kRLen = 2;
constexpr int kRdLen = 2;
constexpr int kQOffset = kHydroLen;
constexpr int kROffset = kQOffset + kQLen;
constexpr int kRdOffset = kROffset + kRLen;
constexpr int kQfOffset = kRdOffset + kRdLen;
constexpr double kRdSymTol = 1e-12;
constexpr int kN = 20;
constexpr int kCols = kN + 1;
constexpr double kDt = 0.2;

/// 线程内最近错误（研究/训练侧单线程调用；不是跨线程错误通道）。
thread_local std::string g_last_error;

using PredictionX = Eigen::Matrix<double, 6, kCols, Eigen::RowMajor>;
using PredictionU = Eigen::Matrix<double, 2, kN, Eigen::RowMajor>;

}  // namespace

struct FusionHandle
{
  usv_acados::AcadosBackend backend;
  Eigen::VectorXd base_p_global;
  Eigen::VectorXd active_p_global;
  Eigen::MatrixXd reference;
  Eigen::MatrixXd residuals;
  PredictionX prediction_x;
  PredictionU prediction_u;
  bool prediction_valid = false;

  FusionHandle(
    const Eigen::VectorXd & p_global, double lower, double upper,
    double max_delta)
  : backend(usv_acados::Model::Dynamic, make_problem(p_global, lower, upper, max_delta)),
    base_p_global(p_global),
    active_p_global(p_global),
    reference(Eigen::MatrixXd::Zero(6, kCols)),
    residuals(Eigen::MatrixXd::Zero(3, kCols))
  {
  }

  static usv_acados::Problem make_problem(
    const Eigen::VectorXd & p_global, double lower, double upper, double max_delta)
  {
    usv_acados::Problem problem;
    problem.N = kN;
    problem.dt = kDt;
    problem.p_global = p_global;
    problem.lower = Eigen::Vector2d::Constant(lower);
    problem.upper = Eigen::Vector2d::Constant(upper);
    problem.max_delta = Eigen::Vector2d::Constant(max_delta);
    return problem;
  }
};

namespace
{

int fail(const std::string & message)
{
  g_last_error = message;
  return 1;
}

/// 行主序缓冲 -> Eigen 列主序矩阵：按 (rows, cols) 行主序映射后逐元素拷贝，
/// 逻辑下标 (i, k) 保持为第 i 行第 k 列（拷贝即完成布局转换，不能再转置）。
void load_row_major(const double * src, int rows, int cols, Eigen::MatrixXd & dst)
{
  const Eigen::Map<const Eigen::Matrix<double, Eigen::Dynamic, Eigen::Dynamic,
    Eigen::RowMajor>> view(src, rows, cols);
  dst = view;
}

}  // namespace

extern "C" {

int p1_fusion_create(
  const double p_global[30], double lower, double upper, double max_delta,
  void ** out_handle)
{
  return p1_fusion_create_v2(p_global, kLegacyPGlobal, lower, upper, max_delta, out_handle);
}

int p1_fusion_create_v2(
  const double * p_global, int p_global_len, double lower, double upper, double max_delta,
  void ** out_handle)
{
  if (out_handle == nullptr) {
    return fail("p1_fusion_create: out_handle is NULL");
  }
  *out_handle = nullptr;
  if (p_global == nullptr) {
    return fail("p1_fusion_create: p_global is NULL");
  }
  if (p_global_len != kLegacyPGlobal && p_global_len != kPGlobal) {
    return fail("p1_fusion_create_v2: p_global_len must be 30 or 31");
  }
  if (!std::isfinite(lower) || !std::isfinite(upper) || !std::isfinite(max_delta) ||
    !(lower < upper) || !(max_delta > 0.0))
  {
    return fail("p1_fusion_create: 非法边界 (需要 lower<upper, max_delta>0)");
  }
  try {
    const Eigen::Map<const Eigen::VectorXd> input(p_global, p_global_len);
    if (!input.allFinite()) {
      return fail("p1_fusion_create: p_global 含非有限值");
    }
    Eigen::VectorXd p = Eigen::VectorXd::Zero(kPGlobal);
    p.head(p_global_len) = input;
    *out_handle = new FusionHandle(p, lower, upper, max_delta);
    return 0;
  } catch (const std::exception & exc) {
    return fail(std::string("p1_fusion_create: ") + exc.what());
  } catch (...) {
    return fail("p1_fusion_create: 未知异常");
  }
}

void p1_fusion_destroy(void * handle)
{
  delete static_cast<FusionHandle *>(handle);
}

int p1_fusion_solve(
  void * handle, const double state6[6], const double * ref_6x21_rowmajor,
  const double * res_3x21_rowmajor, const double q_pi[2], double lambda_pi,
  double out_u0[2], double * out_solve_ms)
{
  return p1_fusion_solve_v2(handle, state6, ref_6x21_rowmajor, nullptr,
           res_3x21_rowmajor, q_pi, lambda_pi, out_u0, out_solve_ms);
}

int p1_fusion_solve_v2(
  void * handle, const double state6[6], const double * ref_6x21_rowmajor,
  const double * chi_path_21, const double * res_3x21_rowmajor,
  const double q_pi[2], double lambda_pi, double out_u0[2], double * out_solve_ms)
{
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr) {
    return fail("p1_fusion_solve: handle is NULL");
  }
  self->prediction_valid = false;
  if (state6 == nullptr || ref_6x21_rowmajor == nullptr ||
    res_3x21_rowmajor == nullptr || q_pi == nullptr || out_u0 == nullptr)
  {
    return fail("p1_fusion_solve: NULL 输入/输出指针");
  }
  if (!std::isfinite(lambda_pi) || lambda_pi < 0.0) {
    return fail("p1_fusion_solve: lambda_pi 必须有限且 >= 0");
  }
  try {
    Eigen::Map<const Eigen::VectorXd> state(state6, 6);
    Eigen::Map<const Eigen::Vector2d> q(q_pi);
    if (!state.allFinite() || !q.allFinite()) {
      return fail("p1_fusion_solve: state/q_pi 含非有限值");
    }
    load_row_major(ref_6x21_rowmajor, 6, kCols, self->reference);
    load_row_major(res_3x21_rowmajor, 3, kCols, self->residuals);
    const auto & candidate = self->backend.solve(
      state, self->reference, self->residuals, q, lambda_pi, usv_acados::SolveHooks{}, chi_path_21);
    if (!candidate.finite) {
      return fail("p1_fusion_solve: 求解器未产出有限候选, status=" +
        std::to_string(candidate.status));
    }
    self->prediction_x = candidate.X_aug.topRows<6>();
    self->prediction_u = candidate.U;
    self->prediction_valid = true;
    out_u0[0] = candidate.U(0, 0);
    out_u0[1] = candidate.U(1, 0);
    if (out_solve_ms != nullptr) {
      *out_solve_ms = candidate.solver_time_ms;
    }
    return 0;
  } catch (const std::exception & exc) {
    return fail(std::string("p1_fusion_solve: ") + exc.what());
  } catch (...) {
    return fail("p1_fusion_solve: 未知异常");
  }
}

int p1_fusion_get_prediction(
  const FusionHandle * handle, double * out_x_6x21, double * out_u_2x20,
  char * error_buf, int error_buf_len)
{
  const char * error = nullptr;
  if (handle == nullptr) {
    error = "p1_fusion_get_prediction: handle is NULL";
  } else if (out_x_6x21 == nullptr || out_u_2x20 == nullptr) {
    error = "p1_fusion_get_prediction: output pointer is NULL";
  } else if (!handle->prediction_valid) {
    error = "p1_fusion_get_prediction: no valid prediction cached";
  }
  if (error_buf != nullptr && error_buf_len > 0) {
    std::snprintf(error_buf, static_cast<std::size_t>(error_buf_len), "%s", error ? error : "");
  }
  if (error != nullptr) {
    return 1;
  }
  Eigen::Map<PredictionX> x(out_x_6x21);
  Eigen::Map<PredictionU> u(out_u_2x20);
  x = handle->prediction_x;
  u = handle->prediction_u;
  return 0;
}

void p1_fusion_set_anchor(void * handle, const double anchor[2])
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr || anchor == nullptr) {
    g_last_error = "p1_fusion_set_anchor: handle/anchor is NULL";
    return;
  }
  try {
    Eigen::Map<const Eigen::Vector2d> a(anchor);
    if (!a.allFinite()) {
      g_last_error = "p1_fusion_set_anchor: anchor 含非有限值";
      return;
    }
    self->backend.set_anchor(a);
  } catch (const std::exception & exc) {
    g_last_error = std::string("p1_fusion_set_anchor: ") + exc.what();
  }
}

void p1_fusion_accept(void * handle, const double anchor[2])
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr || anchor == nullptr) {
    g_last_error = "p1_fusion_accept: handle/anchor is NULL";
    return;
  }
  try {
    Eigen::Map<const Eigen::Vector2d> a(anchor);
    if (!a.allFinite()) {
      g_last_error = "p1_fusion_accept: anchor 含非有限值";
      return;
    }
    self->backend.accept_candidate();
    self->backend.set_anchor(a);
  } catch (const std::exception & exc) {
    g_last_error = std::string("p1_fusion_accept: ") + exc.what();
  }
}

int p1_fusion_relinearize_candidate(void * handle)
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr || !self->prediction_valid) {
    return fail("p1_fusion_relinearize_candidate: no valid prediction");
  }
  try {
    self->backend.warmstart_from_candidate_unshifted();
    return 0;
  } catch (const std::exception & exc) {
    return fail(std::string("p1_fusion_relinearize_candidate: ") + exc.what());
  } catch (...) {
    return fail("p1_fusion_relinearize_candidate: unknown exception");
  }
}

int p1_fusion_update_cost_weights(
  void * handle, const double Q6[6], const double R2[2], const double Rd2[2],
  double Qf_scale)
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr) {
    return fail("p1_fusion_update_cost_weights: handle is NULL");
  }
  if (Q6 == nullptr || R2 == nullptr || Rd2 == nullptr) {
    return fail("p1_fusion_update_cost_weights: NULL weight pointer");
  }
  if (!std::isfinite(Qf_scale) || !(Qf_scale > 0.0)) {
    return fail("p1_fusion_update_cost_weights: Qf_scale must be finite and > 0");
  }
  for (int i = 0; i < kQLen; ++i) {
    if (!std::isfinite(Q6[i]) || !(Q6[i] > 0.0)) {
      return fail("p1_fusion_update_cost_weights: Q must be finite and > 0");
    }
  }
  for (int i = 0; i < kRLen; ++i) {
    if (!std::isfinite(R2[i]) || !(R2[i] > 0.0)) {
      return fail("p1_fusion_update_cost_weights: R must be finite and > 0");
    }
  }
  for (int i = 0; i < kRdLen; ++i) {
    if (!std::isfinite(Rd2[i]) || !(Rd2[i] > 0.0)) {
      return fail("p1_fusion_update_cost_weights: Rd must be finite and > 0");
    }
  }
  if (std::abs(Rd2[0] - Rd2[1]) > kRdSymTol) {
    return fail("p1_fusion_update_cost_weights: Rd must be port-starboard symmetric");
  }
  try {
    Eigen::VectorXd next = self->base_p_global;
    for (int i = 0; i < kQLen; ++i) {
      next[kQOffset + i] = Q6[i];
    }
    for (int i = 0; i < kRLen; ++i) {
      next[kROffset + i] = R2[i];
    }
    for (int i = 0; i < kRdLen; ++i) {
      next[kRdOffset + i] = Rd2[i];
    }
    next[kQfOffset] = Qf_scale;
    self->prediction_valid = false;
    const int rc = self->backend.update_p_global(next);
    if (rc != 0) {
      return fail("p1_fusion_update_cost_weights: update_p_global rc=" + std::to_string(rc));
    }
    self->active_p_global = next;
    return 0;
  } catch (const std::exception & exc) {
    return fail(std::string("p1_fusion_update_cost_weights: ") + exc.what());
  } catch (...) {
    return fail("p1_fusion_update_cost_weights: unknown exception");
  }
}

int p1_fusion_reset_cost_weights(void * handle)
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr) {
    return fail("p1_fusion_reset_cost_weights: handle is NULL");
  }
  try {
    self->prediction_valid = false;
    const int rc = self->backend.update_p_global(self->base_p_global);
    if (rc != 0) {
      return fail("p1_fusion_reset_cost_weights: update_p_global rc=" + std::to_string(rc));
    }
    self->active_p_global = self->base_p_global;
    return 0;
  } catch (const std::exception & exc) {
    return fail(std::string("p1_fusion_reset_cost_weights: ") + exc.what());
  } catch (...) {
    return fail("p1_fusion_reset_cost_weights: unknown exception");
  }
}

int p1_fusion_get_cost_weights(
  const FusionHandle * handle, double out_Q6[6], double out_R2[2], double out_Rd2[2],
  double * out_Qf_scale)
{
  g_last_error.clear();
  if (handle == nullptr) {
    return fail("p1_fusion_get_cost_weights: handle is NULL");
  }
  if (out_Q6 == nullptr || out_R2 == nullptr || out_Rd2 == nullptr || out_Qf_scale == nullptr) {
    return fail("p1_fusion_get_cost_weights: NULL output pointer");
  }
  for (int i = 0; i < kQLen; ++i) {
    out_Q6[i] = handle->active_p_global[kQOffset + i];
  }
  for (int i = 0; i < kRLen; ++i) {
    out_R2[i] = handle->active_p_global[kROffset + i];
  }
  for (int i = 0; i < kRdLen; ++i) {
    out_Rd2[i] = handle->active_p_global[kRdOffset + i];
  }
  *out_Qf_scale = handle->active_p_global[kQfOffset];
  return 0;
}

void p1_fusion_reset_warmstart(void * handle)
{
  g_last_error.clear();
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr) {
    g_last_error = "p1_fusion_reset_warmstart: handle is NULL";
    return;
  }
  self->prediction_valid = false;
  try {
    self->backend.reset_warmstart();
  } catch (const std::exception & exc) {
    g_last_error = std::string("p1_fusion_reset_warmstart: ") + exc.what();
  }
}

int p1_fusion_has_warmstart(void * handle)
{
  auto * self = static_cast<FusionHandle *>(handle);
  if (self == nullptr) {
    return 0;
  }
  return self->backend.has_warmstart() ? 1 : 0;
}

const char * p1_fusion_last_error(void)
{
  return g_last_error.c_str();
}

}  // extern "C"
