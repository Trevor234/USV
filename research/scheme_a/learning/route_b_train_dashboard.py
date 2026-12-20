#!/usr/bin/env python3
"""Zero-dependency live web dashboard for Route B Tier 1 PPO training (v10_2_tier1 vs v10_1)."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import time
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_ROOT = THIS_DIR.parents[2] / "build" / "rl_models_v10_routeb"

_PREV_CPU_SAMPLE: tuple[int, int] | None = None


def _read_cpu_pct() -> float:
    global _PREV_CPU_SAMPLE
    try:
        parts = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:]
        vals = [int(x) for x in parts]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        if _PREV_CPU_SAMPLE is None:
            _PREV_CPU_SAMPLE = (idle, total)
            return 0.0
        prev_idle, prev_total = _PREV_CPU_SAMPLE
        _PREV_CPU_SAMPLE = (idle, total)
        dt = max(1, total - prev_total)
        di = max(0, idle - prev_idle)
        return round(100.0 * (1.0 - di / dt), 1)
    except Exception:
        return 0.0


def _read_mem_info() -> dict[str, float]:
    try:
        kv: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            p = line.split()
            if len(p) >= 2:
                kv[p[0].rstrip(":")] = int(p[1])
        total_gb = kv.get("MemTotal", 0) / (1024 * 1024)
        avail_gb = kv.get("MemAvailable", 0) / (1024 * 1024)
        used_gb = max(0.0, total_gb - avail_gb)
        return {
            "total_gb": round(total_gb, 2),
            "used_gb": round(used_gb, 2),
            "pct": round(100.0 * used_gb / max(0.01, total_gb), 1),
        }
    except Exception:
        return {"total_gb": 0.0, "used_gb": 0.0, "pct": 0.0}


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _collect_seed(out_root: Path, preset: str, seed: int) -> dict[str, Any]:
    run_dir = out_root / f"route_b_pure_4d_{preset}_s{seed}"
    summary = _load_json(run_dir / "train_summary.json")
    live = _load_json(run_dir / "train_history_live.json")
    state = _load_json(run_dir / "latest_ckpt" / "train_state.json")
    step0 = _load_json(run_dir / "step0_eval.json")
    best_ev = _load_json(run_dir / "best_pareto" / "eval_report.json")
    best_4hw = _load_json(run_dir / "best_pareto" / "eval_report_4hw.json")

    if summary is not None:
        status = "done"
        history = summary.get("history", [])
        total_steps = int(summary.get("total_steps", 307_200))
        completed_steps = int(summary.get("completed_steps", total_steps))
        best_score = summary.get("best_pareto_score")
        elapsed_s = float(summary.get("elapsed_s", 0.0))
        step0_ev = summary.get("step0_eval") or step0
    elif state is not None or live is not None or step0 is not None or run_dir.is_dir():
        status = "running" if (step0 is not None or state is not None or live is not None) else "pending"
        history = (state or live or {}).get("history", [])
        total_steps = int((state or live or {}).get("total_steps", 307_200))
        completed_steps = int((state or {}).get("num_timesteps", history[-1]["step"] if history else 0))
        best_score = (state or {}).get("best_score")
        if best_score is None and history:
            best_score = max(float(h["pareto_score"]) for h in history)
        elapsed_s = float((state or {}).get("elapsed_s", 0.0))
        step0_ev = step0
    else:
        status = "pending"
        history = []
        total_steps = 307_200
        completed_steps = 0
        best_score = None
        elapsed_s = 0.0
        step0_ev = None

    return {
        "seed": seed,
        "preset": preset,
        "status": status,
        "run_dir": str(run_dir),
        "total_steps": total_steps,
        "completed_steps": completed_steps,
        "best_score": best_score,
        "elapsed_s": elapsed_s,
        "obs_rms_frozen": bool((state or {}).get("obs_rms_frozen", history[-1].get("obs_rms_frozen", False) if history else False)),
        "step0_eval": step0_ev,
        "best_eval": best_4hw or best_ev,
        "history": history,
    }


def build_payload(out_root: Path, log_path: Path | None, seeds: list[int], preset: str = "v10_2_tier1") -> dict[str, Any]:
    tier1_seeds = [_collect_seed(out_root, preset, s) for s in seeds]
    v10_1_seeds = [_collect_seed(out_root, "v10_1", s) for s in seeds]

    log_tail: list[str] = []
    if log_path is not None and log_path.is_file():
        try:
            raw = log_path.read_text(encoding="utf-8", errors="replace")
            log_tail = raw.splitlines()[-80:]
        except Exception:
            log_tail = []

    return {
        "ts": time.time(),
        "cpu_count": os.cpu_count() or 1,
        "cpu_pct": _read_cpu_pct(),
        "mem": _read_mem_info(),
        "out_root": str(out_root),
        "tier1": tier1_seeds,
        "v10_1": v10_1_seeds,
        "log_tail": log_tail,
    }


HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Route B Tier 1 Live Training Monitor</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #131a26;
    --panel-2: #182132;
    --border: #25324a;
    --text: #e6edf7;
    --muted: #8ea0bc;
    --accent: #38bdf8;
    --green: #34d399;
    --amber: #fbbf24;
    --rose: #fb7185;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 18px 22px 32px;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans CJK SC", sans-serif;
  }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
  }
  h1 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: 0.2px; }
  .subtitle { font-size: 12px; color: var(--muted); margin-top: 3px; }
  .sys-pills { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
  .pill {
    background: var(--panel); border: 1px solid var(--border);
    padding: 6px 11px; border-radius: 999px; font-size: 12px; font-family: ui-monospace, monospace;
  }
  .pill .dot {
    display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px;
    background: var(--green); box-shadow: 0 0 8px var(--green);
  }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; margin-bottom: 14px; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(480px, 1fr)); gap: 14px; margin-bottom: 14px; }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
  }
  .card-title {
    display: flex; justify-content: space-between; align-items: center;
    font-size: 13px; font-weight: 600; color: #c7d6ec; margin-bottom: 10px;
  }
  .badge {
    font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; text-transform: uppercase;
  }
  .b-run { background: rgba(56,189,248,.16); color: var(--accent); border: 1px solid rgba(56,189,248,.4); }
  .b-done { background: rgba(52,211,153,.16); color: var(--green); border: 1px solid rgba(52,211,153,.4); }
  .b-pend { background: rgba(142,160,188,.14); color: var(--muted); border: 1px solid var(--border); }
  .b-freeze { background: rgba(167,139,250,.18); color: var(--purple); border: 1px solid rgba(167,139,250,.4); }
  .bar-bg {
    width: 100%; height: 8px; background: #0d1320; border-radius: 99px; overflow: hidden; margin: 8px 0 10px;
  }
  .bar-fill {
    height: 100%; background: linear-gradient(90deg, #38bdf8, #34d399); transition: width 0.4s ease;
  }
  .kpi-row {
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 6px;
  }
  .kpi { background: var(--panel-2); border-radius: 7px; padding: 7px 9px; }
  .kpi .lbl { font-size: 10px; color: var(--muted); }
  .kpi .val { font-size: 15px; font-weight: 700; font-family: ui-monospace, monospace; margin-top: 2px; }
  .kpi .sub { font-size: 10px; color: var(--muted); font-family: ui-monospace, monospace; }
  svg.chart { width: 100%; height: 240px; display: block; background: #0d1320; border-radius: 8px; }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 11px; color: var(--muted); margin-top: 8px; }
  .legend-item { display: flex; align-items: center; gap: 5px; }
  .swatch { width: 14px; height: 3px; border-radius: 2px; display: inline-block; }
  .swatch.dashed { border-top: 2px dashed; height: 0; background: none !important; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; font-family: ui-monospace, monospace; }
  th, td { padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: right; }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: 11px; }
  pre#logbox {
    margin: 0; max-height: 260px; overflow-y: auto; padding: 10px 12px;
    background: #080c14; border: 1px solid var(--border); border-radius: 8px;
    font-size: 11.5px; line-height: 1.45; color: #b9c9e2; font-family: ui-monospace, monospace;
    white-space: pre-wrap; word-break: break-word;
  }
  .good { color: var(--green); }
  .warn { color: var(--amber); }
  .bad { color: var(--rose); }
</style>
</head>
<body>
<header>
  <div>
    <h1>Route B Tier 1 (v10.2-tier1) 实时训练监控面板</h1>
    <div class="subtitle">零 C++ 改动 72-D p1-horizon-policy-v3 · 88-D 非对称特权 Critic · 分层 HW Corner DR · 混合 CVaR · 全 20 CPU 训练</div>
  </div>
  <div class="sys-pills">
    <div class="pill"><span class="dot"></span><span id="live-state">连接中...</span></div>
    <div class="pill">CPU: <strong id="cpu-val">--%</strong> (<span id="cpu-cnt">--</span> vCPU)</div>
    <div class="pill">RAM: <strong id="mem-val">--</strong></div>
    <div class="pill">刷新: <span id="ts-val">--</span></div>
  </div>
</header>

<section class="grid-3" id="seed-cards"></section>

<section class="grid-2">
  <div class="card">
    <div class="card-title"><span>1. Pareto 验证分数曲线 (实线 Tier 1 vs 虚线 v10.1 基线)</span><span style="font-size:11px;color:var(--muted)">越高越好 · 紫线=60% obs_rms 冻结</span></div>
    <svg class="chart" id="chart-score"></svg>
    <div class="legend" id="leg-score"></div>
  </div>
  <div class="card">
    <div class="card-title"><span>2. 硬件鲁棒性 CTE 收敛 (ideal / lag_200ms / combined_hw)</span><span style="font-size:11px;color:var(--muted)">越低越好 (mm)</span></div>
    <svg class="chart" id="chart-cte"></svg>
    <div class="legend" id="leg-cte"></div>
  </div>
</section>

<section class="grid-2">
  <div class="card">
    <div class="card-title"><span>3. 权重调制方向诊断: Q_ct (ideal:R0 vs combined_hw:R5)</span><span style="font-size:11px;color:var(--muted)">验证是否反转原 v10.1 逆向增刚</span></div>
    <svg class="chart" id="chart-mod"></svg>
    <div class="legend" id="leg-mod"></div>
  </div>
  <div class="card">
    <div class="card-title"><span>4. PPO 优化健康指标 (Explained Var / 10×KL / Sat Loss)</span><span style="font-size:11px;color:var(--muted)">红虚线 = 10×target_kl (0.15)</span></div>
    <svg class="chart" id="chart-ppo"></svg>
    <div class="legend" id="leg-ppo"></div>
  </div>
</section>

<section class="grid-2">
  <div class="card">
    <div class="card-title"><span>最新各工况切片自适应权重对照 (活跃 Seed 最新评估)</span></div>
    <table>
      <thead>
        <tr><th>Slice</th><th>CTE (mm)</th><th>TV (N)</th><th>E/m</th><th>Q_ct</th><th>Q_psi</th><th>Rd</th><th>rho</th></tr>
      </thead>
      <tbody id="slice-tbody"><tr><td colspan="8" style="text-align:center;color:var(--muted)">等待首个评估点 (30.7k 步)...</td></tr></tbody>
    </table>
  </div>
  <div class="card">
    <div class="card-title"><span>实时训练日志流 (task-2220.log)</span><label style="font-size:11px;color:var(--muted)"><input type="checkbox" id="autoscroll" checked /> 自动滚底</label></div>
    <pre id="logbox">加载中...</pre>
  </div>
</section>

<script>
const SEED_COLORS = {101: '#38bdf8', 202: '#34d399', 42: '#fbbf24'};

function fmtNum(v, d=2) {
  return (v === null || v === undefined || Number.isNaN(v)) ? '--' : Number(v).toFixed(d);
}
function fmtDur(sec) {
  if (!sec || sec <= 0) return '--';
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return `${m}m ${s}s`;
}

function renderSVGChart(svgId, seriesList, opts = {}) {
  const svg = document.getElementById(svgId);
  const W = 580, H = 240, padL = 48, padR = 16, padT = 14, padB = 28;
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);

  let xs = [], ys = [];
  for (const s of seriesList) {
    for (const pt of s.pts) {
      if (Number.isFinite(pt[0]) && Number.isFinite(pt[1])) {
        xs.push(pt[0]); ys.push(pt[1]);
      }
    }
  }
  if (opts.yRefs) opts.yRefs.forEach(r => ys.push(r.val));
  if (xs.length === 0) {
    svg.innerHTML = `<text x="${W/2}" y="${H/2}" fill="#64748b" font-size="13" text-anchor="middle">等待训练产出首个评估点 (step 30.7k)...</text>`;
    return;
  }

  let xMin = 0, xMax = Math.max(307.2, ...xs);
  let yMin = Math.min(...ys), yMax = Math.max(...ys);
  if (Math.abs(yMax - yMin) < 1e-6) { yMin -= 1; yMax += 1; }
  const yPad = (yMax - yMin) * 0.1;
  yMin -= yPad; yMax += yPad;

  const sx = x => padL + (x - xMin) / Math.max(1e-6, xMax - xMin) * (W - padL - padR);
  const sy = y => H - padB - (y - yMin) / Math.max(1e-6, yMax - yMin) * (H - padT - padB);

  let html = '';
  // Grid lines
  for (let i = 0; i <= 4; i++) {
    const yv = yMin + (yMax - yMin) * i / 4;
    const yp = sy(yv);
    html += `<line x1="${padL}" y1="${yp}" x2="${W-padR}" y2="${yp}" stroke="#1e293b" stroke-width="1"/>`;
    html += `<text x="${padL-6}" y="${yp+4}" fill="#7c8fa8" font-size="10" text-anchor="end" font-family="monospace">${yv.toFixed(opts.yDec ?? 1)}</text>`;
  }
  for (let xk = 0; xk <= xMax + 0.1; xk += 60) {
    const xp = sx(xk);
    html += `<line x1="${xp}" y1="${padT}" x2="${xp}" y2="${H-padB}" stroke="#172032" stroke-width="1"/>`;
    html += `<text x="${xp}" y="${H-10}" fill="#7c8fa8" font-size="10" text-anchor="middle" font-family="monospace">${xk}k</text>`;
  }
  // Vertical freeze marker
  if (opts.xFreeze) {
    const xf = sx(opts.xFreeze);
    html += `<line x1="${xf}" y1="${padT}" x2="${xf}" y2="${H-padB}" stroke="#a78bfa" stroke-width="1.2" stroke-dasharray="4,4" opacity="0.7"/>`;
  }
  // Horizontal ref lines
  if (opts.yRefs) {
    for (const r of opts.yRefs) {
      const yr = sy(r.val);
      html += `<line x1="${padL}" y1="${yr}" x2="${W-padR}" y2="${yr}" stroke="${r.color}" stroke-width="1.1" stroke-dasharray="4,3" opacity="0.75"/>`;
    }
  }
  // Series polylines
  for (const s of seriesList) {
    const valid = s.pts.filter(p => Number.isFinite(p[0]) && Number.isFinite(p[1]));
    if (!valid.length) continue;
    const d = valid.map((p, idx) => `${idx===0?'M':'L'}${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join(' ');
    const dash = s.dash ? `stroke-dasharray="${s.dash}"` : '';
    const op = s.opacity ?? 1.0;
    html += `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="${s.width ?? 2}" ${dash} opacity="${op}"/>`;
    if (!s.noDots) {
      for (const p of valid) {
        html += `<circle cx="${sx(p[0]).toFixed(1)}" cy="${sy(p[1]).toFixed(1)}" r="2.7" fill="${s.color}" opacity="${op}"><title>${s.label}: ${p[0].toFixed(1)}k → ${p[1].toFixed(3)}</title></circle>`;
      }
    }
  }
  svg.innerHTML = html;
}

function renderLegend(elId, seriesList) {
  const el = document.getElementById(elId);
  el.innerHTML = seriesList.map(s => `
    <span class="legend-item">
      <span class="swatch ${s.dash ? 'dashed' : ''}" style="background:${s.color};border-color:${s.color}"></span>
      <span>${s.label}</span>
    </span>`).join('');
}

function renderAll(data) {
  document.getElementById('cpu-val').textContent = `${data.cpu_pct}%`;
  document.getElementById('cpu-cnt').textContent = data.cpu_count;
  document.getElementById('mem-val').textContent = `${data.mem.used_gb}/${data.mem.total_gb} GiB (${data.mem.pct}%)`;
  document.getElementById('ts-val').textContent = new Date(data.ts * 1000).toLocaleTimeString();

  const anyRun = data.tier1.some(s => s.status === 'running');
  const allDone = data.tier1.every(s => s.status === 'done');
  document.getElementById('live-state').textContent = allDone ? '全部 3 Seed 已完成' : (anyRun ? '训练进行中 (20 CPU)' : '等待启动');

  // Seed cards
  const v10Map = Object.fromEntries(data.v10_1.map(x => [x.seed, x]));
  const cardsEl = document.getElementById('seed-cards');
  cardsEl.innerHTML = data.tier1.map(s => {
    const pct = Math.min(100, 100 * s.completed_steps / Math.max(1, s.total_steps));
    const badgeCls = s.status === 'done' ? 'b-done' : (s.status === 'running' ? 'b-run' : 'b-pend');
    const last = s.history.length ? s.history[s.history.length - 1] : s.step0_eval;
    const baseBest = v10Map[s.seed]?.best_score;
    const hwCte = last?.by_hw?.combined_hw?.cte_mm;
    const idCte = last?.by_hw?.ideal?.cte_mm;
    const freezeBadge = s.obs_rms_frozen ? `<span class="badge b-freeze" style="margin-left:6px">RMS Frozen</span>` : '';
    return `
      <div class="card">
        <div class="card-title">
          <span style="color:${SEED_COLORS[s.seed]}">Seed ${s.seed} · v10_2_tier1</span>
          <span><span class="badge ${badgeCls}">${s.status}</span>${freezeBadge}</span>
        </div>
        <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--muted);font-family:monospace">
          <span>${s.completed_steps.toLocaleString()} / ${s.total_steps.toLocaleString()} (${pct.toFixed(1)}%)</span>
          <span>耗时 ${fmtDur(s.elapsed_s)}</span>
        </div>
        <div class="bar-bg"><div class="bar-fill" style="width:${pct}%"></div></div>
        <div class="kpi-row">
          <div class="kpi">
            <div class="lbl">Best Pareto</div>
            <div class="val">${fmtNum(s.best_score, 2)}</div>
            <div class="sub">v10.1: ${fmtNum(baseBest, 2)}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Ideal CTE</div>
            <div class="val">${fmtNum(idCte, 2)}<span style="font-size:10px">mm</span></div>
            <div class="sub">step0: ${fmtNum(s.step0_eval?.by_hw?.ideal?.cte_mm, 1)}</div>
          </div>
          <div class="kpi">
            <div class="lbl">Combined HW</div>
            <div class="val ${hwCte && hwCte < 75 ? 'good' : ''}">${fmtNum(hwCte, 2)}<span style="font-size:10px">mm</span></div>
            <div class="sub">step0: ${fmtNum(s.step0_eval?.by_hw?.combined_hw?.cte_mm, 1)}</div>
          </div>
        </div>
      </div>`;
  }).join('');

  // Chart 1: Pareto Score (Tier 1 solid vs v10.1 dashed)
  const scoreSeries = [];
  for (const s of data.tier1) {
    const pts = [];
    if (s.step0_eval) pts.push([0, s.step0_eval.pareto_score]);
    for (const h of s.history) pts.push([h.step / 1000, h.pareto_score]);
    if (pts.length) scoreSeries.push({label: `Tier1 s${s.seed}`, color: SEED_COLORS[s.seed], pts, width: 2.3});
  }
  for (const b of data.v10_1) {
    const pts = (b.history || []).map(h => [h.step / 1000, h.pareto_score]);
    if (pts.length) scoreSeries.push({label: `v10.1 s${b.seed}`, color: SEED_COLORS[b.seed], pts, dash: '5,4', width: 1.3, opacity: 0.45, noDots: true});
  }
  renderSVGChart('chart-score', scoreSeries, {xFreeze: 184.32, yDec: 1});
  renderLegend('leg-score', scoreSeries);

  // Chart 2: CTE (ideal / lag_200ms / combined_hw) across Tier 1 seeds
  const cteSeries = [];
  for (const s of data.tier1) {
    const mk = (k) => {
      const pts = [];
      if (s.step0_eval?.by_hw?.[k]) pts.push([0, s.step0_eval.by_hw[k].cte_mm]);
      for (const h of s.history) if (h.by_hw?.[k]) pts.push([h.step / 1000, h.by_hw[k].cte_mm]);
      return pts;
    };
    const pHw = mk('combined_hw'), pLag = mk('lag_200ms'), pId = mk('ideal');
    if (pHw.length) cteSeries.push({label: `s${s.seed} combined_hw`, color: SEED_COLORS[s.seed], pts: pHw, width: 2.3});
    if (pLag.length) cteSeries.push({label: `s${s.seed} lag_200ms`, color: SEED_COLORS[s.seed], pts: pLag, dash: '2,3', width: 1.4, opacity: 0.75, noDots: true});
    if (pId.length) cteSeries.push({label: `s${s.seed} ideal`, color: SEED_COLORS[s.seed], pts: pId, dash: '6,4', width: 1.4, opacity: 0.7, noDots: true});
  }
  renderSVGChart('chart-cte', cteSeries, {xFreeze: 184.32, yDec: 1});
  renderLegend('leg-cte', cteSeries);

  // Chart 3: Weight Modulation Direction (Q_ct on ideal:W0_N0 vs combined_hw:W2_N2)
  const modSeries = [];
  for (const s of data.tier1) {
    const pR0 = [], pR5 = [];
    for (const h of s.history) {
      const r0 = h.by_hw_regime?.ideal?.W0_N0?.q_ct_mean;
      const r5 = h.by_hw_regime?.combined_hw?.W2_N2?.q_ct_mean;
      if (r0 !== undefined) pR0.push([h.step / 1000, r0]);
      if (r5 !== undefined) pR5.push([h.step / 1000, r5]);
    }
    if (pR0.length) modSeries.push({label: `s${s.seed} Q_ct ideal:R0`, color: SEED_COLORS[s.seed], pts: pR0, dash: '5,4', width: 1.6, opacity: 0.8});
    if (pR5.length) modSeries.push({label: `s${s.seed} Q_ct HW:R5`, color: SEED_COLORS[s.seed], pts: pR5, width: 2.4});
  }
  renderSVGChart('chart-mod', modSeries, {xFreeze: 184.32, yDec: 0, yRefs: [{val: 550, color: '#64748b'}]});
  renderLegend('leg-mod', modSeries);

  // Chart 4: PPO health (EV, 10x KL, sat_loss)
  const ppoSeries = [];
  for (const s of data.tier1) {
    const pEv = [], pKl = [], pSat = [];
    for (const h of s.history) {
      const d = h.train_diag;
      if (!d) continue;
      if (Number.isFinite(d.explained_variance)) pEv.push([h.step / 1000, d.explained_variance]);
      if (Number.isFinite(d.approx_kl)) pKl.push([h.step / 1000, d.approx_kl * 10.0]);
      if (Number.isFinite(d.sat_loss)) pSat.push([h.step / 1000, d.sat_loss]);
    }
    if (pEv.length) ppoSeries.push({label: `s${s.seed} EV`, color: SEED_COLORS[s.seed], pts: pEv, width: 2.2});
    if (pKl.length) ppoSeries.push({label: `s${s.seed} 10×KL`, color: '#fb7185', pts: pKl, dash: '4,3', width: 1.6});
    if (pSat.length) ppoSeries.push({label: `s${s.seed} sat_loss`, color: '#a78bfa', pts: pSat, dash: '2,2', width: 1.5, noDots: true});
  }
  renderSVGChart('chart-ppo', ppoSeries, {xFreeze: 184.32, yDec: 2, yRefs: [{val: 0.15, color: '#fb7185'}]});
  renderLegend('leg-ppo', ppoSeries);

  // Latest active seed slice table
  const active = [...data.tier1].reverse().find(s => s.history.length > 0) || data.tier1.find(s => s.step0_eval);
  const tbody = document.getElementById('slice-tbody');
  if (active) {
    const ev = active.history.length ? active.history[active.history.length - 1] : active.step0_eval;
    const traces = ev?.weight_trace_by_slice || {};
    const keys = Object.keys(traces).sort();
    if (keys.length) {
      tbody.innerHTML = keys.map(k => {
        const t = traces[k];
        return `<tr>
          <td>${k}</td><td>${fmtNum(t.cte_mm, 2)}</td><td>${fmtNum(t.tv_n, 2)}</td><td>${fmtNum(t.e_per_m, 1)}</td>
          <td>${fmtNum(t.q_ct_mean, 1)}</td><td>${fmtNum(t.q_psi_mean, 1)}</td><td>${fmtNum(t.rd_mean, 2)}</td><td>${fmtNum(t.rho_mean, 3)}</td>
        </tr>`;
      }).join('');
    }
  }

  // Log tail
  const logEl = document.getElementById('logbox');
  logEl.textContent = (data.log_tail || []).join('\n') || '(暂无日志)';
  if (document.getElementById('autoscroll').checked) {
    logEl.scrollTop = logEl.scrollHeight;
  }
}

async function poll() {
  try {
    const resp = await fetch('/api/status', {cache: 'no-store'});
    const data = await resp.json();
    renderAll(data);
  } catch (e) {
    document.getElementById('live-state').textContent = '重连中...';
  }
}
poll();
setInterval(poll, 3000);
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Live training dashboard for Route B Tier 1 PPO.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--out-root", type=Path, default=DEFAULT_OUT_ROOT)
    parser.add_argument("--log-file", type=Path, default=None)
    parser.add_argument("--preset", default="v10_2_tier1")
    parser.add_argument("--seeds", default="101,202,42")
    args = parser.parse_args()

    seeds = [int(s.strip()) for s in args.seeds.split(",") if s.strip()]
    preset = str(args.preset)
    out_root = args.out_root.resolve()
    log_path = args.log_file.resolve() if args.log_file else None

    # Prime CPU sample once
    _read_cpu_pct()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *a: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/api/status"):
                body = json.dumps(build_payload(out_root, log_path, seeds, preset=preset)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Route B Tier 1 Live Dashboard running at http://{args.host}:{args.port}/", flush=True)
    print(f"  out_root : {out_root}", flush=True)
    print(f"  log_file : {log_path}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
