#!/usr/bin/env python3
"""Setup / preflight for claude-eyes.

Modes:
  setup.py --check [--quiet]   Silent preflight. Exit 0 if ready, 2/3/4 on failure.
  setup.py --json              Machine-readable status snapshot to stdout.
  setup.py --clear-cache       Wipe ${CLAUDE_PLUGIN_DATA}/cache. Exit 0.
  setup.py                     Installer. Auto-installs deps, scaffolds .env,
                               marks SETUP_COMPLETE.

Design:
- Silent on success: --check exits 0 with no output when everything's ready so
  that /see doesn't spam status on every turn.
- Idempotent: re-running the installer is safe — never clobbers existing keys.
- SETUP_COMPLETE=true in ~/.config/claude-eyes/.env marks first-run done.
- Never sudo. macOS → brew. Elsewhere → print exact install commands.
- Never write an API key to disk automatically — only scaffold placeholders.
- tesseract is OPTIONAL (enables --ocr); missing tesseract is not a failure.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


REQUIRED_BINARIES = ["ffmpeg", "ffprobe", "yt-dlp"]
OPTIONAL_BINARIES = ["tesseract"]
CONFIG_DIR = Path.home() / ".config" / "claude-eyes"
CONFIG_FILE = CONFIG_DIR / ".env"
ENV_TEMPLATE = """# claude-eyes API configuration
#
# Whisper transcription fallback — used only when:
#   - the video has no native captions (yt-dlp can't pull subs), AND
#   - the user did not pass --transcript with their own subtitle file.
#
# Groq is preferred: whisper-large-v3 at a fraction of OpenAI's price and
# faster in practice. OpenAI is the compatible fallback.
#
# Get a Groq key:    https://console.groq.com/keys
# Get an OpenAI key: https://platform.openai.com/api-keys
#
# Leave both blank to disable Whisper. /see will still work — videos without
# captions just come back frames-only (or you can pass --transcript yourself).

GROQ_API_KEY=
OPENAI_API_KEY=
"""


def _which(name: str) -> str | None:
    return shutil.which(name)


def _check_binaries(names: list[str]) -> list[str]:
    return [b for b in names if not _which(b)]


def _check_file_permissions(path: Path) -> None:
    """Warn to stderr if a secrets file is world/group readable."""
    try:
        mode = path.stat().st_mode
        if mode & 0o044:
            sys.stderr.write(
                f"[claude-eyes] WARNING: {path} is readable by other users. "
                f"Run: chmod 600 {path}\n"
            )
            sys.stderr.flush()
    except OSError:
        pass


def _read_env_key(name: str) -> str | None:
    value = os.environ.get(name)
    if value and value.strip():
        return value.strip()
    if not CONFIG_FILE.exists():
        return None
    _check_file_permissions(CONFIG_FILE)
    try:
        for line in CONFIG_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, raw = line.partition("=")
            if key.strip() != name:
                continue
            raw = raw.strip()
            if len(raw) >= 2 and raw[0] in ('"', "'") and raw[-1] == raw[0]:
                raw = raw[1:-1]
            return raw or None
    except OSError:
        return None
    return None


def _have_api_key() -> tuple[bool, str | None]:
    if _read_env_key("GROQ_API_KEY"):
        return True, "groq"
    if _read_env_key("OPENAI_API_KEY"):
        return True, "openai"
    return False, None


def is_first_run() -> bool:
    """True if the installer hasn't completed successfully yet."""
    return _read_env_key("SETUP_COMPLETE") != "true"


def _scaffold_env() -> bool:
    """Create ~/.config/claude-eyes/.env with placeholders if missing."""
    if CONFIG_FILE.exists():
        return False
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(ENV_TEMPLATE, encoding="utf-8")
    try:
        CONFIG_FILE.chmod(0o600)
    except OSError:
        pass
    return True


