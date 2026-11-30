"""Typeset the Chinese WP-D4 proof from the frozen English submission evidence."""

from __future__ import annotations

import json
import re
import subprocess
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from fontTools.subset import Options, Subsetter
from fontTools.ttLib import TTFont
from PIL import Image

from . import build_paper_tables as english_tables
from .build_manuscript import PREVIEW_DPI, TOKEN, highlight_lengths, pdf_pages, write_json
from .build_verify_bib import ENTRY
from .manuscript_evidence import manuscript_values, sha256
from .style import PACKAGE_DIR, PAPER_DIR, TECTONIC, checked_bytes, load_frozen_sources, require
from .verify_latex import URL_STYLE_HASHES, passed, run_tex
from .verify_paper_submission import BIBITEM, CAPTION, NUMBER, cited_keys

STEM = "main_twocol_zh"
CLASS_OPTIONS = "final,5p,twocolumn,authoryear"
TEMPLATE_FILES = ("frontmatter_zh.tex", "sections_zh.tex", "highlights_zh.txt")
TABLE_RENDERERS = (
    english_tables.parameter_table, english_tables.calibration_table, english_tables.heldout_table,
    english_tables.regime_table, english_tables.ros_table,
)
TABLE_FILES = tuple(f"{Path(name).stem}_zh.tex" for name in english_tables.MAIN_FILES[:-1])
FIGURES = (
    "fig1_architecture", "fig2_leverage_and_multiseed", "fig3_heldout_comparison",
    "fig4_regime_and_paired", "fig5_online_switching_e1", "fig6_guidance_figure8_e2",
    "fig7_ros2_live_audit",
)
GRAPHICAL_CAPTION = "双假设观测与时域整形的控制流程，以及留出基准和 ROS 闭环仿真审核的跟踪结果。"
CJK_FONTS = {
    "NotoSerifCJKsc-Regular.otf": "Noto Serif CJK SC:style=Regular",
    "NotoSerifCJKsc-Bold.otf": "Noto Serif CJK SC:style=Bold",
    "NotoSansCJKsc-Regular.otf": "Noto Sans CJK SC:style=Regular",
    "NotoSansCJKsc-Bold.otf": "Noto Sans CJK SC:style=Bold",
}

DOCUMENT = r"""
\usepackage{amsmath,amssymb,amsthm,booktabs,graphicx,xurl,etoolbox}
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
\linespread{1.08}
\raggedbottom
\setlength{\emergencystretch}{1.8em}
\renewcommand{\topfraction}{.94}
\renewcommand{\dbltopfraction}{.96}
\setcounter{dbltopnumber}{3}
\renewcommand{\textfraction}{.04}
\renewcommand{\floatpagefraction}{.58}
\renewcommand{\dblfloatpagefraction}{.66}

\abstracttitle{摘要}
\keywordtitle{关键词}
\keywordtitlesep{：}
\patchcmd{\keyword}{\unskip, }{\unskip、}{}{%
  \PackageError{paper-zh}{Cannot localize elsarticle keyword separator}{}}
\patchcmd{\keyword}{\textit}{\textbf}{}{%
  \PackageError{paper-zh}{Cannot set the Chinese keyword heading upright}{}}
\makeatletter
\renewcommand{\@elsarticlegrabstitle}{图文摘要}
\let\@afterindentfalse\@afterindenttrue
\patchcmd{\MaketitleBox}{\normalsize\elsauthors\par\vskip10pt
    \footnotesize\itshape\elsaddress\par\vskip36pt}{%
    \ifx\elsauthors\@empty\else\normalsize\elsauthors\par\vskip10pt\fi
    \ifx\elsaddress\@empty\else\footnotesize\itshape\elsaddress\par\vskip12pt\fi
}{}{\PackageError{paper-zh}{Cannot adjust elsarticle title spacing}{}}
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
\newcommand{\paperfigure}[3]{%
  \begin{figure*}[tp]
  \centering\includegraphics[width=\linewidth,height=.46\textheight,keepaspectratio]{../figures/#1.pdf}
  \caption{#3}\label{#2}\end{figure*}}

\journal{Ocean Engineering}
\begin{document}
\begin{frontmatter}
\input{frontmatter_zh}
\end{frontmatter}
\setlength{\parindent}{2em}
\begin{figure*}[tp]
\centering
\includegraphics[width=\linewidth,height=.29\textheight,keepaspectratio]{../figures/graphical_abstract.pdf}
\par\smallskip\textbf{图文摘要}\enspace GRAPHICAL_CAPTION
\end{figure*}
\input{sections_zh}

\raggedright
\interlinepenalty=10000
\bibliographystyle{elsarticle-harv}
\bibliography{references}
\end{document}
"""

