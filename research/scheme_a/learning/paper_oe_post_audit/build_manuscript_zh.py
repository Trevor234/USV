"""Build and audit the Chinese two-column manuscript against the English proof."""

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
GRAPHICAL_CAPTION = "双假设观测与时域参考整形的控制流程，以及留出基准和实时软件在环试验的跟踪结果。"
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
% The bibliography starts after \onecolumn, so multicol need not inherit
% the class's body layout option.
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
% The hardware figure and its companion table share one float, with
% separate counters and captions.
\makeatletter
\newcommand{\hardwarefloatpage}{%
  \renewcommand{\paperfigureheight}{.38\textheight}%
  \renewcommand{\paperfigure}[3]{%
    \def\hardwarefigure{%
      \begingroup\def\@captype{figure}\paperfigurecontent{##1}{##2}{##3}\endgroup
      \par\medskip}}}
\makeatother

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

# Match phrases in the emitted English fragments, rather than reimplementing
# their evidence bindings. Numeric slices between the phrases stay intact.
TABLE_TEXT = {
    "Plant, controller and learned horizon-shaping parameters.": "被控对象、控制器与学习式时域整形参数",
    "Component": "组成",
    "Configuration": "配置",
    "Plant dynamics": "船艇动力学",
    "-DOF planar hydrodynamic model, ": " 自由度平面水动力模型，",
    "Decoupled RTI-NMPC": "解耦的 RTI-NMPC",
    " stage parameters": " 个阶段参数",
    "Reference geometry": "参考几何",
    "Independent tangent": "独立路径切向",
    " and shaped heading ": " 与整形后的艏向 ",
    "Disturbance estimate": "扰动估计",
    "Dual-hypothesis WF-ESO with innovation trust gate. Observer poles": "新息门控的双假设世界坐标系扩张状态观测器，极点",
    "Analytic horizon prior": "解析时域先验",
    "Crab gain ": "侧漂补偿增益 ",
    "curvature gain ": "曲率增益 ",
    "ESO decay ": "ESO 衰减系数 ",
    "lead ": "预瞄提前量 ",
    "Equivariant actor": "等变策略网络",
    " parameters (": " 个参数（",
    " weights plus biases)": " 个权重，其余为偏置）",
    "Kinematic consistency": "运动学一致性",
    "Yaw-rate reference derived from the shaped heading sequence": "偏航角速度参考由整形后的艏向序列导出",
    "Equivariant PPO training": "等变 PPO 训练",
    " transitions, ": " 次状态转移，",
    " active channels (zero-padded yaw rate), causal ": " 个有效通道（偏航角速度零填充），",
    "-tick reward, regime centering, ": " 拍因果对齐奖励，工况均值中心化，",
    "warm-start (": "先验热启动（",
    "Strong-Hinge Policy": "强合页策略",
    "Corridor-hinge training": "走廊合页训练",
    "threshold ": "阈值 ",
    "unused yaw-rate penalty ": "失效偏航角速度通道惩罚权重 ",
    "C++ Release footprint": "C++ 发布构建耗时",
    "Actor / horizon pipeline means": "策略网络与时域流程的平均耗时依次为",
    "Calibration leverage, corridor-hinge selection and architectural ablations.": "标定效果、走廊合页权重选择与架构消融",
    "(a) Calibration probe and checkpoint selection": "（a）标定试探与检查点选择",
    "Calibration arm": "标定方法",
    "Peak P95": "峰值 P95",
    "Progress (m)": "进度（m）",
    "Effort": "推力代理",
    "Adaptive GP-ESO": "自适应 GP--ESO",
    "Static GP-ESO": "固定 GP--ESO",
    "Analytic Prior": "解析先验",
    "Mean-Objective Policy": "均值导向策略",
    "Mean-Obj. Policy": "均值导向策略",
    "Medium-Hinge Policy": "中等合页策略",
    "Proposed (locked)": "标定锁定策略",
    "Proposed": "本文方法",
    " seeds": " 个种子",
    "Oracle Trust Gate": "理想信任门控",
    "Crab-Angle Gain": "侧漂补偿增益",
    "Crab + Curvature": "侧漂补偿与曲率",
    "ESO Horizon Decay": "ESO 时域衰减",
    "Lead-Time Sweep": "预瞄提前量扫描",
    "Unconstrained Combo": "无限制组合",
    "Locked Analytic Prior": "锁定的解析先验",
    "(b) Held-out and counterfactual comparisons": "（b）留出与受控对照",
    "Design comparison": "架构对照",
    "Condition or intervention": "条件或干预",
    "Condition": "条件",
    "Observed result": "观测结果",
    "Path-tangent decoupling": "路径切向解耦",
    "Yaw-rate consistency": "偏航角速度一致性",
    "Derived": "严格导出",
    "Soft-Bounded": "软界约束",
    "Uncoupled": "独立偏航修正",
    "Low-excitation trust decay": "低激励信任衰减",
    " peak P95 (mm)": " 峰值 P95（mm）",
    " to ": " 至 ",
    "gate TV": "门控总变差",
    "Second-pass RTI": "第二次 RTI",
    "Threshold": "阈值",
    "Mean peak change": "平均峰值变化",
    "CTE statistics are in mm. Effort is the speed-normalized commanded thrust-effort proxy. ": (
        "横向误差以 mm 计。推力代理指速度归一化指令推力作用量代理。"
    ),
    "Probe logs omit episode peaks and duration. ": "标定试探未记录回合峰值和越廊时长。",
    "Trust-decay entries give post-switch RMSE change, worst post-switch peak change and static total variation (TV) of the gate. ": (
        "信任衰减项依次列出切换后 RMSE 变化、切换后最差峰值变化及静态工况下门控的总变差。"
    ),
    "Second-pass values use the worst-peak cohort.": "第二次 RTI 的数值取自峰值最差的样本组。",
    "Static held-out benchmark over ": "静态留出基准涵盖 ",
    " matched cases.": " 个配对工况",
    "(a) Mean episode CTE RMSE (mm)": "（a）回合横向误差 RMSE 均值（mm）",
    "Controller": "控制器",
    "Pooled": "汇总",
    "In-Dist. to Sign-Rev.": "同分布辨识至反号失配",
    "Sign-Rev. to In-Dist.": "反号失配至同分布辨识",
    "In-Distribution": "同分布辨识",
    "In-Dist.": "同分布辨识",
    "Nominal NMPC": "标称 NMPC",
    "Nominal": "标称设计",
    "Sign-Reversed": "反号失配",
    "Sign-Rev.": "反号失配",
    "CI": "置信区间",
    "Improved": "改善簇数",
    "Tuned ILOS+PID": "整定 ILOS+PID",
    "Thrust-Bias RL": "首步推力 RL",
    "(b) Peak CTE (mm), corridor compliance and control effort": "（b）横向误差峰值（mm）、走廊合规率与推力作用量",
    "Peak CTE": "横向误差峰值",
    "P95 / P99 / max": "P95 / P99 / 最大值",
    "P95/P99/max": "P95/P99/最大值",
    "Corridor": "走廊合规率",
    "Progress": "进度",
    "Fails": "失败数",
    "Paired differences use ": "配对差值基于 ",
    " episode clusters and Analytic Prior as reference. ": " 个回合簇，以解析先验为参照。",
    "Each seed uses the same matched cases. ": "各个种子使用同一组配对工况。",
    "Seed ": "种子 ",
    " mm, Seed ": " mm，种子 ",
    " mm. Seed ": " mm。种子 ",
    " is the calibration-locked policy. ": " 为标定锁定策略。",
    "Legacy episode peaks establish zero-excursion compliance. Legacy durations were unrecorded.": (
        "早期对照方法的走廊合规率依据回合峰值判断，其越廊时长未记录。"
    ),
    "Held-out generalization across ": "泛化基准涵盖 ",
    " unseen maneuver cases.": " 个未见机动工况",
    "Peaks": "峰值",
    "Time": "越廊时长",
    "Completion": "完成率",
    "Hairpin U-Turn": "发夹掉头",
    "Variable S-Curve": "变曲率 S 弯",
    "Survey Lawnmower": "测线割草机",
    "Chicane Slalom": "连续蛇形绕障",
    "CTE is in mm. Differences use Analytic Prior as reference. ": "横向误差以 mm 计，差值以解析先验为参照。",
    "Pooled intervals resample ": "汇总区间基于 ",
    " clusters. Family intervals resample only the distinct route variants within that family. ": (
        " 个航线簇重采样；分航线族的区间仅对该族内不同航线变体重采样。"
    ),
    "Durations refer to CTE above ": "时长对应横向误差超过 ",
    " m. Task completion requires ": " m 的累计时间。任务完成要求达到 ",
    " ordered progress. ": " 的有序进度。",
    "Completion is run / task / corridor compliance. The corridor criterion requires no CTE above ": (
        "完成率依次为运行完成、任务完成和走廊合规率。走廊合规要求横向误差始终不超过 "
    ),
    " m. Proposed pools three seeds.": " m。本文方法汇总三个种子。",
    "Static disturbances, online plant switching and crossing guidance.": "静态扰动、被控对象在线切换与自交路径制导",
    "(a) Static held-out mean CTE RMSE (mm)": "（a）静态留出工况的横向误差 RMSE 均值（mm）",
    "Disturbance": "扰动工况",
    r"\shortstack[r]{{Adaptive}\\{GP-ESO}}": "自适应 GP--ESO",
    r"\shortstack[r]{{Analytic}\\{Prior}}": "解析先验",
    r"\shortstack[r]{{Mean-Obj.}\\{Policy}}": "均值导向策略",
    "Undisturbed": "无外扰",
    "Moderate Wrench": "中等广义力扰动",
    "Strong Wrench": "强广义力扰动",
    "Positioning Noise": "定位噪声",
    "Nominal Combined": "标称复合",
    "Harsh Combined": "严酷复合",
    "(b) Online switching (": "（b）在线切换（",
    " matched cases)": " 个配对工况）",
    "Full / post": "全程 / 切换后",
    "Post": "切换后",
    "max": "最大值",
    "Gate misses": "门控未达标数",
    "/ median (s)": "/ 中位数（s）",
    "Recovery": "恢复时间",
    "(c) Crossing guidance for the Locked Policy": "（c）标定锁定策略的自交路径制导",
    "Course": "航线",
    "Plant / scope": "船体配置或汇总范围",
    "Plant": "船体",
    "Mode": "投影方式",
    r"Complete (\%)": r"完成率（\%）",
    "Jumps": "跳转数",
    "Resets": "重置数",
    "Figure-8": "8 字航线",
    "Monotonic": "单调投影",
    "Discrete": "离散投影",
    "Survey Line": "测线",
    "Switching CTE is in mm. The gate column reports misses among rollouts and the capped median sustained-entry time. ": (
        "切换试验的横向误差以 mm 计。门控列报告未达标数与总回合数，以及持续进入时间（按上限截断）的中位数。"
    ),
    "Recovery is the capped median time inside the physical ": "恢复时间为持续进入实际 ",
    " m corridor. Discrete Figure-8 completion for Adaptive GP-ESO and Analytic Prior was ": (
        " m 走廊所需时间（按上限截断）的中位数。采用离散投影时，自适应 GP--ESO 与解析先验在 8 字航线上的完成率为 "
    ),
    r"\% on both hulls.": r"\%，两种船体结果相同。",
    "Live ROS 2 Jazzy SIL verification of ": "ROS 2 Jazzy 实时软件在环验证，共 ",
    " runs (": " 次试验（",
    " timed solves).": " 次计时求解）",
    "Passed": "通过数",
    "Peak max": "最大峰值",
    r"Paired RMSE changes (mm), 95\% CI and Holm--Wilcoxon tests": r"配对 RMSE 差值（mm）、95\% 置信区间及 Holm 校正的 Wilcoxon 检验",
    "Contrast": "对照",
    " pairs": " 个工况对",
    " clusters": " 个回合簇",
    "Locked vs Static": "标定锁定策略减固定 GP--ESO",
    "Locked vs Adaptive": "标定锁定策略减自适应 GP--ESO",
    "Locked vs Prior": "标定锁定策略减解析先验",
    "Prior vs Adaptive": "解析先验减自适应 GP--ESO",
    "Adaptive vs Static": "自适应 GP--ESO 减固定 GP--ESO",
    "Latency distributions": "时延分布",
    "Timing channel (ms)": "计时通道（ms）",
    "Mean": "均值",
    "Max": "最大值",
    "Solver + policy": "求解器与策略合计",
    "Solver": "求解器",
    "Horizon policy": "时域策略",
    "Prepare to submit": "准备至提交",
    "Freeze to publish": "参考冻结至指令发布",
    "Peak CTE is in mm. ": "横向误差峰值以 mm 计。通过验证的回合包括留出工况 ",
    " held-out and ": " 次及未见工况 ",
    " unseen runs passed. The hairpin RMSE/peak pairs (mm) were ": " 次。发夹掉头的 RMSE / 峰值（mm）依次为",
    ". Contrasts abbreviate the four controller names above. ": "。差值按表中所列顺序相减。超时 ",
    " deadline misses at ": " 次，截止时限 ",
    " ms. Same-basis raw RTI residual P95 / max ": " ms。同基准 RTI 原始残差的 P95 / 最大值为 ",
    ". Normalized P95 / max ": "。归一化残差的 P95 / 最大值为 ",
    ". Worst clone differences (reference, tangent, residual, solve in N, action) ": (
        "。参考、切向、残差、求解（N）与动作的最大复现差异依次为 "
    ),
    ". C++ Release microbenchmarks used ": "。各 C++ 发布构建微基准均迭代 ",
    " iterations each.": " 次。",
    "Tracking under hardware non-idealities across ": "硬件非理想因素下的跟踪表现，共 ",
    " closed-loop runs.": " 次闭环试验",
    "(a) Proposed (3 seeds) minus Analytic Prior": "（a）本文方法（3 个种子）减解析先验",
    " peaks": " 峰值",
    " dur.": " 时长",
    "RMSE rise": "RMSE 增幅",
    "Ideal": "理想执行",
    "Thrust ": "推力不对称 ",
    "Lag (": "执行器滞后（",
    "Delay (": "里程计延迟（",
    " ms)": " ms）",
    "Combined": "组合应力",
    "(b) Worst-case factor and channel masking (peak mm / duration s)": (
        "（b）最差工况的因素对照与通道屏蔽（峰值 mm / 时长 s）"
    ),
    "Prior original": "解析先验·原航线",
    "Prior mirror": "解析先验·镜像",
    "Seed 3 original": "种子 3·原航线",
    "Seed 3 mirror": "种子 3·镜像",
    "Thrust Asym. (": "推力不对称 (",
    "Actuator Lag (": "执行器滞后（",
    "Odom. Delay (": "里程计延迟（",
    "Lag + Odom. Delay": "滞后与里程计延迟",
    "Mask Heading": "屏蔽艏向残差",
    "Mask Lateral": "屏蔽横向残差",
    "Mask Yaw-Rate": "屏蔽偏航角速度",
    "Mask Lead": "屏蔽预瞄提前量",
    "Mask All Residuals": "屏蔽全部学习残差",
    "Peak differences are P95 / P99 / max in mm. Improved counts matched clusters with lower RMSE. ": (
        "峰值差依次为 P95 / P99 / 最大值（mm）。改善簇数统计 RMSE 降低的配对航线簇。"
    ),
    "Duration covers CTE above ": "时长指横向误差超过 ",
    " m. RMSE rise compares each controller with its ideal hardware result (Analytic Prior / Proposed). ": (
        " m 的累计时间。RMSE 增幅以各控制器的理想硬件结果为基准，依次为解析先验 / 本文方法。"
    ),
    "Mirroring swaps the thrust asymmetry. Masking uses the combined non-ideality condition.": (
        "镜像试验交换左右推力不对称设置，屏蔽试验保持组合应力条件。"
    ),
}

# The longest match keeps complete notes and compound controller names intact.
TABLE_PHRASES = re.compile("|".join(
    (r"(?<![A-Za-z])" if phrase[0].isalpha() else "")
    + re.escape(phrase) + (r"(?![A-Za-z])" if phrase[-1].isalpha() else "")
    for phrase in sorted(TABLE_TEXT, key=len, reverse=True)
))


def templates_zh() -> dict[str, str]:
    return {name: (PACKAGE_DIR / "manuscript_zh" / name).read_text(encoding="utf-8") for name in TEMPLATE_FILES}


def citation_keys(source: str) -> set[str]:
    return {key.strip() for keys in CITATION.findall(source) for key in keys.split(",")}


def localized_unexpanded_numbers(source: str) -> list[str]:
    # The English validator already exempts structural table filenames.
    # Present the equivalent English paths so all literal quantities are still checked.
    return unexpanded_numbers(TABLE_INPUT.sub(
        lambda match: rf"\input{{../tables/{match[1].removesuffix('_zh.tex')}.tex}}", source,
    ))


def verify_template_parity(chinese: dict[str, str]) -> dict:
    english = templates()
    for name, content in chinese.items():
        original = english[name.replace("_zh", "")]
        require_clean(content, name)
        require(Counter(TOKEN.findall(content)) == Counter(TOKEN.findall(original)), f"Token parity failed: {name}")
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
    rendered = {name: TOKEN.sub(lambda match: values[match[1]], source)
                for name, source in templates_zh().items()}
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
                # Pure measurement cells, including stacked intervals, must survive verbatim.
                body = re.sub(r"\\raisebox\{[^{}]+\}|\\shortstack\[r\]|\\(?:pm|times|geq|mathrm|,)", "", en_cell)
                if SCIENTIFIC_BODY.fullmatch(NUMBER_IN_CELL.sub("0", body)):
                    require(en_cell == zh_cell, f"Measurement cell changed in {name}: {en_cell}")


def render_tables_zh(sources: dict) -> dict[str, str]:
    tables = {}
    for name, localized_name in zip(MAIN_TABLES, TABLE_FILES, strict=True):
        original = BUILDERS[name](sources)
        localized = TABLE_PHRASES.sub(lambda match: TABLE_TEXT[match[0]], original)
        if localized_name == TABLE_FILES[-1]:
            before = r"\begin{table*}[!tbp]" + "\n" + r"\centering"
            localized = localized.replace(before, before + "\n" + r"\ifdefined\hardwarefigure\hardwarefigure\fi", 1)
        verify_table_parity(original, localized, localized_name)
        require_clean(localized, localized_name)
        tables[localized_name] = localized
    return tables


def stage_cjk_fonts(directory: Path, content: str) -> None:
    # Select the SC face explicitly because each TTC contains multiple regional maps.
    codepoints = set(range(32, 127)) | set(map(ord, content + "\u00a0\u3000…"))
    for filename, family in CJK_FONTS.items():
        location, index = subprocess.check_output(
            ["fc-match", "-f", "%{file}\n%{index}", family], text=True, timeout=30,
        ).splitlines()
        with TTFont(location, fontNumber=int(index), recalcTimestamp=False) as font:
            require(font["name"].getDebugName(6) == Path(filename).stem, f"Incorrect font face: {family}")
            subsetter = Subsetter()
            subsetter.populate(unicodes=codepoints)
            subsetter.subset(font)
            # The regional faces share a CFF name in the collection. Match
            # it to the SC name table so the PDF advertises the selected face.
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
        **report, "only_cached": "using only cached resource files" in transcript,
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
            # Check captions in reading order so wrapped lines are not interleaved
            # with another column. Ignore PDF spacing and XeTeX punctuation variants.
            caption = re.sub(r"\\ref\{([^{}]+)\}", lambda match: expected[match[1]], caption)
            caption_key = re.sub(r"[^\w]+", "", caption)
            require(f"{kind}{index}{caption_key}" in reading_key, f"Missing {kind}{index} caption")

    pages = reading_order.split("\f")
    table_page = [index for index, page in enumerate(pages, 1) if re.search(r"(?m)^\s*表\s*7\s*[:：]", page)]
    reference_page = [index for index, page in enumerate(pages, 1) if re.search(r"(?m)^\s*参考文献\s*$", page)]
    require(len(table_page) == len(reference_page) == 1 and table_page[0] < reference_page[0],
            "Table 7 must be on a page preceding the bibliography")
    return {"cited_keys": len(keys), "main_figures": len(figures), "main_tables": len(tables),
            "table_7_page": table_page[0], "references_page": reference_page[0]}


def publish_previews(previews: list[Path], paper: Path) -> dict[str, str]:
    directory = paper / "previews_zh"
    directory.mkdir(exist_ok=True)
    digests = {path.name: sha256(path) for path in previews}
    with TemporaryDirectory(prefix=".preview-", dir=directory) as temporary:
        staging = Path(temporary)
        for source in previews:
            with (staging / source.name).open("wb") as output:
                output.write(source.read_bytes())
                output.flush()
                os.fsync(output.fileno())
        # Rename completed images so shared-volume readers see one complete version.
        for source in previews:
            (staging / source.name).replace(directory / source.name)
        for stale in directory.glob("page-*.png"):
            if stale.name not in digests:
                stale.unlink()
    for name, digest in digests.items():
        require(sha256(directory / name) == digest, f"Published preview differs: {name}")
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

    with TemporaryDirectory(prefix="oe-manuscript-zh-") as scratch:
        root = Path(scratch)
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
        for name, digest in URL_STYLE_HASHES.items():
            checked_bytes(directory / name, digest)
        stage_cjk_fonts(directory, "\n".join((*manuscript.values(), *tables.values())))

        staged_local = [
            *(directory / name for name in (*manuscript, "references.bib", *URL_STYLE_HASHES, *CJK_FONTS)),
            *(table_dir / name for name in tables),
        ]
        input_files = [*staged_local, *(figures / f"{name}.pdf" for name in FIGURE_NAMES)]
        report, transcript = compile_zh(directory)
        compile_log.write_text(transcript, encoding="utf-8")
        receipt = {
            "schema": "ocean-engineering-manuscript-zh-build-v1", "status": "FAIL",
            "class_options": CLASS_OPTIONS, "build": report, "parity": parity,
            "tectonic_version": subprocess.check_output([str(TECTONIC), "--version"], text=True, timeout=30).strip(),
            "bibliography_sha256": bib_sha256, "preview_dpi": PREVIEW_DPI,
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
            require(sha256(destination) == sha256(source), f"Publication copy differs: {destination.name}")
        previews = render_previews(pdf, root / "previews_zh", pages)
        preview_hashes = publish_previews(previews, paper)
        output_files = [compile_log, *(paper / path.relative_to(root) for path in generated)]
        receipt.update(
            status="PASS", pages=pages, preview_count=len(previews),
            output_sha256={str(path.relative_to(paper)): sha256(path) for path in output_files},
            preview_sha256=preview_hashes,
        )
        write_json(receipt_path, receipt)
    return receipt


if __name__ == "__main__":
    result = build_manuscript_zh()
    build = result["build"]
    print(f"{STEM}: {result['pages']} pages, max overfull {build['max_overfull_hbox_pt']:.3f} pt, "
          f"{build['oversize_floats']} oversized floats, {len(build['missing_characters'])} missing characters, "
          f"{sum(result['codename_hits'].values())} codename hits, {result['cited_keys']}/50 citations")
