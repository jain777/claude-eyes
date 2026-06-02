#!/usr/bin/env python3
"""/skillgen entry point.

Two modes:

  skillgen.py <source> [--name N] [--ask "…"]   default — "watch" mode
      Runs see.py with the tutorial profile + OCR, then prints a structured
      handoff template appended to the report. The Claude session that
      invoked /claude-eyes:skillgen reads the template, fills in the slots
      from the frames/OCR/transcript, writes a SKILL.md body to a temp
      file, and re-invokes this script in --scaffold mode.

  skillgen.py --scaffold --name N --dest D --body-file F [--plugin-name P]
      Assembles the final plugin layout:
          D/.claude-plugin/plugin.json
          D/skills/N/SKILL.md           ← body from --body-file
          (D/scripts/                   ← if --scripts-dir given)
      Then prints the exact `/plugin install` command for the user.

Keeping the synthesis intelligence in the LLM (not in this script) is
deliberate: the script's job is structured extraction + structured
scaffolding. Anything brittle (NLP, "what did the tutorial demonstrate?")
belongs in the model.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path


SCRIPT_DIR = Path(__file__).parent.resolve()


# ───── helpers ────────────────────────────────────────────────────────────

def _default_dest_root() -> Path:
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if data:
        return Path(data) / "generated"
    return Path.home() / ".local" / "share" / "claude-eyes" / "generated"


HANDOFF_TEMPLATE = """
---

# /skillgen — synthesis handoff

You now have the video's frames, OCR text, and transcript above. Your job is
to convert what was demonstrated in this video into a working Claude Code
skill. Follow these steps:

## 1. Read the evidence

- `Read` every frame's `.txt` OCR sibling first (they're cheap). For frames
  with no OCR text or where the question needs visual context, also `Read`
  the JPEG.
- Read the transcript above carefully — narration usually explains the WHY,
  the screen shows the WHAT.

## 2. Identify the skill

Answer these in your head before writing the SKILL.md body:

- **What ONE workflow does the video demonstrate?** A skill should do one
  thing well. If the video covers three workflows, pick one.
- **What's the trigger?** When should Claude invoke this skill in future
  conversations? "When the user wants to X" sentences make the best descriptions.
- **What are the inputs?** URL? File path? Free text? A flag combination?
- **What tools does the skill need?** Bash, Read, Write, AskUserQuestion?
- **What exact commands does the video run?** Pull these verbatim from the
  OCR of terminals/editors. These become the bash snippets in the skill.

## 3. Draft the SKILL.md body

Write the body (NOT including frontmatter — the scaffold adds that) to a temp
file using the Write tool. Use this structure:

```markdown
# {{skill-name}} — {{one-line purpose}}

## When to use
- ...

## How to invoke
**Step 1 — ...**
**Step 2 — run the command(s) demonstrated in the video:**

```bash
{{exact-command-from-OCR}}
```

**Step 3 — ...**

## Failure modes
- ...
```

Match the prose style of bradautomates/claude-video — concise, action-oriented,
specific exit-code → action tables, no "I will now do X" filler.

## 4. Scaffold

Once the body is written, invoke:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/skillgen.py" --scaffold \\
    --name "{{skill-name}}" \\
    --description "{{one-line description for frontmatter}}" \\
    --argument-hint "{{e.g. <input> [option]}}" \\
    --allowed-tools "Bash,Read,Write" \\
    --body-file "{{path-to-body-you-wrote}}"