# Localize the shared renderers' text, leaving their data selection, formatting,
# comparison statistics, and panel boundaries in one place.
TABLE_TEXT = {
    "Vessel, controller, training and deployment parameters.": "艇体、控制器、训练与部署参数",
    "Component": "组成",
    "Frozen configuration": "冻结配置",
    "Vessel model": "艇体模型",
    "Mass ": "质量 ",
    "kg, yaw inertia ": "kg，艏摇转动惯量 ",
    r"kg\,m\(^2\), thruster lever arm ": r"kg\,m\(^2\)，推进器力臂 ",
    "m and contract cruise speed ": "m，约定巡航速度 ",
    "m/s.": "m/s。",
    " s, thrust ": " s，单个推进器推力 ",
    " N per thruster, slew limit ": " N，推力变化率上限 ",
    " N/s. ": " N/s。",
    "Dual-hypothesis WF-ESO": "双假设 WF-ESO",
    "Force/moment poles ": "力与力矩通道极点 ",
    "The GP-on and GP-off hypotheses inform the trust gate.": "门控根据启用和停用 GP 的两种假设确定信任权重。",
    "c02 trust gate": "c02 信任门控",
    "score clip ": "评分限幅 ",
    "D12 analytic prior": "D12 解析先验",
    "Crab gain ": "斜航补偿增益 ",
    "curvature gain ": "曲率增益 ",
    "yaw bound ": "航向限幅 ",
    "yaw decay ": "航向衰减 ",
    "v9 deployed actor": "v9 部署策略网络",
    "reflection parity ": "反射奇偶性 ",
    "normalized observation clip ": "归一化观测限幅 ",
    "Nominal ": "标称 ",
    "stage curvature gain ": "逐阶段曲率增益 ",
    "v9 residual bounds": "v9 残差界",
    "ESO decay clip ": "ESO 衰减限幅 ",
    "Lateral decay ": "横向偏移衰减 ",
    "lead reference ": "前置时间参考值 ",
    "lead ": "前置时间 ",
    "v9 action scales": "v9 动作尺度",
    "for yaw, lateral offset, yaw rate and lead.": "依次对应航向、横向偏移、艏摇角速度和前置时间。",
    "PPO schedule (s42)": "PPO 训练计划（s42）",
    " transitions, ": " 次状态转移，",
    " parallel environments, initial learning rate ": " 个并行环境，初始学习率 ",
    "entropy coefficient ": "熵系数 ",
    "initial log standard deviation ": "初始对数标准差 ",
    "Evaluation every ": "每 ",
    " transitions with ": " 次状态转移评估一次，每次 ",
    " episodes.": " 个回合。",
    "Deployed footprint": "部署开销",
    " actor weights and biases.": " 个策略网络权重与偏置。",
    "C++ Release means ": "C++ Release 构建的平均耗时为 ",
    " ms (actor) and ": " ms（策略网络）和 ",
    " ms (horizon pipeline).": " ms（时域处理流水线）。",
    "Calibration leverage and multi-seed results.": "标定探测与多随机种子结果",
    "WP-D0 probes, ": "WP-D0 探测，每个候选配置 ",
    " cases per candidate.": " 个工况。",
    "Candidate": "候选配置",
    "Axis": "探测维度",
    "CTE (mm)": "CTE（mm）",
    "Prog. (m)": "进度（m）",
    "E/m norm": "归一化作用量",
    "TV/step (N)": "每步推力总变差（N）",
    "Fails": "失败次数",
    "anchors": "基准",
    "A-curvature": "A（曲率）",
    "Probes shown are the lowest mean-CTE candidates among the fewest solver failures in "
    "each axis, alongside the trust-gate anchors and the locked D12 prior.": (
        "各维度列出求解失败次数最少且平均 CTE 最低的探测配置，并列出门控基准和锁定的 D12 先验。"
    ),
    english_tables.CTE_NOTE: "CTE 为各回合横向跟踪误差均方根的算术平均值，单位为毫米。",
    "WP-D1 calibration, ": "WP-D1 标定，每个检查点 ",
    " cases per checkpoint.": " 个工况。",
    "Seed": "随机种子",
    "Best-CTE (mm)": "最优 CTE（mm）",
    "Final (mm)": "最终 CTE（mm）",
    "Best fails": "最优检查点失败次数",
    "Final fails": "最终检查点失败次数",
    "Seed mean and SD": "跨种子均值与标准差",
    "Locked median ": "锁定的中位数检查点为 ",
    "D12 calibration CTE ": "D12 标定 CTE 为 ",
    " best-CTE and ": " 个最优 CTE 检查点及 ",
    " final policies beat D12.": " 个最终策略优于 D12。",
    " solver failures across checkpoints.": " 为所有检查点的求解失败比例。",
    "Held-out Suite A/B. (a) ": "A/B 组留出试验 （a）每种控制器 ",
    " paired cases per controller.": " 个配对工况",
    "Controller": "控制器",
    "Pooled": "汇总",
    "Nominal": "标称",
    "Neg. comb.": "负组合",
    "Neg. combination": "负组合",
    "Tuned LOS+PID": "整定后 LOS+PID",
    "Nominal NMPC": "标称 NMPC",
    "v8 smooth": "v8 平滑版",
    "v9 (5 seeds)": "v9（5 个种子）",
    "The seed summary reports mean and sample SD. ": "跨种子汇总报告均值与样本标准差。求解失败 ",
    " solver failures.": " 次。",
    "Progress, effort and thrust variation are pooled here.": "本表中的进度、作用量和推力总变差均为汇总结果。",
    english_tables.ENERGY_NOTE: r"归一化作用量为按航速归一化的单位距离推力作用量代理指标（\(\mathrm{N^2\,s\,m^{-1}}\)）。",
    "Held-out Suite A/B (continued). (b) Pooled paired CTE comparisons.": "A/B 组留出试验（续） （b）汇总 CTE 的配对比较",
    "Target": "目标策略",
    "Comparator": "对照",
    r"95\% CI (mm)": r"95\% 置信区间（mm）",
    "Family": "检验族",
    "Exploratory": "探索性",
    "Frozen": "冻结",
    "Differences are target minus comparator. Intervals use paired bootstrap resampling. "
    "Frozen Holm corrections span all 12 scopes and five planned comparators per target. "
    "The three additional pooled comparisons use their own exploratory Holm family. "
    "The five-seed tests average CTE across policy seeds within each matched case.": (
        "差值为目标策略减去对照。区间采用配对自助重采样。冻结的 Holm 校正涵盖所有 12 个统计范围"
        "和每种目标策略预设的五种对照。其余三项汇总比较构成独立的探索性 Holm 检验族。"
        "五种子检验在每个匹配工况内对各随机种子的 CTE 取平均。"
    ),
    "Regime, switching and guidance tests. (a) Held-out regime CTE (mm).": "扰动工况、对象切换与制导试验 （a）留出扰动工况的 CTE（mm）",
    "Regime": "扰动工况",
    "$N$/arm": "$N$/控制器",
    "R0 clean": "R0 无附加扰动",
    "R1 wrench mod": "R1 中等外力与力矩",
    "R2 wrench strong": "R2 强外力与力矩",
    "R3 noise rtk": "R3 RTK 噪声",
    "R4 combined nominal": "R4 标称组合扰动",
    "R5 combined harsh": "R5 强组合扰动",
    "The five-seed column gives the mean and sample SD across seeds.": "五种子列给出跨随机种子的均值与样本标准差。",
    "Regime, switching and guidance tests (continued).": "扰动工况、对象切换与制导试验（续）",
    "Suite E1 online switching.": "E1 组在线切换。",
    "Direction": "切换方向",
    "Post (mm)": "切换后 CTE（mm）",
    r"$\beta$ threshold": r"$\beta$ 阈值",
    "Reached": "达到阈值",
    "Mean (s)": "平均恢复时间（s）",
    r"Pos.\(\to\)neg.": r"正\(\to\)负",
    r"Neg.\(\to\)pos.": r"负\(\to\)正",
    "Unreached": "未达到",
    "Positive is Manifest and negative is the negative-combination plant. Switch at ": "表中「正」指 Manifest 被控对象，「负」指负组合被控对象。切换发生于 ",
    r" s. Recovery is the first post-switch tick with $\beta$ at or below the threshold for "
    r"Pos.$\to$neg. and at or above it for Neg.$\to$pos. Mean time uses reached episodes.": (
        r" s。由正转负时，恢复定义为切换后 $\beta$ 首次达到或低于阈值的周期。由负转正时，"
        r"则以 $\beta$ 首次达到或高于阈值为准。平均恢复时间仅按达到阈值的回合计算。"
    ),
    "Suite E2 guidance.": "E2 组制导。",
    "Course": "航迹",
    "Plant": "被控对象",
    r"Completion (\%)": r"完成率（\%）",
    "Jumps": "跳变次数",
    "Resets": "重置次数",
    "Figure-8": "8 字形",
    "Survey line": "测线",
    "Each cell lists monotonic / discrete mode for the same course, plant and controller. "
    "Resets are backward index resets.": "同一航迹、对象和控制器的结果按单调进度／离散投影的顺序列出。重置指索引向后重置。",
    "Live ROS 2 Jazzy simulation audit.": "ROS 2 Jazzy 实时闭环仿真审核",
    "Passes": "通过次数",
    " runs passed. The three-arm core had ": " 次运行通过审核。三种控制器构成的核心组有 ",
    " passes.": " 次通过。",
    "Paired CTE, v9 s42 minus comparator.": "CTE 配对比较，v9 s42 减去对照。",
    "Unit": "配对单位",
    "Case pairs": "工况对",
    "Episode clusters": "回合簇",
    "Episode-cluster pairs average over the plant profiles within each episode. "
    "Holm adjustment covers the planned contrasts separately for each pairing unit.": (
        "回合簇配对在各回合内部跨对象配置取平均。对每种配对单位的预设比较分别实施 Holm 校正。"
    ),
    "Live ROS 2 simulation audit (continued).": "ROS 2 实时闭环仿真审核（续）",
    "Timing and deadlines.": "耗时与截止时限。",
    "Policy (ms)": "策略（ms）",
    r"Solver +\\policy (ms)": r"求解器与\\策略（ms）",
    r"Freeze to\\publish (ms)": r"冻结至\\发布（ms）",
    r" ms\\misses": r" ms\\超时次数",
    "All runs": "全部运行",
    "Latency cells give mean / P99 of recorded samples. Job deadline rejections ": "延迟按记录样本的均值／P99 报告。到期拒绝的任务数为 ",
    "Worker original deadline misses ": "工作线程错过原截止时限的次数为 ",
    "Worst absolute clone discrepancies.": "回放最大绝对差异。",
    "Reference": "参考量",
    "Residual": "残差",
    "Solve (N)": "求解结果（N）",
    "Horizon action": "时域动作",
    "Inactive": "未启用",
    "C++ Release microbenchmark, ": "C++ Release 微基准，每项测量迭代 ",
    " iterations per measurement. Actor mean / P99 is ": " 次。策略网络耗时的均值／P99 为 ",
    "Horizon pipeline mean / P99 is ": "时域处理流水线耗时的均值／P99 为 ",
    "Maximum absolute Python--C++ parity deviation was ": "Python 与 C++ 的最大绝对差异为 ",
}
TABLE_TEXT_PATTERN = re.compile("|".join(map(re.escape, sorted(TABLE_TEXT, key=len, reverse=True))))