def _write_setup_complete() -> None:
    """Idempotently append SETUP_COMPLETE=true to .env."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if CONFIG_FILE.exists():
        existing = CONFIG_FILE.read_text(encoding="utf-8")
        for line in existing.splitlines():
            if line.strip().startswith("SETUP_COMPLETE="):
                return
        if existing and not existing.endswith("\n"):
            existing += "\n"
        CONFIG_FILE.write_text(existing + "SETUP_COMPLETE=true\n", encoding="utf-8")
    else:
        CONFIG_FILE.write_text(ENV_TEMPLATE + "\nSETUP_COMPLETE=true\n", encoding="utf-8")
    try:
        CONFIG_FILE.chmod(0o600)
    except OSError:
        pass


def _brew_pkg(missing: list[str]) -> list[str]:
    pkgs: list[str] = []
    for bin_name in missing:
        if bin_name in ("ffmpeg", "ffprobe"):
            if "ffmpeg" not in pkgs:
                pkgs.append("ffmpeg")
        elif bin_name == "yt-dlp":
            if "yt-dlp" not in pkgs:
                pkgs.append("yt-dlp")
        elif bin_name == "tesseract":
            if "tesseract" not in pkgs:
                pkgs.append("tesseract")
        else:
            pkgs.append(bin_name)
    return pkgs


def _install_macos(missing: list[str]) -> tuple[bool, str]:
    if _which("brew") is None:
        return False, (
            "Homebrew is not installed. Install from https://brew.sh, then re-run setup. "
            "Or install manually: `brew install " + " ".join(_brew_pkg(missing)) + "`"
        )
    pkgs = _brew_pkg(missing)
    if not pkgs:
        return True, "nothing to install"
    cmd = ["brew", "install", *pkgs]
    print(f"[setup] running: {' '.join(cmd)}", file=sys.stderr)
    result = subprocess.run(cmd)
    if result.returncode != 0:
        return False, f"brew install failed with exit code {result.returncode}"
    return True, f"installed via brew: {', '.join(pkgs)}"


def _install_hint_linux(missing: list[str]) -> str:
    pkgs = _brew_pkg(missing)
    hints: list[str] = []
    if "ffmpeg" in pkgs:
        hints.append("apt: `sudo apt install ffmpeg` or dnf: `sudo dnf install ffmpeg`")
    if "yt-dlp" in pkgs:
        hints.append("`pipx install yt-dlp` (recommended) or `pip install --user yt-dlp`")
    if "tesseract" in pkgs:
        hints.append("apt: `sudo apt install tesseract-ocr` or dnf: `sudo dnf install tesseract`")
    return "\n  ".join(hints) if hints else "nothing to install"


def _install_hint_windows(missing: list[str]) -> str:
    pkgs = _brew_pkg(missing)
    hints: list[str] = []
    if "ffmpeg" in pkgs:
        hints.append("winget: `winget install Gyan.FFmpeg`")
    if "yt-dlp" in pkgs:
        hints.append("winget: `winget install yt-dlp.yt-dlp` or pip: `pip install --user yt-dlp`")
    if "tesseract" in pkgs:
        hints.append("winget: `winget install UB-Mannheim.TesseractOCR`")
    return "\n  ".join(hints) if hints else "nothing to install"


def _status() -> dict:
    """Structured preflight snapshot."""
    missing = _check_binaries(REQUIRED_BINARIES)
    missing_optional = _check_binaries(OPTIONAL_BINARIES)
    has_key, backend = _have_api_key()

    if not missing and has_key:
        status = "ready"
    elif missing and not has_key:
        status = "needs_install_and_key"
    elif missing:
        status = "needs_install"
    else:
        status = "needs_key"

    return {
        "status": status,
        "first_run": is_first_run(),
        "missing_binaries": missing,
        "missing_optional": missing_optional,
        "ocr_available": "tesseract" not in missing_optional,
        "whisper_backend": backend,
        "has_api_key": has_key,
        "config_file": str(CONFIG_FILE),
        "platform": platform.system(),
    }


def cmd_check(quiet: bool) -> int:
    """Silent-on-success preflight.

    Exit 0 with no output when ready. On failure, print one actionable line
    to stderr (suppressed under --quiet) and return:
      2 → required binaries missing
      3 → API key missing
      4 → both missing
    """
    s = _status()
    if s["status"] == "ready":
        return 0

    if not quiet:
        parts: list[str] = []
        if s["missing_binaries"]:
            parts.append(f"missing binaries: {', '.join(s['missing_binaries'])}")
        if not s["has_api_key"]:
            parts.append("no Whisper API key (GROQ_API_KEY or OPENAI_API_KEY)")
        installer = Path(__file__).resolve()
        sys.stderr.write(
            f"[claude-eyes] setup incomplete ({'; '.join(parts)}). "
            f"Run: python3 {installer}\n"
        )
        sys.stderr.flush()

    if s["missing_binaries"] and not s["has_api_key"]:
        return 4
    if s["missing_binaries"]:
        return 2
    return 3


def cmd_json() -> int:
    json.dump(_status(), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_clear_cache() -> int:
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        print("[setup] CLAUDE_PLUGIN_DATA not set; nothing to clear.", file=sys.stderr)
        return 0
    cache = Path(data) / "cache"
    if not cache.exists():
        print(f"[setup] no cache at {cache}", file=sys.stderr)
        return 0
    shutil.rmtree(cache, ignore_errors=True)
    print(f"[setup] cleared cache: {cache}")
    return 0


def cmd_install() -> int:
    missing = _check_binaries(REQUIRED_BINARIES)
    installed_deps = False
    if missing:
        system = platform.system()
        if system == "Darwin":
            ok, msg = _install_macos(missing)
            print(f"[setup] {msg}", file=sys.stderr)
            if not ok:
                return 2
            still_missing = _check_binaries(REQUIRED_BINARIES)
            if still_missing:
                print(f"[setup] still missing after install: {', '.join(still_missing)}", file=sys.stderr)
                return 2
            installed_deps = True
        elif system == "Linux":
            print("[setup] required dependencies missing on Linux — please install:", file=sys.stderr)
            print("  " + _install_hint_linux(missing), file=sys.stderr)
            return 2
        elif system == "Windows":
            print("[setup] required dependencies missing on Windows — please install:", file=sys.stderr)
            print("  " + _install_hint_windows(missing), file=sys.stderr)
            return 2
        else:
            print(f"[setup] unsupported platform ({system}). Install manually: {', '.join(missing)}", file=sys.stderr)
            return 2

    # Offer (but don't fail on) tesseract for OCR.
    optional_missing = _check_binaries(OPTIONAL_BINARIES)
    if optional_missing:
        system = platform.system()
        print(
            f"[setup] optional: {', '.join(optional_missing)} not installed — /see --ocr will be skipped silently.",
            file=sys.stderr,
        )
        if system == "Darwin" and _which("brew"):
            print(f"  Install with: brew install {' '.join(optional_missing)}", file=sys.stderr)
        elif system == "Linux":
            print(f"  Install hint: {_install_hint_linux(optional_missing)}", file=sys.stderr)
        elif system == "Windows":
            print(f"  Install hint: {_install_hint_windows(optional_missing)}", file=sys.stderr)

    created = _scaffold_env()
    if created:
        print(f"[setup] created config: {CONFIG_FILE}")
    else:
        print(f"[setup] config exists: {CONFIG_FILE}")

    has_key, backend = _have_api_key()
    if has_key:
        _write_setup_complete()
        print(f"[setup] ready. whisper backend: {backend}")
        if installed_deps:
            print("[setup] installed dependencies; claude-eyes is fully set up.")
        return 0

    print("")
    print("[setup] one step left: add a Whisper API key (or always pass --transcript with your own subs).")
    print("")
    print(f"  Edit {CONFIG_FILE} and set either:")
    print("    GROQ_API_KEY=...    (preferred — cheaper, faster; console.groq.com/keys)")
    print("    OPENAI_API_KEY=...  (fallback; platform.openai.com/api-keys)")
    print("")
    print("  Without a key, /see still works — videos without captions just come back frames-only.")
    return 3


def main() -> int:
    args = sys.argv[1:]
    quiet = "--quiet" in args
    args = [a for a in args if a != "--quiet"]

    if args:
        arg = args[0]
        if arg == "--check":
            return cmd_check(quiet)
        if arg == "--json":
            return cmd_json()
        if arg == "--clear-cache":
            return cmd_clear_cache()
    return cmd_install()


if __name__ == "__main__":
    raise SystemExit(main())
