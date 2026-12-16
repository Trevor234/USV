"""Build and audit the Chinese two-column manuscript numerically locked to the English proof."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from fontTools.subset import Subsetter
from fontTools.ttLib import TTFont

from .build_manuscript import (
    PREVIEW_DPI, TOKEN, highlight_lengths, pdf_pages, render_previews, templates, write_json,
)
from .build_paper_tables import BUILDERS
from .build_verify_bib import ENTRY
from .generate_paper_figures import FIGURE_NAMES
from .manuscript_evidence import manuscript_values, sha256
from .style import PACKAGE_DIR, PAPER_DIR, TECTONIC, checked_bytes, load_frozen_sources, require
from .terminology_guard import require_clean
from .verify_latex import URL_STYLE_HASHES, passed, run_tex, stage_cached_assets
from .verify_paper_submission import (
    BIBITEM, CAPTION, MAIN_TABLES, NUMBER, TABLE_LABELS, unexpanded_numbers,
)

STEM = "main_twocol_zh"
CLASS_OPTIONS = "final,5p,twocolumn,authoryear"
TEMPLATE_FILES = ("frontmatter_zh.tex", "sections_zh.tex", "highlights_zh.txt")
TABLE_FILES = tuple(f"{Path(name).stem}_zh.tex" for name in MAIN_TABLES)
FIGURES = FIGURE_NAMES[1:]
GRAPHICAL_CAPTION = "安全盒动态代价权重调制架构，以及留出、未见大曲率、硬件非理想应力与 x86-64 / ARM64 实时软件在环验证结果。"
CJK_FONTS = {
    "NotoSerifCJKsc-Regular.otf": "Noto Serif CJK SC:style=Regular",
    "NotoSerifCJKsc-Bold.otf": "Noto Serif CJK SC:style=Bold",
    "NotoSansCJKsc-Regular.otf": "Noto Sans CJK SC:style=Regular",
    "NotoSansCJKsc-Bold.otf": "Noto Sans CJK SC:style=Bold",
}
DISPLAY_MATH = re.compile(r"\\\[[\s\S]*?\\\]|\\begin\{(align\*?|equation\*?)\}[\s\S]*?\\end\{\1\}")
CITATION = re.compile(r"\\cite[pt](?:\[[^\]]*\]){0,2}\{([^{}]+)\}")
STRUCTURE = re.compile(r"\\section\*?\{|\\subsection\*?\{|\\(?:begin|end)\{(?:theorem|proposition|proof)\}")
FIGURE = re.compile(r"\\paperfigure\{([^{}]+)\}\{(fig:[^{}]+)\}\{((?:[^{}]|\{[^{}]*\})+)\}")
TABLE_INPUT = re.compile(r"\\input\{\.\./tables_zh/([^{}]+_zh\.tex)\}")
NUMBER_IN_CELL = re.compile(r"[+-]?\d+(?:[.,]\d+)*(?:[eE][+-]?\d+)?")
SCIENTIFIC_BODY = re.compile(r"[0-9\s.,+/\-\[\]{}()$\\%]+")

DOCUMENT = r"""
\usepackage{amsmath,amssymb,amsthm,booktabs,graphicx,xurl,etoolbox}
\makeatletter
\let\PaperClassOptions\@classoptionslist
\def\@classoptionslist{final,5p,authoryear}
\usepackage{multicol}
\let\@classoptionslist\PaperClassOptions
\makeatother
\usepackage[no-math]{fontspec}
\usepackage{xeCJK}
\setmainfont{Liberation Serif}
\setsansfont{Liberation Sans}
\setmonofont{Liberation Mono}
\setCJKmainfont[Path=./,UprightFont=NotoSerifCJKsc-Regular.otf,
  BoldFont=NotoSerifCJKsc-Bold.otf,ItalicFont=NotoSerifCJKsc-Regular.otf,
  BoldItalicFont=NotoSerifCJKsc-Bold.otf]{Noto Serif CJK SC}
\setCJKsansfont[Path=./,UprightFont=NotoSansCJKsc-Regular.otf,
  BoldFont=NotoSansCJKsc-Bold.otf,ItalicFont=NotoSansCJKsc-Regular.otf,
  BoldItalicFont=NotoSansCJKsc-Bold.otf]{Noto Sans CJK SC}
\setCJKmonofont[Path=./]{NotoSansCJKsc-Regular.otf}
\xeCJKsetup{PunctStyle=kaiming, CJKecglue={\hskip 0.18em plus 0.06em minus 0.04em}}
\linespread{1.10}
\raggedbottom
\setlength{\emergencystretch}{1.8em}
\renewcommand{\topfraction}{.94}
\renewcommand{\dbltopfraction}{.96}
\setcounter{dbltopnumber}{3}
\renewcommand{\textfraction}{.04}
\renewcommand{\floatpagefraction}{.58}
\renewcommand{\dblfloatpagefraction}{.78}
\setlength{\dbltextfloatsep}{12pt plus 2pt minus 2pt}

