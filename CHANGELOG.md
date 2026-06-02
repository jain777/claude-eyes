# Changelog

## 0.1.0 — initial release

- `/claude-eyes:see` — smart video viewer with scene + mpdecimate frame extraction, PTS-correct timestamps, contact-sheet preview, optional OCR, user-supplied transcript support, sha256-keyed cache.
- `/claude-eyes:skillgen` — watches a tutorial/demo video and scaffolds a Claude Code skill from it.
- `SessionStart` hook runs the preflight check once per session.
- Whisper fallback (Groq preferred, OpenAI alternate) ported from `bradautomates/claude-video`.