def render_tables_zh(sources: dict) -> dict[str, str]:
    tables = {}
    for name, render in zip(TABLE_FILES, TABLE_RENDERERS, strict=True):
        original = render(sources)
        translated = TABLE_TEXT_PATTERN.sub(lambda match: TABLE_TEXT[match[0]], original)
        require(NUMBER.findall(translated) == NUMBER.findall(original), f"Numeric table drift in {name}")
        # Use Chinese sentence punctuation after measurements and across panel notes.
        translated = re.sub(r"\.(?= *(?:[\u3400-\u9fff]|[}\\\n]))", "。", translated)
        tables[name] = "% 根据冻结证据生成。\n" + translated
    return tables


def templates_zh() -> dict[str, str]:
    return {name: (PACKAGE_DIR / "manuscript_zh" / name).read_text(encoding="utf-8") for name in TEMPLATE_FILES}


def render_manuscript_zh(sources: dict) -> dict[str, str]:
    values = manuscript_values(sources)
    rendered = {name: TOKEN.sub(lambda match: values[match[1]], template)
                for name, template in templates_zh().items()}
    require(all(TOKEN.search(content) is None for content in rendered.values()), "Unexpanded Chinese template token")
    rendered[f"{STEM}.tex"] = (
        rf"\documentclass[{CLASS_OPTIONS}]{{elsarticle}}" + "\n"
        + DOCUMENT.replace("GRAPHICAL_CAPTION", GRAPHICAL_CAPTION)
    )
    return rendered


