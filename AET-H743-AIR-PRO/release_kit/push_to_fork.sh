#!/usr/bin/env bash
set -euo pipefail

FORK_REPO="git@github.com:Trevor234/ardupilot.git"
BRANCH="aet-h743-air-pro-bdshot-4.7.3"
TAG="Rover-4.7.3-AET-H743-AIR-PRO-bdshot-v1"
LOCAL_REPO="/home/trevor/.gemini/antigravity/brain/038c3505-b392-4cc4-94d6-967a7daaaca4/scratch/ardupilot"
OUT_DIR="/home/trevor/USV/AET-H743-AIR-PRO"
NOTES="$OUT_DIR/release_kit/RELEASE_NOTES.md"

echo "[1/3] Checking fork repository $FORK_REPO ..."
if ! git ls-remote "$FORK_REPO" HEAD >/dev/null 2>&1; then
  echo "ERROR: $FORK_REPO does not exist yet."
  echo "Please fork https://github.com/ArduPilot/ardupilot to Trevor234/ardupilot in your browser first, then re-run this script."
  exit 1
fi

echo "[2/3] Pushing branch $BRANCH and tag $TAG to $FORK_REPO ..."
git -C "$LOCAL_REPO" push -u origin "$BRANCH"
git -C "$LOCAL_REPO" push origin "$TAG"

echo "[3/3] Creating GitHub Release (if gh CLI is authenticated) ..."
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  gh release create "$TAG" \
    --repo Trevor234/ardupilot \
    --title "ArduRover V4.7.3 for AET-H743-AIR-PRO (BDShot600)" \
    --notes-file "$NOTES" \
    "$OUT_DIR/ardurover_with_bl.hex" \
    "$OUT_DIR/ardurover.apj" \
    "$OUT_DIR/ardurover.bin" \
    "$OUT_DIR/AET-H743-AIR-PRO_bl.bin" \
    "$OUT_DIR/AET-H743-AIR-PRO_bl.hex" \
    "$OUT_DIR/SHA256SUMS.txt"
  echo "Release created successfully!"
else
  echo "Branch and tag pushed successfully!"
  echo "gh CLI is not logged in. Create the Release in your browser at:"
  echo "  https://github.com/Trevor234/ardupilot/releases/new?tag=$TAG"
  echo "Paste description from: $NOTES"
  echo "Upload assets from:     $OUT_DIR/{ardurover_with_bl.hex,ardurover.apj,ardurover.bin,AET-H743-AIR-PRO_bl.bin,AET-H743-AIR-PRO_bl.hex,SHA256SUMS.txt}"
fi
