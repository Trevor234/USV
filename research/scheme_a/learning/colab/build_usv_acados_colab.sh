#!/usr/bin/env bash
# Zero-ROS standalone builder for acados v0.5.4 + libusv_acados_backend.so (Colab / Linux x86_64).
# Produces a self-contained directory containing:
#   libusv_acados_backend.so, libacados.so, libhpipm.so, libblasfeo.so* (all $ORIGIN RPATH).
# Supports Google Drive caching so reconnects restore the native solver in < 5 seconds.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_USV_ACADOS_SRC="$(cd "${SCRIPT_DIR}/../../src/usv_acados" 2>/dev/null && pwd || true)"

USV_ACADOS_SRC="${USV_ACADOS_SRC:-$DEFAULT_USV_ACADOS_SRC}"
OUT_LIB_DIR="${OUT_LIB_DIR:-${PWD}/native_lib}"
WORK_BUILD_DIR="${WORK_BUILD_DIR:-/tmp/usv_acados_colab_build}"
CACHE_DIR="${CACHE_DIR:-}"
ACADOS_SRC="${ACADOS_SRC:-}"
ACADOS_TAG="${ACADOS_TAG:-v0.5.4}"
ACADOS_REPO_URL="${ACADOS_REPO_URL:-https://github.com/acados/acados.git}"
JOBS="${JOBS:-$(nproc 2>/dev/null || echo 2)}"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]
  --usv-acados-src PATH   Path to research/scheme_a/src/usv_acados (default: auto)
  --out-lib-dir PATH      Output directory for self-contained .so libs (default: ./native_lib)
  --cache-dir PATH        Optional persistent cache dir (e.g. Google Drive)
  --acados-src PATH       Optional pre-existing acados source checkout (skips git clone)
  --blasfeo-target STR    Override BLASFEO_TARGET (default: auto-detect AVX2+FMA -> X64_INTEL_HASWELL else GENERIC)
  --jobs N                Parallel build jobs (default: nproc)
EOF
}

BLASFEO_TARGET="${BLASFEO_TARGET:-}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --usv-acados-src) USV_ACADOS_SRC="$2"; shift 2 ;;
    --out-lib-dir) OUT_LIB_DIR="$2"; shift 2 ;;
    --cache-dir) CACHE_DIR="$2"; shift 2 ;;
    --acados-src) ACADOS_SRC="$2"; shift 2 ;;
    --blasfeo-target) BLASFEO_TARGET="$2"; shift 2 ;;
    --jobs) JOBS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -z "$USV_ACADOS_SRC" || ! -f "$USV_ACADOS_SRC/src/fusion_capi.cpp" ]]; then
  echo "ERROR: Invalid --usv-acados-src: '$USV_ACADOS_SRC'" >&2
  exit 1
fi
USV_ACADOS_SRC="$(cd "$USV_ACADOS_SRC" && pwd)"
mkdir -p "$OUT_LIB_DIR"
OUT_LIB_DIR="$(cd "$OUT_LIB_DIR" && pwd)"

if [[ -z "$BLASFEO_TARGET" ]]; then
  if grep -qE '\bavx2\b' /proc/cpuinfo 2>/dev/null && grep -qE '\bfma\b' /proc/cpuinfo 2>/dev/null; then
    BLASFEO_TARGET="X64_INTEL_HASWELL"
  else
    BLASFEO_TARGET="GENERIC"
  fi
fi

ARCH="$(uname -m)"
GLIBC_VER="$(ldd --version 2>&1 | awk 'NR==1{print $NF}' | tr -cd '0-9.')"
GLIBC_VER="${GLIBC_VER:-unknown}"
SRC_HASH="$(
  find "$USV_ACADOS_SRC/src" "$USV_ACADOS_SRC/include" "$USV_ACADOS_SRC/acados_generated" \
    -type f \( -name '*.c' -o -name '*.h' -o -name '*.cpp' -o -name '*.hpp' \) \
    | LC_ALL=C sort \
    | xargs sha256sum \
    | sha256sum | awk '{print substr($1,1,16)}'
)"
CACHE_KEY="${ACADOS_TAG}_${ARCH}_${BLASFEO_TARGET}_glibc${GLIBC_VER}_${SRC_HASH}"
CACHE_TARBALL=""
if [[ -n "$CACHE_DIR" ]]; then
  mkdir -p "$CACHE_DIR"
  CACHE_TARBALL="${CACHE_DIR}/usv_acados_native_${CACHE_KEY}.tar.gz"
fi

echo "=== usv_acados Zero-ROS Builder ==="
echo "  USV_ACADOS_SRC : $USV_ACADOS_SRC"
echo "  OUT_LIB_DIR    : $OUT_LIB_DIR"
echo "  BLASFEO_TARGET : $BLASFEO_TARGET (arch=$ARCH, glibc=$GLIBC_VER, jobs=$JOBS)"
echo "  CACHE_KEY      : $CACHE_KEY"

if [[ -n "$CACHE_TARBALL" && -f "$CACHE_TARBALL" ]]; then
  echo ">>> Cache HIT: restoring from $CACHE_TARBALL"
  tar -xzf "$CACHE_TARBALL" -C "$OUT_LIB_DIR"
  if [[ -f "$OUT_LIB_DIR/libusv_acados_backend.so" ]]; then
    echo ">>> Restored self-contained native solver in < 2s: $OUT_LIB_DIR/libusv_acados_backend.so"
    ls -lh "$OUT_LIB_DIR"/lib*.so*
    exit 0
  fi
fi