def stage_cjk_fonts(directory: Path, content: str) -> None:
    # Use the SC faces' own character maps. The Noto collections share a CFF
    # name across regions and selecting a TTC face via XeTeX is ambiguous.
    codepoints = set(range(32, 127)) | set(map(ord, content + "\u00a0\u3000…"))
    for name, family in CJK_FONTS.items():
        location, index = subprocess.check_output(
            ["fc-match", "-f", "%{file}\n%{index}", family], text=True, timeout=30,
        ).splitlines()
        with TTFont(location, fontNumber=int(index), recalcTimestamp=False) as font:
            require(font["name"].getDebugName(6) + ".otf" == name, f"Unexpected font face for {family}")
            options = Options()
            options.name_IDs = ["*"]
            subsetter = Subsetter(options=options)
            subsetter.populate(unicodes=codepoints)
            subsetter.subset(font)
            font.save(directory / name)


def compile_zh(directory: Path) -> tuple[dict, str]:
    report, transcript = run_tex(directory, STEM)
    log = directory / f"{STEM}.log"
    raw = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
    return {**report, "only_cached": True,
            "missing_characters": re.findall(r"^.*Missing character.*$", raw, re.M)}, transcript


def document_checks(directory: Path, sections: str, tables: dict[str, str]) -> dict:
    bib = (directory / "references.bib").read_text(encoding="utf-8")
    keys = {match[2] for match in ENTRY.finditer(bib)}
    bbl = BIBITEM.findall((directory / f"{STEM}.bbl").read_text(encoding="utf-8"))
    require(len(keys) == len(bbl) == 50 and keys == set(bbl) == cited_keys(sections), "Citation inventory drift")
    figures = re.findall(r"\\paperfigure\{([^{}]+)\}\{(fig:[^{}]+)\}\{([^{}]+)\}", sections)
    require(tuple(name for name, _, _ in figures) == FIGURES, "Main figure inventory drift")
    require(tuple(re.findall(r"\\input\{\.\./tables_zh/([^{}]+)\}", sections)) == TABLE_FILES,
            "Main table inventory drift")

    table_labels = re.findall(r"\\label\{(tab:[^{}]+)\}", "\n".join(tables.values()))
    refs = {(kind, label) for kind, label in re.findall(r"(图|表)~\\ref\{([^{}]+)\}", sections)}
    require(len(table_labels) == 5 and {("表", label) for label in table_labels} <= refs
            and {("图", label) for _, label, _ in figures} <= refs, "Missing explicit figure or table reference")
    aux = (directory / f"{STEM}.aux").read_text(encoding="utf-8")
    labels = dict(re.findall(r"\\newlabel\{((?:fig|tab):[^{}]+)\}\{\{(\d+)\}", aux))
    expected_labels = {**{label: str(i) for i, (_, label, _) in enumerate(figures, 1)},
                       **{label: str(i) for i, label in enumerate(table_labels, 1)}}
    require(labels == expected_labels, f"Unexpected figure or table numbering: {labels}")

    pdf = directory / f"{STEM}.pdf"
    extracted = subprocess.check_output(["pdftotext", str(pdf), "-"], text=True, timeout=30)
    require(not re.search(r"^\s*(?:Abstract\s*$|Keywords\s*:|References\s*$|Graphical Abstract\s*$|Preprint\b)",
                          extracted, re.M | re.I), "Unlocalized PDF heading or footer")
    compact = re.sub(r"\s+", "", extracted)
    for heading in ("摘要", "关键词：", "参考文献", "图文摘要", "数据与代码可用性", "作者声明",
                    "定理1", "命题1", "命题2"):
        require(heading in compact, f"Missing PDF heading: {heading}")
    require(compact.count("证明.") == 3, "Missing proof headings in PDF")
    captions = [GRAPHICAL_CAPTION, *(caption for _, _, caption in figures),
                *(caption for table in tables.values() for caption in CAPTION.findall(table))]
    # Poppler can put adjacent CJK punctuation on separate lines.
    letters = re.sub(r"[\W_]+", "", extracted)
    for caption in captions:
        require(re.sub(r"[\W_]+", "", caption) in letters, f"Caption absent from PDF: {caption}")
    return {"cited_keys": len(keys), "main_figures": len(figures), "main_tables": len(table_labels),
            "table_floats": sum(content.count(r"\begin{table*}") for content in tables.values())}


