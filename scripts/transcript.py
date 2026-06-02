#!/usr/bin/env python3
"""Parse a transcript into a clean, timestamped segment list.

Accepted input formats (auto-detected by extension):
  .vtt         — WebVTT (yt-dlp captions, browser captures)
  .srt         — SubRip
  .json        — Whisper verbose_json {segments:[{start,end,text}, …]} or
                 our own {start,end,text} list
  .txt / *     — plain text, no timestamps. Stored as a single segment with
                 start=end=0; caller should flag this in the report.

Internal segment shape: {"start": float, "end": float, "text": str}.

YouTube auto-subs emit rolling-duplicate cues (each line appears 2–3 times as
it scrolls). The VTT parser dedupes consecutive identical / prefix-extending
cues and merges their time ranges, ported from bradautomates/claude-video.
"""
from __future__ import annotations

import json as _json
import re
import sys
from pathlib import Path


VTT_TS_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[.,](\d{3})\s+-->\s+(\d{2}):(\d{2}):(\d{2})[.,](\d{3})"
)
SRT_TS_RE = re.compile(
    r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s+-->\s+(\d{2}):(\d{2}):(\d{2}),(\d{3})"
)
TAG_RE = re.compile(r"<[^>]+>")


# ───── format-specific parsers ─────────────────────────────────────────────

def _to_seconds(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _parse_cue_lines(lines: list[str], i: int, ts_re: re.Pattern) -> tuple[list[dict], int]:
    """Generic VTT/SRT cue walker — collects cue lines after a timestamp line."""
    match = ts_re.match(lines[i])
    if not match:
        return [], i + 1
    start = _to_seconds(*match.groups()[:4])
    end = _to_seconds(*match.groups()[4:])
    i += 1
    cue_lines: list[str] = []
    while i < len(lines) and lines[i].strip():
        cleaned = TAG_RE.sub("", lines[i]).strip()
        if cleaned:
            cue_lines.append(cleaned)
        i += 1
    text = " ".join(cue_lines).strip()
    if text:
        return [{"start": round(start, 2), "end": round(end, 2), "text": text}], i + 1
    return [], i + 1


def parse_vtt(path: str) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    segments: list[dict] = []
    i = 0
    while i < len(lines):
        if VTT_TS_RE.match(lines[i]):
            new, i = _parse_cue_lines(lines, i, VTT_TS_RE)
            segments.extend(new)
        else:
            i += 1
    return _dedupe(segments)


def parse_srt(path: str) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    segments: list[dict] = []
    i = 0
    while i < len(lines):
        # SRT blocks: index line, timestamp line, text..., blank.
        if SRT_TS_RE.match(lines[i]):
            new, i = _parse_cue_lines(lines, i, SRT_TS_RE)
            segments.extend(new)
        else:
            i += 1
    return _dedupe(segments)


def parse_json(path: str) -> list[dict]:
    raw = _json.loads(Path(path).read_text(encoding="utf-8", errors="ignore"))
    # Whisper verbose_json: top-level {segments: [...]}.
    if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
        raw = raw["segments"]
    if not isinstance(raw, list):
        raise SystemExit(f"transcript JSON at {path} is not a segment list")
    out: list[dict] = []
    for seg in raw:
        if not isinstance(seg, dict):
            continue
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        out.append({
            "start": round(float(seg.get("start") or 0.0), 2),
            "end": round(float(seg.get("end") or 0.0), 2),
            "text": text,
        })
    return out


def parse_txt(path: str) -> list[dict]:
    """No timestamps available. Wrap in a single segment so format_transcript
    and filter_range still work; caller should annotate the report."""
    text = Path(path).read_text(encoding="utf-8", errors="ignore").strip()
    if not text:
        return []
    return [{"start": 0.0, "end": 0.0, "text": text}]


# ───── unified entry point ────────────────────────────────────────────────

def parse_any(path: str) -> tuple[list[dict], str]:
    """Auto-detect format by extension. Returns (segments, format_label)."""
    suffix = Path(path).suffix.lower()
    if suffix == ".vtt":
        return parse_vtt(path), "vtt"
    if suffix == ".srt":
        return parse_srt(path), "srt"
    if suffix == ".json":
        return parse_json(path), "json"
    return parse_txt(path), "txt"


def _dedupe(segments: list[dict]) -> list[dict]:
    """Collapse rolling-duplicate cues common in YouTube auto-subs."""
    out: list[dict] = []
    for seg in segments:
        if out and seg["text"] == out[-1]["text"]:
            out[-1]["end"] = seg["end"]
            continue
        if out and seg["text"].startswith(out[-1]["text"] + " "):
            out[-1]["text"] = seg["text"]
            out[-1]["end"] = seg["end"]
            continue
        out.append(seg)
    return out


def filter_range(
    segments: list[dict],
    start_seconds: float | None,
    end_seconds: float | None,
) -> list[dict]:
    """Return segments whose time range overlaps [start, end]."""
    if start_seconds is None and end_seconds is None:
        return segments
    lo = start_seconds if start_seconds is not None else float("-inf")
    hi = end_seconds if end_seconds is not None else float("inf")
    return [seg for seg in segments if seg["end"] >= lo and seg["start"] <= hi]


def format_transcript(segments: list[dict]) -> str:
    lines: list[str] = []
    for seg in segments:
        start = int(seg["start"])
        stamp = f"[{start // 60:02d}:{start % 60:02d}]"
        lines.append(f"{stamp} {seg['text']}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: transcript.py <path> [--start T] [--end T]", file=sys.stderr)
        raise SystemExit(2)
    segs, fmt = parse_any(sys.argv[1])
    start = end = None
    if "--start" in sys.argv:
        start = float(sys.argv[sys.argv.index("--start") + 1])
    if "--end" in sys.argv:
        end = float(sys.argv[sys.argv.index("--end") + 1])
    segs = filter_range(segs, start, end)
    print(f"# {len(segs)} segments ({fmt})", file=sys.stderr)
    print(format_transcript(segs))
