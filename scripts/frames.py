#!/usr/bin/env python3
"""Smart frame extractor.

Replaces blind fixed-fps sampling with a single ffmpeg pass that combines:
  1. mpdecimate (drops near-duplicate frames — kills static stretches)
  2. select  (keeps scene changes AND a minimum cadence so long static
              regions still emit one frame every N seconds)
  3. scale   (resize last — cheaper to scale fewer frames)

Filter order matters: mpdecimate must come FIRST so it has the dense
source stream to do its block-comparison. Putting select first would hand
mpdecimate frames seconds apart, making its heuristic meaningless.

Per-frame absolute timestamps come from `-frame_pts 1` (PTS encoded in the
filename) divided by the stream timebase (probed via ffprobe). That gives
us correct timestamps even when sampling is non-uniform — the reference
project's `i / fps` math silently breaks once you stop sampling at a
constant rate.

Profiles tune mpdecimate thresholds and min-cadence:
  tutorial — aggressive dedup, longer cadence; good for screencasts / slides
  live     — preserve subtle motion; good for cameras / gameplay
  auto     — pick tutorial if audio is silent >50% of duration, else live
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


MAX_FPS = 2.0
HARD_MAX_FRAMES = 100


PROFILES = {
    "tutorial": {
        "mpdecimate": {"hi": 1536, "lo": 640, "frac": 0.5},
        "cadence_seconds": 8.0,
        "scene_threshold": 0.30,
    },
    "live": {
        "mpdecimate": {"hi": 768, "lo": 320, "frac": 0.2},
        "cadence_seconds": 4.0,
        "scene_threshold": 0.30,
    },
}


# ───── time parsing ───────────────────────────────────────────────────────

def parse_time(value: str | float | int | None) -> float | None:
    """Parse SS, MM:SS, or HH:MM:SS (with optional .ms) into seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            return float(parts[0])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        pass
    raise SystemExit(f"Cannot parse time value: {value!r} (expected SS, MM:SS, or HH:MM:SS)")


