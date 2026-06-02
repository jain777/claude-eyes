#!/usr/bin/env python3
"""Build a contact-sheet preview of a video as one JPEG.

Single ffmpeg pass tiles 24 evenly-spaced thumbnails (4 wide × 6 tall) into
one image. Claude reads ONE JPEG instead of 24, so a 20-minute video can be
oriented for ~1k vision tokens. Used by /see --preview and as the first step
in /skillgen.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


COLS = 4
ROWS = 6
TILES = COLS * ROWS
THUMB_WIDTH = 320  # per-cell width; final sheet is ~1280px wide


def build(
    video_path: str,
    out_path: Path,
    duration_seconds: float,
    cols: int = COLS,
    rows: int = ROWS,
    thumb_width: int = THUMB_WIDTH,
) -> Path:
    """Produce a `cols x rows` contact sheet at `out_path`.

    Returns the output path. Raises SystemExit on ffmpeg failure or zero-duration.
    """
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is not installed. Install with: brew install ffmpeg")

    tiles = cols * rows
    if duration_seconds <= 0:
        raise SystemExit("contact sheet needs a positive video duration")

    # Sample one frame every `period` seconds; with -frames:v 1 (output frames)
    # ffmpeg stops after the first tiled image is emitted.
    period = max(0.1, duration_seconds / tiles)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(Path(video_path).resolve()),
        "-vf", f"fps=1/{period:.4f},scale={thumb_width}:-2,tile={cols}x{rows}",
        "-frames:v", "1",
        "-q:v", "3",
        str(out_path.resolve()),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"ffmpeg contact sheet failed: {result.stderr.strip()}")
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise SystemExit("ffmpeg produced no contact sheet output")
    return out_path


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("usage: contact.py <video> <out.jpg> <duration_seconds>", file=sys.stderr)
        raise SystemExit(2)
    build(sys.argv[1], Path(sys.argv[2]), float(sys.argv[3]))
    print(sys.argv[2])