\abstracttitle{摘要}
\keywordtitle{关键词}
\keywordtitlesep{：}
\patchcmd{\keyword}{\unskip, }{\unskip、}{}{%
  \PackageError{paper-zh}{Cannot localize keyword separator}{}}
\patchcmd{\keyword}{\textit}{\textbf}{}{%
  \PackageError{paper-zh}{Cannot set keyword heading upright}{}}
\makeatletter
\renewcommand{\@elsarticlegrabstitle}{图文摘要}
\let\@afterindentfalse\@afterindenttrue
\patchcmd{\MaketitleBox}{\normalsize\elsauthors\par\vskip10pt
    \footnotesize\itshape\elsaddress\par\vskip36pt}{%
    \ifx\elsauthors\@empty\else\normalsize\elsauthors\par\vskip10pt\fi
    \ifx\elsaddress\@empty\else\footnotesize\itshape\elsaddress\par\vskip12pt\fi
}{}{\PackageError{paper-zh}{Cannot adjust title spacing}{}}
\expandafter\patchcmd\csname\string\proof\endcsname{\@addpunct{.}}{\enspace}{}{%
  \PackageError{paper-zh}{Cannot localize proof punctuation}{}}
\makeatother
\myfooter[L]{Ocean Engineering 双栏中文排印版}
\myfooterfont{\footnotesize}
\renewcommand{\figurename}{图}
\renewcommand{\tablename}{表}
\renewcommand{\refname}{参考文献}
\renewcommand{\proofname}{\textnormal{\bfseries 证明}}
\theoremstyle{definition}
\newtheorem{theorem}{定理}
\newtheorem{proposition}{命题}
\newcommand{\paperfigureheight}{.44\textheight}
\newcommand{\paperfigurecontent}[3]{%
  \centering\includegraphics[width=\linewidth,height=\paperfigureheight,keepaspectratio]{../figures/#1.pdf}
  \caption{#3}\label{#2}}
\newcommand{\paperfigure}[3]{%
  \begin{figure*}[tp]
  \paperfigurecontent{#1}{#2}{#3}\end{figure*}}

\newcommand{\startdiscussion}{\onecolumn\begin{multicols}{2}}

\journal{Ocean Engineering}
\begin{document}
\begin{frontmatter}
\input{frontmatter_zh}
\end{frontmatter}
\setlength{\parindent}{2em}
\begin{figure*}[tp]
\centering
\includegraphics[width=\linewidth,height=.27\textheight,keepaspectratio]{../figures/graphical_abstract.pdf}
\par\smallskip\textbf{图文摘要}\enspace GRAPHICAL_CAPTION
\end{figure*}
\input{sections_zh}

\clearpage
\begin{multicols}{2}
\raggedright
\interlinepenalty=10000
\bibliographystyle{elsarticle-harv}
\bibliography{references}
\end{multicols}
\end{document}
"""

# Phrase dictionary: keeps every numeric slice verbatim while translating prose cleanly.
TABLE_TEXT = {
    "Plant, decoupled RTI-NMPC, certified cost-weight safety box and equivariant PPO parameters.": "船体、解耦 RTI-NMPC、认证代价权重安全盒与等变 PPO 参数",
    "Component": "组成",
    "Configuration": "配置",
    "Plant dynamics": "船体动力学",
    "-DOF planar hydrodynamic model, ": " 自由度平面水动力模型，",
    "Decoupled RTI-NMPC": "解耦 RTI-NMPC",
    " stage parameters, independent tangent ": " 维阶段参数，独立路径切向 ",
    " and derived yaw rate": " 与艏向导出偏航角速度",
    "Dual-hypothesis WF-ESO": "双假设 WF-ESO",
    "Innovation-gated ": "新息门控 ",
    " world-frame ESO, observer poles (": " 世界坐标系 ESO，观测器极点（",
    "), immutable nominal hydrodynamics": "），标称水动力参数不可变",
    "Frozen analytic prior": "冻结解析先验",
    "Crab gain ": "侧漂增益 ",
    ", curvature gain ": "，曲率增益 ",
    ", heading cap ": "，艏向限幅 ",
    ", fixed lead ": "，固定预瞄 ",
    "Certified weight safety box": "认证权重安全盒",
    "Anchor and slew guard": "内部锚点与斜率护栏",
    "Interior anchor (": "内部锚点（",
    "); normalized step limit ": "）；归一化单拍限幅 ",
    " per tick": "/拍",
    "Equivariant policy actor": "等变策略网络",
    " Tanh MLP, ": " Tanh 多层感知机，",
    " parameters (": " 个参数（",
    " weights), all-even ": " 个权重），全偶 ",
    " parity ": " 宇称 ",
    "Training and HW DR": "训练与硬件域随机化",
    " seeds, ": " 种子，",
    " transitions/seed, ": " 步/种子，",
    "-D ": " 维 ",
    "-invariant observation, actuator lag ": " 不变观测，执行器滞后 ",
    " ms and asymmetry ": " ms 与推力不对称 ",
    "Real-time C++ footprint": "实时 C++ 耗时开销",
    "Full policy pipeline P99: ": "全策略管线 P99：",
    "; zero code regeneration": "；零代码重新生成",
    "Offline positive-definite weight-space calibration and structural attribution.": "离线正定权重空间标定与结构归因",
    "(a) Positive-definite weight operating points and learned dynamic means (mm)": "（a）正定权重工作点与学习动态均值（mm）",
    "(b) Operating-basin retuning versus online weight modulation and prior ablations": "（b）工作盆地重整定、在线权重调制与架构消融对比",
    "Weights (": "权重（",
    "Grid Ideal/Comb.": "网格理想/组合",
    "Held-out": "留出",
    "Effort": "作用量",
    "Analytic Prior (default)": "解析先验（默认）",
    "Static Safe-Box": "静态安全权重",
    "Static Mean-Box": "静态均值权重",
    "Static Anchor": "静态锚点",
    "Static Stiff-D.": "静态强刚度阻尼",
    "Static Aggressive": "静态激进权重",
    "Static Aggr.": "静态激进权重",
    "Proposed (Dynamic)": "本文方法（动态）",
    "Proposed (Dynamic Weights)": "本文方法（动态权重）",
    "Design factor": "设计因素",
    "Comparison scope": "对比范围",
    "Observed outcome": "实测结果",
    "Path-tangent decoupling": "路径切向解耦",
    "Held-out peak P95 reduced from ": "留出峰值 P95 由 ",
    "Weight-basin retuning": "工作盆地重整定",
    "Static Anchor vs Prior": "静态锚点对比解析先验",
    "Held-out RMSE ": "留出 RMSE ",
    " mm reduction (thrust TV ": " mm 降幅（推力总变差 ",
    "Online modulation vs Mean-Box": "在线调制对比静态均值",
    "648 held-out / 108 unseen": "648 留出 / 108 未见",
    "Online modulation vs Anchor": "在线调制对比静态锚点",
    "Total gain vs Analytic Prior": "相对解析先验总增益",
    "648 held-out": "648 留出",
    ", zero-error equilibrium preserved": "，零误差平衡点严格保持",
    "Reference-shaping comparator": "参考整形对照",
    "Reference-Shaping RL vs Prior": "参考整形 RL 对比先验",
    "Offline grid calibration evaluated 121 positive-definite configurations and certified 55 safe candidates ": "离线网格标定评估 121 组正定配置并认证 55 组安全候选",
    "(per-slice static oracle ": "（分切片静态神谕 ",
    " mm ideal / combined stress). ": " mm 理想/组合应力）。",
    "Proposed values report the three-seed mean operating weights across 1,944 held-out episodes.": "本文方法列出 1,944 次留出回合的三粒种子平均运行权重。",
    "Static held-out benchmark over 648 matched cases across three hull profiles.": "跨三种船体配置的 648 配对工况静态留出基准",
    "(a) Mean episode CTE RMSE (mm) and paired 12-cluster contrasts": "（a）回合横向误差 RMSE 均值（mm）与 12 航线簇配对对比",
    "(b) Tail peak CTE (mm), corridor compliance, thrust smoothness and effort": "（b）尾部峰值 CTE（mm）、走廊合规率、推力平滑性与作用量",
    "Controller": "控制器",
    "Pooled": "汇总",
    "In-Dist.": "同分布",
    "Nominal": "标称",
    "Sign-Rev.": "反号失配",
    "vs Prior": "对比先验",
    "vs Mean": "对比均值",
    "Wins": "胜簇",
    "Tuned ILOS+PID": "整定 ILOS+PID",
    "Nominal NMPC": "标称 NMPC",
    "Static GP-ESO": "固定 GP--ESO",
    "Thrust-Bias RL": "首步推力 RL",
    "Adaptive GP-ESO": "自适应 GP--ESO",
    "Analytic Prior": "解析先验",
    "Ref.-Shaping RL": "参考整形 RL",
    "Reference-Shaping RL": "参考整形 RL",
    "Proposed": "本文方法",
    "Peak CTE": "峰值 CTE",
    "P95 / P99 / max": "P95/P99/最大",
    "P95/P99/max": "P95/P99/最大",
    "Corridor": "走廊合规",
    "Prog.": "进度",
    "Fails": "失败",
    "Paired intervals resample 12 route clusters (10,000 bootstrap draws) with Analytic Prior as reference. ": "配对区间基于 12 条航线簇（10,000 次自助重采样），以解析先验为参照。",
    "Individual Proposed seeds: ": "本文方法各独立种子：",
    " (Seed 1 is the Calibration-Locked Policy). ": "（种子 1 为标定锁定策略）。",
    "Proposed also improves over Static Mean-Box (": "本文方法亦显著优于静态均值权重（",
    ") and Static Anchor (": "）与静态锚点（",
    "Unseen high-curvature generalization over 108 matched cases across four route families.": "跨四类航线族的 108 配对工况未见大曲率泛化基准",
    "(a) Pooled unseen performance (mm) with zero solver failures across all arms": "（a）汇总未见泛化性能（mm，全控制器零求解失败）",
    "(b) Family-specific mean episode CTE RMSE and Proposed peak P95 (mm)": "（b）分航线族平均回合 CTE RMSE 与本文方法峰值 P95（mm）",
    "Route family": "航线族",
    "Prior": "先验",
    "Ref.-Shaping": "参考整形",
    "Ref.-RL": "参考 RL",
    "Mean-Box": "均值权重",
    "Anchor": "锚点",
    "Prop. P95": "本文 P95",
    "Task": "任务",
    "Corr.": "走廊",
    "Hairpin U-Turn": "发夹掉头",
    "Variable S-Curve": "变曲率 S 弯",
    "Survey Lawnmower": "测线割草机",
    "Chicane Slalom": "连续蛇形绕障",
    r"All arms achieved 100.0\% numerical run completion and 0 solver failures. ": r"所有控制器均达到 100.0\% 数值运行完成率与 0 求解失败。",
    "On unseen routes, Proposed also improves significantly over Static Mean-Box (": "在未见航线上，本文方法亦显著优于静态均值权重（",
    " clusters) ": " 簇）",
    "and Static Anchor (": "与静态锚点（",
    " clusters).": " 簇）。",
    "Disturbance regimes, online plant switching and self-intersecting crossing guidance.": "扰动工况、在线船体切换与自交叉路径引导",
    "(a) Held-out mean episode CTE RMSE by disturbance and noise regime (mm)": "（a）分扰动与噪声工况的留出平均回合 CTE RMSE（mm）",
    r"(b) Online plant switching (720 runs) and monotonic self-intersecting crossing (52 runs total, 40 monotonic at 100\% completion, 0 jumps)": r"（b）在线船体切换（720 次）与单调自交叉引导（共 52 次，40 次单调投影 100\% 完成、0 跳转）",
    "Disturbance regime": "扰动工况",
    "Stiff-D.": "强刚度",
    "Aggr.": "激进",
    "Undisturbed": "无外扰",
    "Moderate Wrench": "中等广义力扰动",
    "Strong Wrench": "强广义力扰动",
    "Positioning Noise": "定位噪声",
    "Nominal Combined": "标称复合",
    "Harsh Combined": "严酷复合",
    "Full": "全程",
    "Post": "切换后",
    "Fwd Post": "正向后",
    "Rev Post": "反向后",
    "Recov.": "恢复",
    "Cross RMSE": "自交 RMSE",
    "Cross Max": "自交峰值",
    "Switching transitions occur at 12 s between In-Distribution and Sign-Reversed hulls with observer state carried forward. ": "切换发生于 12 s，在同分布辨识与反号失配船体间保留观测器状态过渡。",
    "Recovery counts episodes settling within 0.20 m post-switch. Monotonic crossing covers figure-eight and survey routes across all profiles.": "恢复列统计切换后稳定在 0.20 m 内的回合数；单调自交叉覆盖全部船体配置下的八字与测线航线。",
    "Live ROS 2 Jazzy software-in-the-loop verification (x86-64 and embedded ARM64).": "ROS 2 Jazzy 实时软件在环验证（x86-64 与嵌入式 ARM64）",
    "(a) Matched x86-64 live ROS 2 Jazzy SIL (148 dynamic/anchor runs, 22,367 solves; mm and ms)": "（a）配对 x86-64 实时 ROS 2 Jazzy SIL（148 次动态/锚点试验，22,367 次求解；mm 与 ms）",
    "(b) Embedded ARM64 (NVIDIA Jetson Orin) isolated deployment and cross-architecture audit": "（b）嵌入式 ARM64（NVIDIA Jetson Orin）隔离部署与跨架构交叉审计",
    "Held-out 36": "留出 36 例",
    "Hairpin": "发夹掉头",
    "Hair. Peak": "发夹峰值",
    "Hair. TV": "发夹 TV",
    "Solve P95": "求解 P95",
    "E2E Max": "E2E 最大",
    "Miss": "超时",
    "Calibration-Locked (Seed 1)": "标定锁定（种子 1）",
    "Proposed (3-Seed Mean)": "本文方法（3 种子均值）",
    "Embedded ARM64 verification gate": "嵌入式 ARM64 验证门",
    "Status": "状态",
    "Measured parity, latency and tracking summary": "实测一致性、时延与跟踪摘要",
    "ARM64 native CTest suite": "ARM64 原生 CTest 套件",
    "5 solver ABI + 25 safety-layer C++ tests (zero codegen)": "5 项求解器 ABI + 25 项安全层 C++ 测试（零代码生成）",
    "Cross-arch parity (3 seeds + 16 solves)": "跨架构一致性（3 种子 + 16 求解）",
    "obs 0, raw ": "观测 0，原始动作 ",
    ", force diff ": "，推力差 ",
    "ARM64 10k policy microbenchmark": "ARM64 10k 策略微基准",
    "MLP P99 ": "MLP P99 ",
    "; full 72-D pipeline P99 ": "；72 维全管线 P99 ",
    "280-frame shadow replay (P vs L, 2x)": "280 帧影子回放（P 与 L 各复跑 2 次）",
    "Repeat diff 0 N; L solve mean/P99 ": "复跑差 0 N；L 求解均值/P99 ",
    " ms; physical output disabled": " ms；物理输出禁用",
    "ARM64 live ROS 2 SIL: Left Turn": "ARM64 实时 ROS 2 SIL：左转",
    "ARM64 live ROS 2 SIL: Hairpin U-Turn": "ARM64 实时 ROS 2 SIL：发夹掉头",
    " ticks, 0 miss": " 拍，0 超时",
    "e2e max ": "E2E 最大 ",
    "x86 clone ": "x86 克隆 ",
    "clone ": "克隆 ",
    "peak ": "峰值 ",
    "All 148 x86-64 dynamic/anchor runs passed on-disk clone reconciliation (max action diff ": "全部 148 次 x86-64 动态/锚点试验通过落盘克隆复现（最大动作差 ",
    ", max solve diff ": "，最大求解差 ",
    " N, 0 misses at 150 and 200 ms). ": " N，0 超时，时限 150 与 200 ms）。",
    "Seed 3 achieved 12.22 mm RMSE (58.7 mm peak, 0.226 N TV) on Hairpin U-Turn; Seed 2 achieved 29.66 mm on Held-out 36.": "种子 3 在发夹掉头达到 12.22 mm RMSE（峰值 58.7 mm、TV 0.226 N）；种子 2 达到 29.66 mm（留出 36 例）。",
    "Simulated hardware non-ideality stress matrix across seven actuation and sensing conditions (5,040 episodes).": "七种执行与传感条件下的模拟硬件非理想性应力矩阵（5,040 回合）",
    "Condition": "硬件工况",
    "Mean": "均值",
    "Anch.": "锚点",
    "Prop.": "本文",
    "Ideal actuation": "理想执行",
    " asymmetry": " 不对称",
    " ms lag": " ms 滞后",
    " ms odom delay": " ms 里程计延迟",
    "Combined stress": "组合应力",
    "Each condition evaluates 72 matched cases per arm across 12 route clusters with zero solver failures (mm). ": "每种工况评估每控制器 72 个配对工况（跨 12 条航线簇），全部零求解失败（mm）。",
    "Proposed beats Analytic Prior significantly across all 7/7 conditions and beats Static Mean-Box across 6/7 conditions. ": "本文方法在全部 7/7 工况显著优于解析先验，在 6/7 工况显著优于静态均值权重。",
    "Under combined stress, Static Aggressive degrades sharply to 150.2 mm, whereas Proposed avoids blowup and yields lower median effort ": "在组合应力下，静态激进权重急剧退化至 150.2 mm，而本文方法避免失稳且中位数作用量更低",
    "(142.0--142.7 vs 145.0 for Static Mean-Box on Seeds 2--3); its higher mean RMSE (134.0 vs 124.9 mm) reflects one extreme harsh-combined surge-stall outlier.": "（142.0--142.7 对比静态均值 145.0，对应种子 2--3）；其较高均值 RMSE（134.0 对比 124.9 mm）源自单一严酷复合纵荡失速离群点。",
    "Seed ": "种子 ",
    " to ": " 至 ",
    " vs ": " 对比 ",
    "only ": "仅 ",
}

TABLE_PHRASES = re.compile("|".join(
    (r"(?<![A-Za-z])" if phrase[0].isalpha() else "")
    + re.escape(phrase)
    + (r"(?![A-Za-z])" if phrase[-1].isalpha() else "")
    for phrase in sorted(TABLE_TEXT, key=len, reverse=True)
))


def templates_zh() -> dict[str, str]:
    return {name: (PACKAGE_DIR / "manuscript_zh" / name).read_text(encoding="utf-8") for name in TEMPLATE_FILES}


def citation_keys(source: str) -> set[str]:
    return {key.strip() for keys in CITATION.findall(source) for key in keys.split(",")}


def localized_unexpanded_numbers(source: str) -> list[str]:
    return unexpanded_numbers(TABLE_INPUT.sub(
        lambda match: rf"\input{{../tables/{match[1].removesuffix('_zh.tex')}.tex}}", source,
    ))


def verify_template_parity(chinese: dict[str, str]) -> dict:
    english = templates()
    for name, content in chinese.items():
        original = english[name.replace("_zh", "")]
        require_clean(content, name)
        require(Counter(TOKEN.findall(content)) == Counter(TOKEN.findall(original)),
                f"Token parity failed: {name}: extra={Counter(TOKEN.findall(content))-Counter(TOKEN.findall(original))}, missing={Counter(TOKEN.findall(original))-Counter(TOKEN.findall(content))}")
        literals = localized_unexpanded_numbers(content)
        require(not literals, f"Unbound quantities in {name}: {literals}")

    sections = chinese["sections_zh.tex"]
    original = english["sections.tex"]
    en_math = [match[0] for match in DISPLAY_MATH.finditer(original)]
    require([match[0] for match in DISPLAY_MATH.finditer(sections)] == en_math, "Display math changed")
    require(STRUCTURE.findall(sections) == STRUCTURE.findall(original), "Manuscript structure changed")
    require([m[0] for m in CITATION.finditer(sections)] == [m[0] for m in CITATION.finditer(original)],
            "Citation commands changed")
    require(len(citation_keys(sections)) == 50, "Expected 50 distinct citation keys")
    require(tuple(name for name, _, _ in FIGURE.findall(sections)) == FIGURES, "Figure inventory changed")
    require(tuple(TABLE_INPUT.findall(sections)) == TABLE_FILES, "Localized table inventory changed")
    return {
        "display_equations": len(en_math),
        "numbered_sections": sections.count(r"\section{"),
        "unnumbered_sections": sections.count(r"\section*{"),
        "theorems": sections.count(r"\begin{theorem}"),
        "propositions": sections.count(r"\begin{proposition}"),
        "proofs": sections.count(r"\begin{proof}"),
        "unique_tokens": len(set(TOKEN.findall(chinese["frontmatter_zh.tex"] + sections))),
    }


def render_manuscript_zh(sources: dict, *, values: dict[str, str] | None = None) -> dict[str, str]:
    values = manuscript_values(sources) if values is None else values
    rendered = {name: TOKEN.sub(lambda match: values[match[1]], source) for name, source in templates_zh().items()}
    rendered[f"{STEM}.tex"] = (
        rf"\documentclass[{CLASS_OPTIONS}]{{elsarticle}}" + "\n"
        + DOCUMENT.replace("GRAPHICAL_CAPTION", GRAPHICAL_CAPTION)
    )
    for name, content in rendered.items():
        require(not TOKEN.search(content), f"Unexpanded token in {name}")
        require_clean(content, name)
    require(max(highlight_lengths(rendered["highlights_zh.txt"])) <= 85, "Highlights exceed 85 characters")
    return rendered


def verify_table_parity(original: str, localized: str, name: str) -> None:
    require(NUMBER.findall(original) == NUMBER.findall(localized), f"Numeric table content changed: {name}")
    for rule in (r"\toprule", r"\midrule", r"\bottomrule"):
        require(original.count(rule) == localized.count(rule), f"Booktabs rule count changed: {name}")
    floats = (r"\begin{table*}", r"\end{table*}")
    require(all(localized.count(command) == 1 for command in floats), f"Expected one full-width table in {name}")

    def rows(body):
        return [line.split(" & ") for line in body.splitlines() if " & " in line]

    for en_row, zh_row in zip(rows(original), rows(localized), strict=True):
        for en_cell, zh_cell in zip(en_row, zh_row, strict=True):
            if NUMBER.search(en_cell):
                require(NUMBER.findall(en_cell) == NUMBER.findall(zh_cell), f"Numeric cell drift in {name}: {en_cell}")
                body = re.sub(r"\\raisebox\{[^{}]+\}|\\shortstack\[r\]|\\(?:pm|times|geq|mathrm|,)", "", en_cell)
                if SCIENTIFIC_BODY.fullmatch(NUMBER_IN_CELL.sub("0", body)):
                    require(en_cell == zh_cell, f"Measurement cell changed in {name}: {en_cell}")


def render_tables_zh(sources: dict) -> dict[str, str]:
    tables = {}
    for name, localized_name in zip(MAIN_TABLES, TABLE_FILES, strict=True):
        original = BUILDERS[name](sources)
        localized = TABLE_PHRASES.sub(lambda match: TABLE_TEXT[match[0]], original)
        verify_table_parity(original, localized, localized_name)
        require_clean(localized, localized_name)
        tables[localized_name] = localized
    return tables


def stage_cjk_fonts(directory: Path, content: str) -> None:
    codepoints = set(range(32, 127)) | set(map(ord, content + "\u00a0\u3000…—–±×μ"))
    for filename, family in CJK_FONTS.items():
        location, index = subprocess.check_output(
            ["fc-match", "-f", "%{file}\n%{index}", family], text=True, timeout=30,
        ).splitlines()
        with TTFont(location, fontNumber=int(index), recalcTimestamp=False) as font:
            require(font["name"].getDebugName(6) == Path(filename).stem, f"Incorrect font face: {family}")
            subsetter = Subsetter()
            subsetter.populate(unicodes=codepoints)
            subsetter.subset(font)
            cff = font["CFF "].cff
            cff.fontNames[0] = Path(filename).stem
            top = cff.topDictIndex[0]
            top.FullName = font["name"].getDebugName(4)
            top.FamilyName = font["name"].getDebugName(1)
            font.save(directory / filename)


def compile_zh(directory: Path) -> tuple[dict, str]:
    report, transcript = run_tex(directory, STEM)
    log = directory / f"{STEM}.log"
    raw = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    return {
        **report,
        "only_cached": "using only cached resource files" in transcript,
        "missing_characters": re.findall(r"^.*Missing character.*$", raw, re.M),
    }, transcript


def clean_build_zh(report: dict) -> bool:
    return passed(report) and report["only_cached"] and report["warnings"] == report["missing_characters"] == []


def document_checks(directory: Path, sections: str, tables: dict[str, str]) -> dict:
    bib = (directory / "references.bib").read_text(encoding="utf-8")
    keys = {match[2] for match in ENTRY.finditer(bib)}
    bbl = BIBITEM.findall((directory / f"{STEM}.bbl").read_text(encoding="utf-8"))
    require(len(keys) == len(bbl) == 50 and keys == set(bbl) == citation_keys(sections), "Bibliography parity failed")

    figures = FIGURE.findall(sections)
    aux = (directory / f"{STEM}.aux").read_text(encoding="utf-8")
    labels = dict(re.findall(r"\\newlabel\{((?:fig|tab):[^{}]+)\}\{\{(\d+)\}", aux))
    expected = {
        **{label: str(index) for index, (_, label, _) in enumerate(figures, 1)},
        **{f"tab:{label}": str(index) for index, label in enumerate(TABLE_LABELS, 1)},
    }
    require(labels == expected, f"Figure or table numbering changed: {labels}")

    pdf = directory / f"{STEM}.pdf"
    extracted = subprocess.check_output(["pdftotext", "-layout", str(pdf), "-"], text=True, timeout=30)
    require(not re.search(
        r"(?mi)^\s*(?:Abstract\s*$|Keywords *:|References\s*$|Graphical Abstract\s*$|"
        r"(?:Figure|Table)\s+\d+\b|Proof\.|Preprint\b)", extracted,
    ), "Unlocalized PDF heading")
    compact = re.sub(r"\s+", "", extracted)
    for heading in ("摘要", "关键词：", "参考文献", "图文摘要", "数据与代码可用性", "作者声明",
                    "生成式人工智能辅助声明", "定理1", "命题1", "OceanEngineering双栏中文排印版"):
        require(heading in compact, f"Missing PDF heading: {heading}")
    reading_order = subprocess.check_output(["pdftotext", str(pdf), "-"], text=True, timeout=30)
    require(len(re.findall(r"(?m)^\s*证\s*明\s", reading_order)) == 2, "Missing proof headings")
    reading_key = re.sub(r"[^\w]+", "", reading_order)
    for kind, captions in (
        ("图", [caption for _, _, caption in figures]),
        ("表", [CAPTION.search(table)[1] for table in tables.values()]),
    ):
        for index, caption in enumerate(captions, 1):
            caption = re.sub(r"\\ref\{([^{}]+)\}", lambda match: expected[match[1]], caption)
            caption_key = re.sub(r"[^\w]+", "", caption)
            require(f"{kind}{index}{caption_key}" in reading_key, f"Missing {kind}{index} caption")

    return {"cited_keys": len(keys), "main_figures": len(figures), "main_tables": len(tables)}


def publish_previews(previews: list[Path], paper: Path) -> dict[str, str]:
    directory = paper / "previews_zh"
    directory.mkdir(exist_ok=True)
    digests = {path.name: sha256(path) for path in previews}
    for source in previews:
        shutil.copyfile(source, directory / source.name)
    for stale in directory.glob("page-*.png"):
        if stale.name not in digests:
            stale.unlink()
    return {f"previews_zh/{name}": digest for name, digest in digests.items()}


def build_manuscript_zh(paper: Path = PAPER_DIR) -> dict:
    sources = load_frozen_sources()
    parity = verify_template_parity(templates_zh())
    manuscript = render_manuscript_zh(sources)
    tables = render_tables_zh(sources)
    audit = paper / "audit"
    english = paper / "manuscript"
    bibliography_audit = json.loads((audit / "bibliography_audit.json").read_text(encoding="utf-8"))
    bib_sha256 = bibliography_audit["bibliography_sha256"]
    compile_log = audit / f"{STEM}_compile.log"
    receipt_path = audit / "manuscript_zh_build.json"

    with TemporaryDirectory(prefix="oe-rb-zh-") as scratch:
        root = Path(scratch)
        shutil.copytree(Path.home() / ".cache/tectonic", root / "tectonic-cache")
        directory, table_dir = root / "manuscript_zh", root / "tables_zh"
        for target, files in ((directory, manuscript), (table_dir, tables)):
            target.mkdir()
            for name, body in files.items():
                (target / name).write_text(body, encoding="utf-8")

        figures = root / "figures"
        figures.mkdir()
        for name in FIGURE_NAMES:
            shutil.copyfile(paper / "figures" / f"{name}.pdf", figures / f"{name}.pdf")
        (directory / "references.bib").write_bytes(checked_bytes(english / "references.bib", bib_sha256))
        stage_cached_assets(directory, URL_STYLE_HASHES)
        stage_cjk_fonts(directory, "\n".join((*manuscript.values(), *tables.values())))

        staged_local = [
            *(directory / name for name in (*manuscript, "references.bib", *URL_STYLE_HASHES, *CJK_FONTS)),
            *(table_dir / name for name in tables),
        ]
        input_files = [*staged_local, *(figures / f"{name}.pdf" for name in FIGURE_NAMES)]
        report, transcript = compile_zh(directory)
        compile_log.write_text(transcript, encoding="utf-8")
        receipt = {
            "schema": "ocean-engineering-route-b-manuscript-zh-build-v1",
            "status": "FAIL",
            "class_options": CLASS_OPTIONS,
            "build": report,
            "parity": parity,
            "tectonic_version": subprocess.check_output([str(TECTONIC), "--version"], text=True, timeout=30).strip(),
            "bibliography_sha256": bib_sha256,
            "preview_dpi": PREVIEW_DPI,
            "highlight_lengths": highlight_lengths(manuscript["highlights_zh.txt"]),
            "input_sha256": {str(path.relative_to(root)): sha256(path) for path in input_files},
            "codename_hits": {
                "templates": 0, "rendered_manuscript": 0, "localized_tables": 0, "pdf": len(report["codename_hits"]),
            },
        }
        write_json(receipt_path, receipt)
        require(clean_build_zh(report), f"Chinese manuscript compile failed. See {compile_log}")
        pdf = directory / f"{STEM}.pdf"
        pages = pdf_pages(pdf)
        receipt.update(document_checks(directory, manuscript["sections_zh.tex"], tables))

        generated = [directory / f"{STEM}.{suffix}" for suffix in ("pdf", "log", "aux", "bbl", "blg")]
        for source in (*staged_local, *generated):
            destination = paper / source.relative_to(root)
            destination.parent.mkdir(exist_ok=True)
            shutil.copyfile(source, destination)
        previews = render_previews(pdf, root / "previews_zh", pages)
        preview_hashes = publish_previews(previews, paper)
        output_files = [compile_log, *(paper / path.relative_to(root) for path in generated)]
        receipt.update(
            status="PASS",
            pages=pages,
            preview_count=len(previews),
            output_sha256={str(path.relative_to(paper)): sha256(path) for path in output_files},
            preview_sha256=preview_hashes,
        )
        write_json(receipt_path, receipt)
    return receipt


if __name__ == "__main__":
    result = build_manuscript_zh()
    build = result["build"]
    print(
        f"{STEM}: {result['pages']} pages, max overfull {build['max_overfull_hbox_pt']:.3f} pt, "
        f"{build['oversize_floats']} oversized floats, {len(build['missing_characters'])} missing chars, "
        f"{sum(result['codename_hits'].values())} codename hits, {result['cited_keys']}/50 citations"
    )