def render_previews_zh(pdf: Path, directory: Path, pages: int) -> list[Path]:
    directory.mkdir(exist_ok=True)
    names = [f"page-{i:02d}.png" for i in range(1, pages + 1)]
    with TemporaryDirectory(prefix=".raster-", dir=directory) as scratch:
        for i, name in enumerate(names, start=1):
            # Poppler writes a PNG in several chunks. Buffer stdout so the
            # publication filesystem receives each complete image at once.
            png = subprocess.check_output(
                ["pdftoppm", "-png", "-r", str(PREVIEW_DPI), "-f", str(i), "-l", str(i), "-singlefile", str(pdf)],
                timeout=30,
            )
            with Image.open(BytesIO(png)) as image:
                require(image.format == "PNG" and all(abs(dpi - PREVIEW_DPI) < .1 for dpi in image.info["dpi"]),
                        f"Invalid preview: {name}")
                image.verify()
            path = Path(scratch) / name
            path.write_bytes(png)
            require(path.read_bytes() == png, f"Preview write failed: {name}")
        for stale in directory.glob("page-*.png"):
            if stale.name not in names:
                stale.unlink()
        paths = [directory / name for name in names]
        for path in paths:
            (Path(scratch) / path.name).replace(path)
    return paths


def build_manuscript_zh(paper: Path = PAPER_DIR) -> dict:
    sources = load_frozen_sources()
    manuscript = render_manuscript_zh(sources)
    tables = render_tables_zh(sources)
    lengths = highlight_lengths(manuscript["highlights_zh.txt"])
    require(max(lengths) <= 85, "Chinese highlights exceed 85 characters")
    directory, table_dir, audit = (paper / name for name in ("manuscript_zh", "tables_zh", "audit"))
    for path, files in ((directory, manuscript), (table_dir, tables)):
        path.mkdir(exist_ok=True)
        for name, content in files.items():
            (path / name).write_text(content, encoding="utf-8")
    audit.mkdir(exist_ok=True)
    english = paper / "manuscript"
    bib_sha256 = json.loads((audit / "bibliography_audit.json").read_text(encoding="utf-8"))["bibliography_sha256"]
    staged_assets = {"references.bib": bib_sha256, **URL_STYLE_HASHES}
    for name, digest in staged_assets.items():
        (directory / name).write_bytes(checked_bytes(english / name, digest))
        require(sha256(directory / name) == digest, f"Staged file hash differs: {name}")
    stage_cjk_fonts(directory, "\n".join((*manuscript.values(), *tables.values())))
    input_files = (*(directory / name for name in (*manuscript, *staged_assets, *CJK_FONTS)),
                   *(table_dir / name for name in tables),
                   *(paper / "figures" / f"{name}.pdf" for name in (*FIGURES, "graphical_abstract")))

    for suffix in ("pdf", "log", "aux", "bbl", "blg"):
        (directory / f"{STEM}.{suffix}").unlink(missing_ok=True)
    report, transcript = compile_zh(directory)
    log = audit / f"{STEM}_compile.log"
    log.write_text(transcript, encoding="utf-8")
    receipt = {"schema": "paper-oe-v9-manuscript-zh-build-v1",
               "status": "FAIL", "class_options": CLASS_OPTIONS, "build": report,
               "tectonic_version": subprocess.check_output([str(TECTONIC), "--version"], text=True).strip(),
               "bibliography_sha256": bib_sha256, "preview_dpi": PREVIEW_DPI, "highlight_lengths": lengths,
               "input_sha256": {str(path.relative_to(paper)): sha256(path) for path in input_files}}
    receipt_path = audit / "manuscript_zh_build.json"
    write_json(receipt_path, receipt)
    require(passed(report) and not report["missing_characters"], f"Chinese manuscript compile failed. See {log}")

    pdf = directory / f"{STEM}.pdf"
    pages = pdf_pages(pdf)
    receipt.update(document_checks(directory, manuscript["sections_zh.tex"], tables))
    previews = render_previews_zh(pdf, paper / "previews_zh", pages)
    output_files = (pdf, log, *(directory / f"{STEM}.{suffix}" for suffix in ("log", "aux", "bbl", "blg")))
    receipt.update(
        status="PASS", pages=pages, preview_count=len(previews),
        output_sha256={str(path.relative_to(paper)): sha256(path) for path in output_files},
        preview_sha256={str(path.relative_to(paper)): sha256(path) for path in previews},
    )
    write_json(receipt_path, receipt)
    return receipt


if __name__ == "__main__":
    result = build_manuscript_zh()
    build = result["build"]
    print(f"{STEM}: {result['pages']} pages, max overfull {build['max_overfull_hbox_pt']:.3f} pt, "
          f"{build['oversize_floats']} oversized floats, {len(build['missing_characters'])} missing glyphs, "
          f"{result['cited_keys']}/50 citations, {result['preview_count']} previews")
