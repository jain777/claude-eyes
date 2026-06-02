#!/usr/bin/env python3
"""/see entry point: orchestrate the full video → frames + transcript pipeline.

Pipeline:
  download → (preview ? contact sheet) → frames.extract → transcript → OCR
  → markdown report to stdout

Cache: same source + same settings → re-emit cached report, no re-download.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path


SCRIPT_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(SCRIPT_DIR))

import cache  # noqa: E402
import contact  # noqa: E402
import ocr  # noqa: E402
from download import download, is_url  # noqa: E402
from frames import (  # noqa: E402
    HARD_MAX_FRAMES,
    MAX_FPS,
    PROFILES,
    extract,
    format_time,
    get_metadata,
    parse_time,
    pick_profile,
)
from transcript import filter_range, format_transcript, parse_any, parse_vtt  # noqa: E402
from whisper import load_api_key, transcribe_video  # noqa: E402


def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="see",
        description="Download a video, extract scene-aware frames, surface a transcript.",
    )
    ap.add_argument("source", help="Video URL or local file path")
    ap.add_argument("--question", default=None, help="Optional user question (used to auto-toggle --ocr)")
    ap.add_argument("--profile", choices=["auto", "tutorial", "live"], default="auto",
                    help="Frame-extraction profile (default auto: tutorial if audio mostly silent, else live)")
    ap.add_argument("--max-frames", type=int, default=HARD_MAX_FRAMES,
                    help=f"Cap on frame count (hard max {HARD_MAX_FRAMES})")
    ap.add_argument("--resolution", type=int, default=512,
                    help="Frame width in pixels (default 512)")
    ap.add_argument("--cadence", type=float, default=None,
                    help="Override profile's minimum-cadence (seconds between forced frames)")
    ap.add_argument("--start", type=str, default=None, help="Range start (SS, MM:SS, or HH:MM:SS)")
    ap.add_argument("--end", type=str, default=None, help="Range end (SS, MM:SS, or HH:MM:SS)")
    ap.add_argument("--out-dir", type=str, default=None, help="Working directory (default: tmp)")

    ap.add_argument("--transcript", type=str, default=None,
                    help="User-supplied transcript file (.vtt, .srt, .json, .txt). "
                         "Skips caption fetch + Whisper entirely.")
    ap.add_argument("--no-whisper", action="store_true",
                    help="Disable Whisper fallback. Report frames-only if no captions.")
    ap.add_argument("--whisper", choices=["groq", "openai"], default=None,
                    help="Force a Whisper backend (default: prefer Groq, fall back to OpenAI).")

    ap.add_argument("--ocr", action="store_true",
                    help="Run Tesseract OCR over kept frames; write <frame>.txt siblings.")
    ap.add_argument("--no-ocr", action="store_true",
                    help="Force-disable OCR even if question hints suggest it.")

    ap.add_argument("--preview", action="store_true",
                    help="Build a single contact-sheet preview instead of full extraction.")

    ap.add_argument("--no-cache", action="store_true",
                    help="Skip cache lookup AND don't write a cache entry for this run.")
    return ap


def _settings_for_cache(args: argparse.Namespace) -> dict:
    """The bits that change the output. Anything affecting frames or transcript."""
    return {
        "profile": args.profile,
        "max_frames": min(args.max_frames, HARD_MAX_FRAMES),
        "resolution": args.resolution,
        "cadence": args.cadence,
        "start": args.start,
        "end": args.end,
        "transcript": args.transcript,
        "no_whisper": args.no_whisper,
        "whisper": args.whisper,
        "ocr": args.ocr and not args.no_ocr,
        "preview": args.preview,
    }


def _emit_cached(report: str) -> None:
    """Print a cached report with a header marker so Claude knows it's reused."""
    print("[cached]")
    print(report)


def _emit(report: str) -> None:
    print(report)