def format_time(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, sec = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"


# ───── probe ──────────────────────────────────────────────────────────────

def get_metadata(video_path: str) -> dict:
    """ffprobe wrapper. Returns duration, dimensions, codec, audio presence,
    AND the video stream's time_base as a (num, den) tuple — needed to
    decode the PTS values we encode into output filenames.
    """
    if shutil.which("ffprobe") is None:
        raise SystemExit("ffprobe is not installed. Install with: brew install ffmpeg")

    result = subprocess.run(
        [
            "ffprobe",
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(Path(video_path).resolve()),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"ffprobe failed: {result.stderr.strip()}")

    data = json.loads(result.stdout or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or video_stream.get("duration") or 0)

    # time_base is reported like "1/90000" or "1/30000". Parse to (num, den).
    tb_str = video_stream.get("time_base") or "1/1000"
    try:
        num_s, den_s = tb_str.split("/", 1)
        time_base = (int(num_s), int(den_s) or 1000)
    except Exception:
        time_base = (1, 1000)

    return {
        "duration_seconds": duration,
        "width": video_stream.get("width"),
        "height": video_stream.get("height"),
        "codec": video_stream.get("codec_name"),
        "size_bytes": int(fmt.get("size") or 0),
        "has_audio": audio_stream is not None,
        "time_base": time_base,
    }


_SILENCE_RE = re.compile(r"silence_duration:\s*([0-9.]+)")


def silence_ratio(video_path: str, noise_db: int = -30, min_silence: float = 0.5) -> float | None:
    """Run silencedetect over the audio track; return total_silence/duration.

    Returns None if there's no audio stream (can't classify; caller picks
    `live` profile as a sane default). Used by --profile auto to pick
    `tutorial` (screencast) vs `live` (real-world video).
    """
    if shutil.which("ffmpeg") is None:
        return None
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-i", str(Path(video_path).resolve()),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    # silencedetect logs to stderr.
    text = result.stderr
    if "Stream #0" in text and "Audio" not in text:
        return None
    durations = [float(m.group(1)) for m in _SILENCE_RE.finditer(text)]
    if not durations:
        return 0.0  # has audio, no silences detected → not a screencast
    meta = get_metadata(video_path)
    if meta["duration_seconds"] <= 0:
        return None
    return sum(durations) / meta["duration_seconds"]


def pick_profile(video_path: str, duration_seconds: float) -> tuple[str, str]:
    """Auto-pick `tutorial` vs `live`. Returns (profile_name, reason)."""
    ratio = silence_ratio(video_path)
    if ratio is None:
        return "live", "no audio track — defaulting to live"
    if ratio > 0.5:
        return "tutorial", f"silence ratio {ratio:.2f} > 0.5 → tutorial"
    return "live", f"silence ratio {ratio:.2f} ≤ 0.5 → live"


# ───── extraction ─────────────────────────────────────────────────────────

def _build_filter_chain(
    profile_cfg: dict,
    cadence_seconds: float,
    resolution: int,
) -> str:
    """Build the -vf argument. mpdecimate FIRST, then select, then scale.

    Commas inside select='…' MUST be escaped as \\, or ffmpeg treats them as
    filter-graph separators.
    """
    mp = profile_cfg["mpdecimate"]
    scene = profile_cfg["scene_threshold"]
    cadence = max(0.5, cadence_seconds)  # enforce 2 fps max as upper bound

    mpd = f"mpdecimate=hi={mp['hi']}:lo={mp['lo']}:frac={mp['frac']}"
    sel_expr = (
        f"gt(scene\\,{scene})"
        f"+isnan(prev_selected_t)"
        f"+gte(t-prev_selected_t\\,{cadence})"
    )
    sel = f"select='{sel_expr}'"
    sc = f"scale={resolution}:-2"
    return ",".join([mpd, sel, sc])


def _pts_to_seconds(pts_value: int, time_base: tuple[int, int]) -> float:
    num, den = time_base
    if den <= 0:
        return 0.0
    return pts_value * num / den


_FILENAME_RE = re.compile(r"frame_(\d+)\.jpg$")


def extract(
    video_path: str,
    out_dir: Path,
    profile_name: str = "live",
    resolution: int = 512,
    max_frames: int = HARD_MAX_FRAMES,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    cadence_override: float | None = None,
    time_base: tuple[int, int] = (1, 90000),
) -> list[dict]:
    """Run the validated ffmpeg chain. Returns frames with absolute timestamps."""
    if shutil.which("ffmpeg") is None:
        raise SystemExit("ffmpeg is not installed. Install with: brew install ffmpeg")
    if profile_name not in PROFILES:
        raise SystemExit(f"Unknown profile: {profile_name}. Choose tutorial|live.")

    out_dir.mkdir(parents=True, exist_ok=True)
    for existing in out_dir.glob("frame_*.jpg"):
        existing.unlink()

    profile_cfg = PROFILES[profile_name]
    cadence = cadence_override if cadence_override is not None else profile_cfg["cadence_seconds"]
    # For short focused ranges, scale cadence so we still get dense sampling.
    if start_seconds is not None or end_seconds is not None:
        rng = (end_seconds or 0) - (start_seconds or 0)
        if rng > 0:
            cadence = max(0.5, min(cadence, rng / 60))

    vf = _build_filter_chain(profile_cfg, cadence, resolution)

    # `-ss` BEFORE `-i` → fast keyframe seek. `-copyts -start_at_zero`
    # preserves PTS semantics so -frame_pts encodes a value we can decode:
    # with -start_at_zero, encoded PTS is seek-RELATIVE seconds*timebase,
    # which we add `start_seconds` to in Python to get absolute timestamps.
    cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if start_seconds is not None:
        cmd += ["-ss", f"{start_seconds:.3f}"]
    cmd += ["-i", str(Path(video_path).resolve())]
    if end_seconds is not None:
        # -to is seek-RELATIVE when -ss is before -i and -copyts is used.
        rel_end = end_seconds - (start_seconds or 0)
        cmd += ["-t", f"{rel_end:.3f}"]
    cmd += [
        "-copyts", "-start_at_zero",
        "-vf", vf,
        "-fps_mode", "vfr",
        "-frame_pts", "1",
        "-frames:v", str(max_frames),
        "-q:v", "4",
        str(out_dir / "frame_%d.jpg"),
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"ffmpeg frame extraction failed: {result.stderr.strip()}")

    offset = start_seconds or 0.0
    frames: list[dict] = []
    for p in sorted(out_dir.glob("frame_*.jpg")):
        m = _FILENAME_RE.search(p.name)
        if not m:
            continue
        pts = int(m.group(1))
        ts = round(offset + _pts_to_seconds(pts, time_base), 2)
        frames.append({
            "index": len(frames),
            "timestamp_seconds": ts,
            "path": str(p),
        })

    # ffmpeg's `-frames:v` is a hard cap but combined with VFR can over-emit
    # briefly; trim defensively. Should not normally fire.
    if len(frames) > max_frames:
        for extra in frames[max_frames:]:
            try:
                Path(extra["path"]).unlink()
            except OSError:
                pass
        frames = frames[:max_frames]

    return frames


# ───── CLI for standalone testing ─────────────────────────────────────────

def main() -> int:
    if len(sys.argv) < 3:
        print(
            "usage: frames.py <video> <out-dir> [--profile {auto,tutorial,live}] "
            "[--resolution W] [--max-frames N] [--start T] [--end T] [--cadence S]",
            file=sys.stderr,
        )
        return 2

    video = sys.argv[1]
    out = Path(sys.argv[2])
    args = sys.argv[3:]

    profile = "auto"
    resolution = 512
    max_frames = HARD_MAX_FRAMES
    start_arg = None
    end_arg = None
    cadence_arg: float | None = None

    i = 0
    while i < len(args):
        if args[i] == "--profile":
            profile = args[i + 1]; i += 2
        elif args[i] == "--resolution":
            resolution = int(args[i + 1]); i += 2
        elif args[i] == "--max-frames":
            max_frames = min(int(args[i + 1]), HARD_MAX_FRAMES); i += 2
        elif args[i] == "--start":
            start_arg = args[i + 1]; i += 2
        elif args[i] == "--end":
            end_arg = args[i + 1]; i += 2
        elif args[i] == "--cadence":
            cadence_arg = float(args[i + 1]); i += 2
        else:
            i += 1

    meta = get_metadata(video)
    duration = meta["duration_seconds"]

    if profile == "auto":
        profile, reason = pick_profile(video, duration)
        print(f"[frames] auto-profile → {profile}  ({reason})", file=sys.stderr)

    start = parse_time(start_arg)
    end = parse_time(end_arg)
    if start is not None and start < 0:
        raise SystemExit("--start must be non-negative")
    if start is not None and end is not None and end <= start:
        raise SystemExit("--end must be greater than --start")

    frames = extract(
        video, out,
        profile_name=profile,
        resolution=resolution,
        max_frames=max_frames,
        start_seconds=start,
        end_seconds=end,
        cadence_override=cadence_arg,
        time_base=meta["time_base"],
    )

    print(json.dumps({
        "meta": {**meta, "time_base": list(meta["time_base"])},
        "profile": profile,
        "frame_count": len(frames),
        "frames": frames,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