# Verify Eigen3 & cmake exist
if ! command -v cmake >/dev/null 2>&1; then
  echo "ERROR: cmake not found. On Colab/Ubuntu run: apt-get update && apt-get install -y cmake build-essential libeigen3-dev" >&2
  exit 1
fi
if [[ ! -d /usr/include/eigen3 && ! -d /usr/local/include/eigen3 ]]; then
  echo "ERROR: Eigen3 headers not found. On Colab/Ubuntu run: apt-get update && apt-get install -y libeigen3-dev" >&2
  exit 1
fi

mkdir -p "$WORK_BUILD_DIR"

# Step 1: Prepare acados v0.5.4 source
if [[ -n "$ACADOS_SRC" && -f "$ACADOS_SRC/CMakeLists.txt" ]]; then
  echo ">>> Using existing ACADOS_SRC=$ACADOS_SRC"
  ACADOS_DIR="$(cd "$ACADOS_SRC" && pwd)"
else
  ACADOS_DIR="$WORK_BUILD_DIR/acados_src"
  if [[ ! -f "$ACADOS_DIR/CMakeLists.txt" ]]; then
    echo ">>> Cloning acados ${ACADOS_TAG} (shallow + submodules)..."
    rm -rf "$ACADOS_DIR"
    git clone --depth 1 --branch "$ACADOS_TAG" --recurse-submodules --shallow-submodules \
      "$ACADOS_REPO_URL" "$ACADOS_DIR"
  fi
fi

# Step 2: Build & install minimal acados runtime (HPIPM + BLASFEO only, $ORIGIN RPATH)
ACADOS_BUILD="$WORK_BUILD_DIR/acados_build"
ACADOS_PREFIX="$WORK_BUILD_DIR/acados_install"
if [[ ! -f "$ACADOS_PREFIX/lib/libacados.so" ]]; then
  echo ">>> Building acados (${BLASFEO_TARGET}, jobs=${JOBS})..."
  rm -rf "$ACADOS_BUILD" "$ACADOS_PREFIX"
  cmake -S "$ACADOS_DIR" -B "$ACADOS_BUILD" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="$ACADOS_PREFIX" \
    -DCMAKE_INSTALL_RPATH='$ORIGIN' \
    -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON \
    -DBLASFEO_TARGET="$BLASFEO_TARGET" \
    -DHPIPM_TARGET=GENERIC \
    -DACADOS_WITH_QPOASES=OFF \
    -DACADOS_WITH_OSQP=OFF \
    -DACADOS_WITH_DAQP=OFF \
    -DACADOS_WITH_HPMPC=OFF \
    -DACADOS_WITH_QPDUNES=OFF \
    -DACADOS_WITH_QORE=OFF \
    -DACADOS_EXAMPLES=OFF \
    -DACADOS_UNIT_TESTS=OFF
  cmake --build "$ACADOS_BUILD" --target install -j "$JOBS"
else
  echo ">>> Reusing existing acados install at $ACADOS_PREFIX"
fi

# Step 3: Out-of-tree zero-ROS build of libusv_acados_backend.so
BACKEND_STAGE="$WORK_BUILD_DIR/backend_cmake"
BACKEND_BUILD="$WORK_BUILD_DIR/backend_build"
rm -rf "$BACKEND_STAGE" "$BACKEND_BUILD"
mkdir -p "$BACKEND_STAGE"
cp "$SCRIPT_DIR/CMakeLists.usv_acados_standalone.txt" "$BACKEND_STAGE/CMakeLists.txt"

echo ">>> Building libusv_acados_backend.so (zero-ROS standalone)..."
cmake -S "$BACKEND_STAGE" -B "$BACKEND_BUILD" \
  -DCMAKE_BUILD_TYPE=Release \
  -DUSV_ACADOS_SRC="$USV_ACADOS_SRC" \
  -DACADOS_INSTALL_DIR="$ACADOS_PREFIX"
cmake --build "$BACKEND_BUILD" --target usv_acados_backend -j "$JOBS"

# Step 4: Stage all shared libraries side-by-side in OUT_LIB_DIR ($ORIGIN RPATH!)
cp -a "$ACADOS_PREFIX"/lib/libacados.so* "$OUT_LIB_DIR/"
cp -a "$ACADOS_PREFIX"/lib/libhpipm.so* "$OUT_LIB_DIR/"
cp -a "$ACADOS_PREFIX"/lib/libblasfeo.so* "$OUT_LIB_DIR/"
cp -a "$BACKEND_BUILD"/libusv_acados_backend.so* "$OUT_LIB_DIR/"

# Quick ELF / symbol verification via python ctypes
python3 - "$OUT_LIB_DIR/libusv_acados_backend.so" <<'PY'
import ctypes, sys
lib_path = sys.argv[1]
lib = ctypes.CDLL(lib_path)
for sym in ("p1_fusion_create", "p1_fusion_solve", "p1_fusion_solve_v2", "p1_fusion_update_cost_weights", "p1_fusion_destroy"):
    if not hasattr(lib, sym):
        raise SystemExit(f"Missing required symbol {sym} in {lib_path}")
print(f"Verified ctypes load + C ABI symbols OK: {lib_path}")
PY

if [[ -n "$CACHE_TARBALL" ]]; then
  echo ">>> Saving native binary cache to $CACHE_TARBALL"
  tar -czf "$CACHE_TARBALL.tmp" -C "$OUT_LIB_DIR" .
  mv -f "$CACHE_TARBALL.tmp" "$CACHE_TARBALL"
fi

echo ">>> DONE. Set USV_ACADOS_LIB=$OUT_LIB_DIR/libusv_acados_backend.so"
ls -lh "$OUT_LIB_DIR"/lib*.so*
