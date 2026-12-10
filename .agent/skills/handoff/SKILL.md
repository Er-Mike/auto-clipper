---
name: handoff
description: >-
  Compresses the current auto-clipper session into a compact handoff packet in chat
  and workspace/HANDOFF.md. Trigger when the user says "run handoff" or "handoff",
  finishes a roadmap step, or wants to compress session state before opening a fresh chat.
---

# Session Handoff (`auto-clipper`)

## Rules
1. Inspect only `git status --short`, `git diff --stat`, and recent session decisions;
   never re-read large unmodified files (`clip_finder.py`, `gui.py`, `reframer.py`, `tiktok.py`).
2. Confirm `config.json` (`tiktok` section), `workspace/tiktok_auth.json`, and
   `workspace/tiktok_queue.json` were not touched (check `git diff -- config.json` only if modified).
3. NEVER output secrets, API keys, OAuth tokens, `client_key`, `client_secret`, or raw
   contents of `workspace/*_auth.json` / `workspace/llm_keys.json`.
4. Print the filled template verbatim in chat AND write/overwrite the exact same text to
   `workspace/HANDOFF.md` (gitignored).

## Output Template (strictly < 25 lines when filled)
```markdown
**Status:** <1-2 lines>

**Files changed:**
- `<path>` — <1 short phrase>

**Key decisions & invariants:**
- <non-obvious constraints only, or "None">

**Checks run:**
- `<command>` — <PASS / FAIL / NOT RUN>

**Open issues:**
- <TODOs or "None">

**Next step:** <1-2 actionable lines for the next chat>
```