def _resolve_transcript(
    args: argparse.Namespace,
    dl: dict,
    video_path: str,
    work: Path,
    focused: bool,
    start_sec: float | None,
    end_sec: float | None,
) -> tuple[list[dict], str | None, str | None]:
    """Resolve a transcript via: user-supplied → captions → Whisper.

    Pure orchestration — no side effects beyond stderr logging and (when
    Whisper runs) writing audio.mp3 into `work`. Called from both the
    preview and full-pipeline branches so preview reports still benefit
    from the free transcript yt-dlp already downloaded.
    """
    transcript_segments: list[dict] = []
    transcript_text: str | None = None
    transcript_source: str | None = None

    if args.transcript:
        try:
            all_segments, fmt = parse_any(args.transcript)
            transcript_segments = filter_range(all_segments, start_sec, end_sec) if focused else all_segments
            transcript_text = format_transcript(transcript_segments) if transcript_segments else None
            transcript_source = f"user-supplied ({fmt})"
            if transcript_segments and all(s["start"] == 0 and s["end"] == 0 for s in transcript_segments):
                transcript_source += " — NOTE: no timestamps in this file"
        except Exception as exc:
            print(f"[see] --transcript parse failed: {exc}", file=sys.stderr)

    if not transcript_segments and dl.get("subtitle_path"):
        try:
            all_segments = parse_vtt(dl["subtitle_path"])
            transcript_segments = filter_range(all_segments, start_sec, end_sec) if focused else all_segments
            transcript_text = format_transcript(transcript_segments)
            transcript_source = "captions"
        except Exception as exc:
            print(f"[see] subtitle parse failed: {exc}", file=sys.stderr)

    if not transcript_segments and not args.no_whisper and not args.transcript:
        backend, api_key = load_api_key(args.whisper)
        if backend and api_key:
            try:
                all_segments, used_backend = transcribe_video(
                    video_path,
                    work / "audio.mp3",
                    backend=backend,
                    api_key=api_key,
                )
                transcript_segments = filter_range(all_segments, start_sec, end_sec) if focused else all_segments
                transcript_text = format_transcript(transcript_segments)
                transcript_source = f"whisper ({used_backend})"
            except SystemExit as exc:
                print(f"[see] whisper fallback failed: {exc}", file=sys.stderr)
        else:
            hint = (
                f"--whisper {args.whisper} was set but the matching API key is missing"
                if args.whisper else
                "no subtitles, no --transcript, no Whisper API key"
            )
            setup_py = SCRIPT_DIR / "setup.py"
            print(
                f"[see] {hint} — run `python3 {setup_py}` to enable Whisper, "
                "or pass `--transcript path/to/file.srt`",
                file=sys.stderr,
            )

    return transcript_segments, transcript_text, transcript_source


