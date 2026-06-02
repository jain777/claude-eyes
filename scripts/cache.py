#!/usr/bin/env python3
"""sha256-keyed cache under ${CLAUDE_PLUGIN_DATA}/cache.

Re-running /see on the same source with the same settings → skip download
and extraction, just re-emit the report. Different settings produce a
different cache key, so a `--profile tutorial` cache entry is independent
of a `--profile live` one for the same video.

LRU eviction caps total cache size (default 5 GB).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path


DEFAULT_CAP_BYTES = 5 * 1024 * 1024 * 1024  # 5 GB


def cache_root() -> Path | None:
    """Return ${CLAUDE_PLUGIN_DATA}/cache, or None if data dir not set."""
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        # Fall back to ~/.cache so tools work outside Claude Code (e.g. standalone test).
        data = str(Path.home() / ".cache" / "claude-eyes")
    root = Path(data) / "cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def key_for(source: str, settings: dict) -> str:
    """Stable sha256 of (source, sorted settings) — same inputs → same key."""
    payload = json.dumps(
        {"source": source, "settings": settings},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def entry_dir(source: str, settings: dict) -> Path | None:
    root = cache_root()
    if root is None:
        return None
    return root / key_for(source, settings)


def exists(source: str, settings: dict) -> bool:
    """A cache entry is valid only if its `report.md` is present (final step marker)."""
    d = entry_dir(source, settings)
    return bool(d and (d / "report.md").exists())


def read_report(source: str, settings: dict) -> str | None:
    d = entry_dir(source, settings)
    if d is None:
        return None
    report = d / "report.md"
    if not report.exists():
        return None
    # Touch for LRU.
    try:
        os.utime(d, None)
    except OSError:
        pass
    return report.read_text(encoding="utf-8")


def write_report(source: str, settings: dict, report: str) -> Path | None:
    d = entry_dir(source, settings)
    if d is None:
        return None
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.md").write_text(report, encoding="utf-8")
    return d


def _dir_size(path: Path) -> int:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def evict_to_cap(cap_bytes: int = DEFAULT_CAP_BYTES) -> int:
    """Delete oldest entries (by mtime) until total <= cap. Returns bytes freed."""
    root = cache_root()
    if root is None:
        return 0
    entries = [(p, p.stat().st_mtime, _dir_size(p)) for p in root.iterdir() if p.is_dir()]
    total = sum(size for _, _, size in entries)
    if total <= cap_bytes:
        return 0
    entries.sort(key=lambda t: t[1])  # oldest first
    freed = 0
    for path, _mtime, size in entries:
        if total - freed <= cap_bytes:
            break
        shutil.rmtree(path, ignore_errors=True)
        freed += size
    return freed


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] == "--show":
        root = cache_root()
        if root is None or not any(root.iterdir()):
            print("(cache empty)")
            raise SystemExit(0)
        for p in sorted(root.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            print(f"{ts}  {_dir_size(p) // 1024:>8} kB  {p.name}")
        raise SystemExit(0)
    if args[0] == "--clear":
        root = cache_root()
        if root and root.exists():
            shutil.rmtree(root, ignore_errors=True)
            print(f"cleared {root}")
        raise SystemExit(0)
    if args[0] == "--evict":
        freed = evict_to_cap()
        print(f"evicted {freed // 1024} kB")
        raise SystemExit(0)
    print("usage: cache.py [--show | --clear | --evict]", file=sys.stderr)
    raise SystemExit(2)
