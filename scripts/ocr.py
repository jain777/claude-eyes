#!/usr/bin/env python3
"""Optional Tesseract OCR pass over extracted frames.

Writes `<frame>.txt` siblings for every JPEG. If `tesseract` isn't on PATH,
the run is a silent no-op — caller can check `available()` to decide whether
to mention it in the report.

For tutorial / code-review videos this is the killer cost-saving feature:
Claude reads the cheap .txt files first to find the frames that actually
need visual inspection, instead of bumping --resolution to 1024 (which
~4× the image-token cost per inspected frame).
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


TRIGGER_WORDS = (
    "text", "code", "says", "written", "writes", "screen", "slide",
    "snippet", "function", "command", "terminal", "editor",
)


def available() -> bool:
    return shutil.which("tesseract") is not None


def should_auto_enable(question: str | None) -> bool:
    """Return True if the user's question implies on-screen text matters."""
    if not question:
        return False
    q = question.lower()
    return any(w in q for w in TRIGGER_WORDS)


def run_on_frames(frame_paths: list[str], lang: str = "eng") -> list[dict]:
    """OCR each frame; write `<frame_stem>.txt` and return per-frame metadata.

    Returns [{path, txt_path, text_length, has_text}]. Silent no-op (empty list
    not raised) when tesseract is missing.
    """
    if not available():
        return []

    out: list[dict] = []
    for path_str in frame_paths:
        p = Path(path_str)
        txt = p.with_suffix(".txt")
        cmd = [
            "tesseract", str(p), str(p.with_suffix("")),
            "-l", lang, "--psm", "6", "quiet",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        text = ""
        if result.returncode == 0 and txt.exists():
            try:
                text = txt.read_text(encoding="utf-8", errors="ignore").strip()
                # Rewrite trimmed (tesseract output often has trailing whitespace).
                txt.write_text(text, encoding="utf-8")
            except OSError:
                text = ""
        out.append({
            "path": str(p),
            "txt_path": str(txt) if text else None,
            "text_length": len(text),
            "has_text": bool(text),
        })
    return out


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: ocr.py <frame1.jpg> [frame2.jpg ...]", file=sys.stderr)
        raise SystemExit(2)
    if not available():
        print("[ocr] tesseract not installed — nothing to do", file=sys.stderr)
        raise SystemExit(0)
    results = run_on_frames(sys.argv[1:])
    with_text = sum(1 for r in results if r["has_text"])
    print(f"OCR'd {len(results)} frames; {with_text} had text")