def _build_report(
    source: str,
    info: dict,
    full_duration: float,
    meta: dict,
    profile: str,
    profile_reason: str | None,
    focused: bool,
    effective_start: float,
    effective_end: float,
    effective_duration: float,
    max_frames: int,
    resolution: int,
    frames: list[dict],
    ocr_results: list[dict],
    transcript_segments: list[dict],
    transcript_text: str | None,
    transcript_source: str | None,
    work: Path,
    preview_path: Path | None,
) -> str:
    lines: list[str] = []
    lines.append("# see: video report")
    lines.append("")
    lines.append(f"- **Source:** {source}")
    if info.get("title"):
        lines.append(f"- **Title:** {info['title']}")
    if info.get("uploader"):
        lines.append(f"- **Uploader:** {info['uploader']}")
    lines.append(f"- **Duration:** {format_time(full_duration)} ({full_duration:.1f}s)")
    if focused:
        lines.append(
            f"- **Focus range:** {format_time(effective_start)} → {format_time(effective_end)} "
            f"({effective_duration:.1f}s)"
        )
    if meta.get("width") and meta.get("height"):
        lines.append(f"- **Resolution:** {meta['width']}x{meta['height']} ({meta.get('codec') or 'unknown codec'})")

    if preview_path is not None:
        lines.append(f"- **Mode:** preview (contact sheet, 1 image)")
    else:
        reason = f" — {profile_reason}" if profile_reason else ""
        lines.append(f"- **Profile:** {profile}{reason}")
        lines.append(f"- **Frames:** {len(frames)} kept @ resolution {resolution}px wide (hard cap {max_frames})")
        if ocr_results:
            with_text = sum(1 for r in ocr_results if r["has_text"])
            lines.append(f"- **OCR:** {with_text}/{len(ocr_results)} frames had readable text")

    if transcript_segments:
        in_range = " in range" if focused else ""
        lines.append(
            f"- **Transcript:** {len(transcript_segments)} segments{in_range} "
            f"(via {transcript_source or 'captions'})"
        )
    elif transcript_source == "user-supplied-empty":
        lines.append("- **Transcript:** user-supplied file was empty")
    else:
        lines.append("- **Transcript:** none available")

    if preview_path is None and not focused and full_duration > 600:
        mins = int(full_duration // 60)
        lines.append("")
        lines.append(
            f"> **Tip:** This is a {mins}-minute video. For a much cheaper first pass, re-run with "
            "`--preview` to get one contact-sheet image, then `--start HH:MM:SS --end HH:MM:SS` "
            "for the section you actually care about."
        )

    lines.append("")
    if preview_path is not None:
        lines.append("## Preview")
        lines.append("")
        lines.append(
            "**Read the contact sheet below with the Read tool to view 24 thumbnails of the video. "
            "Then, if you need detail, re-run `/claude-eyes:see` without `--preview` or with `--start`/`--end`.**"
        )
        lines.append("")
        lines.append(f"- `{preview_path}`")
    else:
        lines.append("## Frames")
        lines.append("")
        lines.append(f"Frames live at: `{work / 'frames'}`")
        lines.append("")
        if ocr_results and any(r["has_text"] for r in ocr_results):
            lines.append(
                "**Read the `.txt` OCR file next to each frame first** — they're cheap. "
                "Only `Read` the JPEG when OCR was empty, or the question needs visual evidence. "
                "Frames are in chronological order; `t=MM:SS` is the absolute source timestamp."
            )
        else:
            lines.append(
                "**Read each frame path below with the Read tool to view the image.** "
                "Frames are in chronological order; `t=MM:SS` is the absolute source timestamp."
            )
        lines.append("")
        ocr_by_path = {r["path"]: r for r in ocr_results}
        for frame in frames:
            stamp = format_time(frame["timestamp_seconds"])
            line = f"- `{frame['path']}` (t={stamp})"
            ocr_info = ocr_by_path.get(frame["path"])
            if ocr_info and ocr_info["has_text"]:
                line += f"  — OCR: `{ocr_info['txt_path']}` ({ocr_info['text_length']} chars)"
            lines.append(line)

    lines.append("")
    lines.append("## Transcript")
    lines.append("")
    if transcript_text:
        label = transcript_source or "captions"
        if focused:
            lines.append(f"_Source: {label}. Filtered to {format_time(effective_start)} → {format_time(effective_end)}:_")
        else:
            lines.append(f"_Source: {label}._")
        lines.append("")
        lines.append("```")
        lines.append(transcript_text)
        lines.append("```")
    elif focused:
        lines.append(f"_No transcript lines fell inside {format_time(effective_start)} → {format_time(effective_end)}._")
    else:
        setup_py = SCRIPT_DIR / "setup.py"
        lines.append(
            "_No transcript available — proceed with frames only. "
            "Captions were missing and the Whisper fallback was unavailable "
            "(no API key, --no-whisper set, or user gave no --transcript). "
            f"Run `python3 {setup_py}` to enable Whisper, or pass `--transcript path/to/file.srt` next time._"
        )

    lines.append("")
    lines.append("---")
    lines.append(f"_Work dir: `{work}` — delete when done._")
    return "\n".join(lines)


def main() -> int:
    args = build_argparser().parse_args()

    # Auto-toggle OCR if a question implies on-screen text matters.
    if not args.ocr and not args.no_ocr and ocr.should_auto_enable(args.question):
        if ocr.available():
            args.ocr = True
            print("[see] OCR auto-enabled (question hints at on-screen text)", file=sys.stderr)

    settings = _settings_for_cache(args)

    if not args.no_cache and cache.exists(args.source, settings):
        cached = cache.read_report(args.source, settings)
        if cached is not None:
            _emit_cached(cached)
            return 0

    # When caching is on, the cache entry IS the work dir — that way frame
    # paths inside the report stay valid across sessions on a cache hit.
    # When caching is off, fall back to a tmpdir (caller cleans up).
    if args.out_dir:
        work = Path(args.out_dir).expanduser().resolve()
    elif not args.no_cache:
        entry = cache.entry_dir(args.source, settings)
        work = entry if entry is not None else Path(tempfile.mkdtemp(prefix="claude-eyes-"))
    else:
        work = Path(tempfile.mkdtemp(prefix="claude-eyes-"))
    work.mkdir(parents=True, exist_ok=True)
    print(f"[see] working dir: {work}", file=sys.stderr)

    print(
        "[see] downloading via yt-dlp…" if is_url(args.source) else "[see] using local file…",
        file=sys.stderr,
    )
    dl = download(args.source, work / "download")
    video_path = dl["video_path"]

    meta = get_metadata(video_path)
    full_duration = meta["duration_seconds"]

    start_sec = parse_time(args.start)
    end_sec = parse_time(args.end)

    if start_sec is not None and start_sec < 0:
        raise SystemExit("--start must be non-negative")
    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise SystemExit("--end must be greater than --start")
    if full_duration > 0 and start_sec is not None and start_sec >= full_duration:
        raise SystemExit(f"--start {start_sec:.1f}s is past end of video ({full_duration:.1f}s)")

    effective_start = start_sec if start_sec is not None else 0.0
    effective_end = end_sec if end_sec is not None else full_duration
    effective_duration = max(0.0, effective_end - effective_start)
    focused = start_sec is not None or end_sec is not None

    # ─── Preview-mode fast path: build one contact sheet, still resolve
    # the transcript (it's nearly free in tokens and often makes the
    # difference for a "what is this video about" answer). ───
    if args.preview:
        preview_path = work / "contact_sheet.jpg"
        print(f"[see] building contact sheet ({contact.COLS}x{contact.ROWS})…", file=sys.stderr)
        contact.build(video_path, preview_path, effective_duration or full_duration)
        transcript_segments, transcript_text, transcript_source = _resolve_transcript(
            args, dl, video_path, work, focused, start_sec, end_sec,
        )
        report = _build_report(
            source=args.source,
            info=dl.get("info") or {},
            full_duration=full_duration,
            meta=meta,
            profile="(preview)",
            profile_reason=None,
            focused=focused,
            effective_start=effective_start,
            effective_end=effective_end,
            effective_duration=effective_duration,
            max_frames=0,
            resolution=0,
            frames=[],
            ocr_results=[],
            transcript_segments=transcript_segments,
            transcript_text=transcript_text,
            transcript_source=transcript_source,
            work=work,
            preview_path=preview_path,
        )
        _emit(report)
        if not args.no_cache:
            cache.write_report(args.source, settings, report)
            cache.evict_to_cap()
        return 0

    # ─── Full pipeline ───
    profile = args.profile
    profile_reason: str | None = None
    if profile == "auto":
        profile, profile_reason = pick_profile(video_path, full_duration)
        print(f"[see] auto-profile → {profile}  ({profile_reason})", file=sys.stderr)

    print(
        f"[see] extracting frames (profile={profile}, max={min(args.max_frames, HARD_MAX_FRAMES)}, "
        f"resolution={args.resolution})…",
        file=sys.stderr,
    )
    frames = extract(
        video_path,
        work / "frames",
        profile_name=profile,
        resolution=args.resolution,
        max_frames=min(args.max_frames, HARD_MAX_FRAMES),
        start_seconds=start_sec,
        end_seconds=end_sec,
        cadence_override=args.cadence,
        time_base=meta["time_base"],
    )
    print(f"[see] kept {len(frames)} frames", file=sys.stderr)

    ocr_results: list[dict] = []
    if args.ocr and not args.no_ocr:
        if ocr.available():
            print(f"[see] OCR over {len(frames)} frames…", file=sys.stderr)
            ocr_results = ocr.run_on_frames([f["path"] for f in frames])
        else:
            print("[see] --ocr requested but tesseract is not installed; skipping", file=sys.stderr)

    transcript_segments, transcript_text, transcript_source = _resolve_transcript(
        args, dl, video_path, work, focused, start_sec, end_sec,
    )

    report = _build_report(
        source=args.source,
        info=dl.get("info") or {},
        full_duration=full_duration,
        meta=meta,
        profile=profile,
        profile_reason=profile_reason,
        focused=focused,
        effective_start=effective_start,
        effective_end=effective_end,
        effective_duration=effective_duration,
        max_frames=min(args.max_frames, HARD_MAX_FRAMES),
        resolution=args.resolution,
        frames=frames,
        ocr_results=ocr_results,
        transcript_segments=transcript_segments,
        transcript_text=transcript_text,
        transcript_source=transcript_source,
        work=work,
        preview_path=None,
    )
    _emit(report)
    if not args.no_cache:
        cache.write_report(args.source, settings, report)
        cache.evict_to_cap()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
