"""Perceptual image similarity (SSIM) for gating automated screenshot updates.

Grounded in:
- Wang, Bovik, Sheikh & Simoncelli (IEEE TIP, 2004): Structural Similarity (SSIM).
- Channappayya, Bovik & Heath (IEEE): Perceptual soft-thresholding using SSIM.

Why: Headless browsers produce sub-pixel font anti-aliasing jitter on every run.
Byte-level `git diff` churns commits on invisible changes. Comparing via SSIM
with a soft threshold (default 0.985) commits a new screenshot only when a human
would actually notice the difference.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_THRESHOLD = 0.985


def _magick_size(path: Path) -> tuple[int, int]:
    out = subprocess.check_output(
        ["magick", "identify", "-format", "%w %h", f"{path}[0]"],
        text=True,
    ).strip()
    w, h = out.split()
    return int(w), int(h)


def compute_ssim(img_a: Path, img_b: Path) -> float:
    """Return SSIM in [0.0, 1.0] (1.0 = perceptually identical).

    Uses ImageMagick's built-in 2D SSIM metric. If the two images differ in
    dimensions, resizes the second to match the first in a temp file so the
    structural comparison still works cleanly.
    """
    if not shutil.which("magick"):
        raise RuntimeError("ImageMagick (`magick`) is required for SSIM comparison.")

    a_size = _magick_size(img_a)
    b_size = _magick_size(img_b)

    with tempfile.TemporaryDirectory(prefix="ssim-") as tmp:
        target_b = img_b
        if a_size != b_size:
            target_b = Path(tmp) / "resized.png"
            subprocess.run(
                [
                    "magick",
                    f"{img_b}[0]",
                    "-resize",
                    f"{a_size[0]}x{a_size[1]}!",
                    str(target_b),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        # `magick compare -metric SSIM` prints "<raw> (<normalized 0..1>)" to stderr.
        proc = subprocess.run(
            ["magick", "compare", "-metric", "SSIM", f"{img_a}[0]", f"{target_b}[0]", "null:"],
            capture_output=True,
            text=True,
        )
        raw = (proc.stderr or proc.stdout).strip()
        m = re.search(r"\(([\d.eE+-]+)\)", raw)
        score = float(m.group(1) if m else raw.split()[0])
        return max(0.0, min(1.0, score))


def should_update(
    existing: Path,
    candidate: Path,
    threshold: float = DEFAULT_THRESHOLD,
) -> tuple[bool, float, str]:
    """Decide whether `candidate` should replace `existing`.

    Returns (update_needed, ssim_score, reason).
    """
    if not existing.exists():
        return True, 0.0, "new image"
    if existing.read_bytes() == candidate.read_bytes():
        return False, 1.0, "byte-identical"
    score = compute_ssim(existing, candidate)
    if score < threshold:
        return True, score, f"visual change (SSIM {score:.4f} < {threshold})"
    return False, score, f"noise only (SSIM {score:.4f} >= {threshold})"


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit("Usage: python3 github-sync/ssim.py <existing> <candidate> [threshold]")
    a, b = Path(sys.argv[1]), Path(sys.argv[2])
    thresh = float(sys.argv[3]) if len(sys.argv) > 3 else DEFAULT_THRESHOLD
    changed, ssim, why = should_update(a, b, thresh)
    print(f"SSIM={ssim:.4f}  update={changed}  ({why})")