```

The script will print the destination path and the exact `/plugin install`
command. Show those to the user — DO NOT install it for them; the user reviews
the generated SKILL.md first.

## 5. If the workflow needs a wrapper script

If the video demonstrates a multi-step bash workflow, propose extracting it
into `{{dest}}/scripts/{{skill-name}}.sh` and update the SKILL.md body to
invoke that wrapper instead of inlining every command. Ask the user via
AskUserQuestion whether they want a wrapper script before creating one.
"""


# ───── watch mode (default) ───────────────────────────────────────────────

def cmd_watch(args: argparse.Namespace) -> int:
    see = SCRIPT_DIR / "see.py"
    cmd = [sys.executable, str(see), args.source, "--profile", "tutorial", "--ocr"]
    if args.no_cache:
        cmd.append("--no-cache")
    if args.start:
        cmd += ["--start", args.start]
    if args.end:
        cmd += ["--end", args.end]
    if args.transcript:
        cmd += ["--transcript", args.transcript]
    if args.ask:
        cmd += ["--question", args.ask]

    result = subprocess.run(cmd)
    if result.returncode != 0:
        return result.returncode

    # Append the structured handoff for the calling Claude to act on.
    print(HANDOFF_TEMPLATE.replace("{{skill-name}}", args.name or "<chosen-name>"))
    return 0


# ───── scaffold mode ──────────────────────────────────────────────────────

def _safe_name(name: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in "-_" else "-" for c in name.strip().lower())
    cleaned = cleaned.strip("-_") or "skill"
    return cleaned[:64]


def _write_if_absent(path: Path, content: str) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def cmd_scaffold(args: argparse.Namespace) -> int:
    name = _safe_name(args.name)
    plugin_name = _safe_name(args.plugin_name or name)
    dest = Path(args.dest).expanduser().resolve() if args.dest else _default_dest_root() / plugin_name
    dest.mkdir(parents=True, exist_ok=True)

    # plugin.json — minimal, only created if missing (so user can keep
    # adding skills to the same plugin via repeated --scaffold runs).
    plugin_json = dest / ".claude-plugin" / "plugin.json"
    created_plugin = _write_if_absent(
        plugin_json,
        json.dumps({
            "name": plugin_name,
            "displayName": plugin_name,
            "version": "0.1.0",
            "description": args.plugin_description or f"Generated by claude-eyes /skillgen — {plugin_name}.",
            "license": "MIT",
            "keywords": ["claude-eyes", "skillgen"],
        }, indent=2) + "\n",
    )

    # SKILL.md — frontmatter + body. If body file is missing assume Claude
    # made a mistake and exit nonzero so the LLM can correct itself.
    if not args.body_file:
        print("error: --body-file is required", file=sys.stderr)
        return 2
    body_path = Path(args.body_file).expanduser().resolve()
    if not body_path.exists():
        print(f"error: body file not found: {body_path}", file=sys.stderr)
        return 2

    body = body_path.read_text(encoding="utf-8").strip()
    # Strip any frontmatter the LLM may have added — we own that.
    if body.startswith("---"):
        end = body.find("\n---", 3)
        if end != -1:
            body = body[end + 4:].lstrip()

    allowed = args.allowed_tools or "Bash, Read"
    frontmatter = [
        "---",
        f"name: {name}",
        f"description: {args.description}",
        f'argument-hint: "{args.argument_hint}"' if args.argument_hint else None,
        f"allowed-tools: {allowed}",
        "user-invocable: true",
        "---",
        "",
    ]
    skill_md_path = dest / "skills" / name / "SKILL.md"
    if skill_md_path.exists() and not args.overwrite:
        print(
            f"error: {skill_md_path} already exists. Re-run with --overwrite to replace.",
            file=sys.stderr,
        )
        return 3
    skill_md_path.parent.mkdir(parents=True, exist_ok=True)
    skill_md_path.write_text("\n".join(l for l in frontmatter if l is not None) + body + "\n", encoding="utf-8")

    print(f"scaffolded: {skill_md_path}")
    if created_plugin:
        print(f"created:    {plugin_json}")
    print()
    print("Review the generated SKILL.md, then install with:")
    print(f"  /plugin install {shlex.quote(str(dest))}")
    return 0


# ───── argparse wiring ────────────────────────────────────────────────────

def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="skillgen")
    ap.add_argument("--scaffold", action="store_true", help="Scaffold mode (see --help for required args)")

    # watch-mode args (positional source is required only in watch mode)
    ap.add_argument("source", nargs="?", help="Video URL or path (watch mode)")
    ap.add_argument("--name", default=None, help="Skill name (watch mode hint, scaffold mode required)")
    ap.add_argument("--ask", default=None, help="Optional user question to pass to /see")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--transcript", default=None)
    ap.add_argument("--no-cache", action="store_true")

    # scaffold-mode args
    ap.add_argument("--dest", default=None, help="Destination plugin dir (default: ${CLAUDE_PLUGIN_DATA}/generated/<plugin-name>)")
    ap.add_argument("--description", default=None, help="Skill frontmatter description (scaffold mode)")
    ap.add_argument("--argument-hint", default=None, dest="argument_hint")
    ap.add_argument("--allowed-tools", default=None, dest="allowed_tools")
    ap.add_argument("--body-file", default=None, dest="body_file", help="File containing the SKILL.md body")
    ap.add_argument("--plugin-name", default=None, dest="plugin_name", help="plugin.json name (defaults to skill name)")
    ap.add_argument("--plugin-description", default=None, dest="plugin_description")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing SKILL.md if present")
    return ap


def main() -> int:
    args = build_argparser().parse_args()
    if args.scaffold:
        if not args.name:
            print("error: --scaffold requires --name", file=sys.stderr)
            return 2
        if not args.description:
            print("error: --scaffold requires --description", file=sys.stderr)
            return 2
        return cmd_scaffold(args)

    if not args.source:
        print("error: watch mode requires a video source (URL or path)", file=sys.stderr)
        return 2
    return cmd_watch(args)


if __name__ == "__main__":
    raise SystemExit(main())
