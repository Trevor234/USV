#!/usr/bin/env python3
"""Pack a compact, self-contained (~2.5 MB) Colab bundle for Route B Tier 1 PPO training.

Includes only the exact Python closure, usv_rl package, zero-ROS usv_acados C/C++ sources,
energy contract v2, pooled GP snapshot, and frozen v10.1 s101 baseline JSON for on-Colab A/B checks.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
from typing import Any

THIS_DIR = Path(__file__).resolve().parent
LEARNING_DIR = THIS_DIR.parent
WORKTREE = LEARNING_DIR.parents[2]

COLAB_FILES = (
    "CMakeLists.usv_acados_standalone.txt",
    "build_usv_acados_colab.sh",
    "import_colab_results.py",
)

DEFAULT_USV_RL_PKG = Path("/home/trevor/USV/usv_rl/usv_rl")
DEFAULT_CONTRACT = WORKTREE / "research/scheme_a/src/usv_research_safety_cpp/model/contract_controlled_sim_energy_v2.json"
DEFAULT_GP_POOLED = Path(
    "/home/trevor/MPC/03_方案A_研发全周期产物库/08_后续研发与新批次产物/"
    "scheme_A_gp_ppo_20261118_work/gp_models/pooled/gp_snapshot.json"
)
DEFAULT_V10_1_BASELINE = (
    WORKTREE / "build/rl_models_v10_routeb/route_b_pure_4d_v10_1_s101/best_pareto/route_b_policy.json"
)
DEFAULT_OUT_TAR = WORKTREE / "build/colab_bundles/route_b_tier1_colab_bundle.tar.gz"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_rev(repo: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def _add_file(
    tf: tarfile.TarFile,
    src: Path,
    arcname: str,
    manifest_files: list[dict[str, Any]],
    *,
    executable: bool = False,
) -> None:
    data = src.read_bytes()
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mode = 0o755 if executable else 0o644
    tf.addfile(info, io.BytesIO(data))
    manifest_files.append({"path": arcname, "bytes": len(data), "sha256": _sha256_bytes(data)})


def build_bundle(
    *,
    out_tar: Path,
    usv_rl_pkg: Path = DEFAULT_USV_RL_PKG,
    contract_path: Path = DEFAULT_CONTRACT,
    gp_snapshot: Path = DEFAULT_GP_POOLED,
    v10_1_baseline: Path | None = DEFAULT_V10_1_BASELINE,
) -> dict[str, Any]:
    usv_acados_dir = WORKTREE / "research/scheme_a/src/usv_acados"
    for label, p in (
        ("usv_acados", usv_acados_dir),
        ("usv_rl", usv_rl_pkg),
        ("contract", contract_path),
        ("gp_snapshot", gp_snapshot),
    ):
        if not p.exists():
            raise FileNotFoundError(f"Missing required {label} path: {p}")

    out_tar = Path(out_tar)
    out_tar.parent.mkdir(parents=True, exist_ok=True)
    manifest_files: list[dict[str, Any]] = []

    with tarfile.open(out_tar, "w:gz") as tf:
        # 1) All top-level Python modules in research/scheme_a/learning/ (covers dynamic import_module)
        for src in sorted(LEARNING_DIR.glob("*.py")):
            if src.is_file():
                _add_file(tf, src, f"research/scheme_a/learning/{src.name}", manifest_files)

        # 2) Colab helper scripts
        for fname in COLAB_FILES:
            src = THIS_DIR / fname
            if not src.is_file():
                raise FileNotFoundError(f"Missing colab file: {src}")
            _add_file(
                tf,
                src,
                f"research/scheme_a/learning/colab/{fname}",
                manifest_files,
                executable=fname.endswith(".sh"),
            )

        # 3) Zero-ROS usv_acados C/C++ sources + vendored codegen (no build/test junk)
        for sub in ("include", "src", "acados_generated"):
            root = usv_acados_dir / sub
            for fpath in sorted(root.rglob("*")):
                if fpath.is_file() and "__pycache__" not in fpath.parts:
                    rel = fpath.relative_to(WORKTREE).as_posix()
                    _add_file(tf, fpath, rel, manifest_files)

        # 3b) Pure-Python closed-loop runner helper imported by diagnose_gp_regression
        runner_py = WORKTREE / "research/scheme_a/src/usv_research_safety_cpp/scripts/run_scheme_a_closed_loop.py"
        if not runner_py.is_file():
            raise FileNotFoundError(f"Missing helper script: {runner_py}")
        _add_file(
            tf,
            runner_py,
            "research/scheme_a/src/usv_research_safety_cpp/scripts/run_scheme_a_closed_loop.py",
            manifest_files,
        )

        # 4) usv_rl Python package
        for fpath in sorted(usv_rl_pkg.rglob("*.py")):
            if "__pycache__" not in fpath.parts:
                rel = "usv_rl/" + fpath.relative_to(usv_rl_pkg).as_posix()
                _add_file(tf, fpath, rel, manifest_files)

        # 5) Data assets + optional v10.1 s101 baseline snapshot
        _add_file(tf, contract_path, "assets/contract_controlled_sim_energy_v2.json", manifest_files)
        _add_file(tf, gp_snapshot, "assets/gp_snapshot_pooled.json", manifest_files)
        has_v10_1 = bool(v10_1_baseline and Path(v10_1_baseline).is_file())
        if has_v10_1:
            _add_file(tf, Path(v10_1_baseline), "assets/v10_1_s101_baseline_policy.json", manifest_files)

        manifest = {
            "schema_version": "route-b-tier1-colab-bundle-v1",
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "git_commit": _git_rev(WORKTREE),
            "file_count": len(manifest_files),
            "total_uncompressed_bytes": sum(f["bytes"] for f in manifest_files),
            "includes_v10_1_baseline": has_v10_1,
            "files": manifest_files,
        }
        mbytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
        minfo = tarfile.TarInfo(name="bundle_manifest.json")
        minfo.size = len(mbytes)
        minfo.mode = 0o644
        tf.addfile(minfo, io.BytesIO(mbytes))

    tar_bytes = out_tar.stat().st_size
    manifest["tarball_path"] = str(out_tar)
    manifest["tarball_bytes"] = tar_bytes
    manifest["tarball_sha256"] = _sha256_bytes(out_tar.read_bytes())
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Pack Route B Tier 1 Colab training bundle.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_TAR)
    parser.add_argument("--usv-rl", type=Path, default=DEFAULT_USV_RL_PKG)
    parser.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--gp-snapshot", type=Path, default=DEFAULT_GP_POOLED)
    parser.add_argument("--v10-1-baseline", type=Path, default=DEFAULT_V10_1_BASELINE)
    args = parser.parse_args()

    res = build_bundle(
        out_tar=args.out,
        usv_rl_pkg=args.usv_rl,
        contract_path=args.contract,
        gp_snapshot=args.gp_snapshot,
        v10_1_baseline=args.v10_1_baseline,
    )
    print(f"Packed Colab bundle: {res['tarball_path']}")
    print(f"  files      : {res['file_count']}")
    print(f"  unpacked   : {res['total_uncompressed_bytes'] / 1024:.1f} KiB")
    print(f"  compressed : {res['tarball_bytes'] / 1024:.1f} KiB ({res['tarball_bytes'] / (1024 * 1024):.2f} MiB)")
    print(f"  sha256     : {res['tarball_sha256']}")
    print(f"  v10.1 base : {res['includes_v10_1_baseline']}")


if __name__ == "__main__":
    main()
