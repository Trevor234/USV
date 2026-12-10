"""Validate the frozen inputs, rendered artwork, and published figure manifest."""

import json
from itertools import combinations

import matplotlib.pyplot as plt
import numpy as np
import pytest
from matplotlib.text import Text

from . import generate_paper_figures as figures
from .style import DOUBLE_COL_W, load_frozen_sources

EXPECTED_NAMES = (
    "graphical_abstract", "fig1_architecture", "fig2_equivariance_bilevel", "fig3_energy_pareto",
    "fig4_main_7arm_ablation", "fig5_paired_forest_5seed", "fig6_bidirectional_mismatch",
    "fig7_monotonic_case_study", "fig8_ros2_realtime_gate",
)


@pytest.fixture(scope="module")
def source():
    return load_frozen_sources()


def rendered_labels(fig):
    renderer = fig.canvas.get_renderer()
    labels = [*fig.texts, *(label for legend in fig.legends for label in legend.get_texts())]
    for ax in fig.axes:
        labels.extend(child for child in ax.get_children() if isinstance(child, Text))
        if ax.axison:
            for axis in (ax.xaxis, ax.yaxis):
                lo, hi = sorted(axis.get_view_interval())
                for tick in axis.get_major_ticks():
                    if lo <= tick.get_loc() <= hi:
                        labels.extend((tick.label1, tick.label2))
                labels.append(axis.get_label())
                labels.append(axis.get_offset_text())
    for label in labels:
        if label.get_visible() and label.get_text().strip():
            box = label.get_tightbbox(renderer)
            if box is not None:
                yield label.get_text(), box


@pytest.mark.parametrize("generator", figures.GENERATORS, ids=EXPECTED_NAMES)
def test_generators_have_finite_data_and_readable_layout(source, generator):
    with plt.rc_context():
        figures.apply_oe_style()
        fig = generator(source)
        try:
            width, height = fig.get_size_inches()
            assert width == (10.0 if generator is figures.graphical_abstract else DOUBLE_COL_W)
            assert height > 0
            fig.canvas.draw()
            for ax in fig.axes:
                for line in ax.lines:
                    assert np.isfinite(line.get_xydata()).all()
                for collection in ax.collections:
                    assert np.isfinite(np.asarray(collection.get_offsets())).all()
                    assert all(np.isfinite(path.vertices).all() for path in collection.get_paths())

            labels = list(rendered_labels(fig))
            assert labels
            for label, box in labels:
                assert np.isfinite(box.extents).all(), label
                assert 0 <= box.x0 <= box.x1 <= fig.bbox.width, label
                assert 0 <= box.y0 <= box.y1 <= fig.bbox.height, label
            for (first, a), (second, b) in combinations(labels, 2):
                x_overlap = min(a.x1, b.x1) - max(a.x0, b.x0)
                y_overlap = min(a.y1, b.y1) - max(a.y0, b.y0)
                assert min(x_overlap, y_overlap) <= 2, f"Labels overlap: {first!r} / {second!r}"
        finally:
            plt.close(fig)


def test_manifest_records_all_single_page_pdfs_and_300_dpi_pngs(tmp_path):
    path = figures.generate_paper_figures(tmp_path)
    assert path == tmp_path / "audit" / "wp_p2_figures_manifest.json"
    entries = json.loads(path.read_text(encoding="utf-8"))["figures"]
    assert tuple(entries) == EXPECTED_NAMES
    output = tmp_path / "figures"
    assert len(list(output.iterdir())) == 18
    for name, entry in entries.items():
        pdf = entry["pdf"]
        png = entry["png"]
        assert pdf["pages"] == 1
        assert png["dpi"] == 300
        assert pdf["width_pt"] == (720 if name == "graphical_abstract" else 524.16)
        assert png["width_px"] == (3000 if name == "graphical_abstract" else 2184)
        assert pdf["height_pt"] * 300 / 72 == pytest.approx(png["height_px"], abs=.5)
        for info, suffix in ((pdf, "pdf"), (png, "png")):
            assert info["file"] == f"{name}.{suffix}"
            assert (output / info["file"]).stat().st_size == info["size_bytes"] > 0
    abstract = entries["graphical_abstract"]["png"]
    assert (abstract["width_px"], abstract["height_px"]) == (3000, 1200)


def test_ros2_and_case_study_evidence(source):
    samples = figures.read_cases(source["case_study"])
    trajectory = samples["figure8"]["global"]
    jumps = trajectory[trajectory["jump"] == 1]
    assert len(jumps) == 11
    assert np.count_nonzero(jumps["delta_idx"] < 0) == 6
    assert np.max(np.abs(jumps["delta_idx"])) == 510
    assert samples["figure8"]["monotonic"]["jump"].sum() == 0
    assert np.all(np.diff(samples["figure8"]["monotonic"]["nearest_idx"]) >= 0)

    ros = source["ros2"]
    latency = figures.latency_samples(ros)
    assert len(latency) == 2
    for by_arm in latency.values():
        assert set(by_arm) == set(figures.ROS_ARMS)
        assert sum(map(len, by_arm.values())) == 11_559
    turn = figures.turning_episode(ros)
    assert turn["submitted"] == 107
    assert np.count_nonzero(turn["attenuated"]) == 25
    assert np.max(turn["job_lambda"]) == pytest.approx(.01)
    assert len(turn["ticks"]) == len(turn["heading"]) == len(turn["curvature"]) == len(turn["cte"])


@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf])
def test_metric_rejects_nonfinite_input(bad):
    with pytest.raises(ValueError, match="finite data"):
        figures.metric([{"value": 1}, {"value": bad}], "value")
