# AGENTS.md - AI Agent Guide for Antigravity Token Guard

This repository provides a **unified, zero-quality-loss 5-layer token-saving and prompt-cache pipeline** for Google Antigravity (`App`, `CLI`, `IDE`, and `ACP`).

## Core Invariants (Must Never Be Violated)

1. **Zero Quality Loss:**
   - Never summarize, downsample, or truncate Vision/media inputs (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`, `.ico`, `.svg`, `.avif`, `.heic`, `.heif`, `.pdf`, audio/video, binaries, or `ByteOffset`/`ContentOffset` reads). All media/binary inputs must bypass `token_guard.py` completely untouched (`{"decision": "allow"}`).
   - Never lossily paraphrase source code. Use symbol-first discovery (`Serena LSP REPL` or `outline.py`) to obtain exact `[Lstart-Lend]` ranges, then read exact verbatim lines.
2. **Fail-Open Hooks:**
   - `bin/token_guard.py` must **always** exit `0` and return `{"decision": "allow"}` (for `PreToolUse`) or `{}` (for `PreInvocation`) on malformed JSON, empty stdin, missing transcripts, or lock contention.
3. **Zero Third-Party Dependencies:**
   - All scripts in `bin/` and `install.py` must remain pure Python 3.10+ standard library.
4. **Cross-Platform & Zero Hardcoded Personal Paths:**
   - Always resolve paths via `GEMINI_HOME` / `os.path.expanduser("~")`. Never hardcode OS-specific usernames or drive letters.

## Unified CLI (`bin/atg.py`)

Prefer routing operations through the unified CLI:
- `python bin/atg.py doctor [--json] [--tune]` - Verify installation health (21 core checks including `_common.py`, v1.4.0 modules, `PreToolUse` fail-open smoke test, runnable `hooks.json` Python path, and optional personalized tuning advice).
- `python bin/atg.py stats [--json] [--reset]` - Inspect live hook telemetry (reads capped, inline outlines served, spin loops caught, high-noise reads blocked, commands bounded, duplicate searches/reads, TTL pre-warns, estimated tokens saved).
- `python bin/atg.py config [--json]` - Show effective thresholds, cache/stats paths, and active `ATG_*` / `TOKEN_GUARD_*` overrides.
- `python bin/atg.py test` - Run the full 98-check regression, 8-way concurrency stress, v1.4/v1.5 upgrade, P1 security, live Serena LSP probe, and real transcript replay suite (works directly from a local checkout).
- `python bin/atg.py report [days] [--by-tool] [--cost] [--top N] [--surface App|CLI|IDE|ACP] [--json|--csv]` - Audit daily token usage, cache hit rate, cold-miss impact estimator, weighted burn & leaks, and top tool payloads (`--json --by-tool` / `--json --cost` return structured `days`, `summary`, `cold_miss_impact`, `weighted_burn`, `leaks`, `tools`).
- `python bin/atg.py outline <file...> [--git-diff] [--filter <substr>] [--max <N>] [--json]` - Emit compact `[Lstart-Lend]` maps (or git-diff enclosing symbols) for Python, Rust, TS/JS, Go, C/C++, C#, Java, Kotlin, Shell/PowerShell, SQL, JSON, JSONL, YAML, TOML, Markdown, unified diffs, and logs.
- `python bin/atg.py run [--head N] [--tail N] [--error-context N] [--timeout S] [--no-ansi-strip] -- <cmd...>` - Execute noisy build/test commands with streaming low-RAM capture, ANSI-safe spam collapsing, middle-error preservation, source snippets, spill logs, and exact exit-code propagation.
- `python bin/atg.py handoff [--workspace DIR] [--out PATH]` - Generate a zero-LLM-token `<=30`-line `HANDOFF.md` from local transcript, read anchors, git delta, and recent failed spill logs.
- `python bin/atg.py audit-prefix [--json]` / `atg.py profile <list|save|use|show> [name] [--servers s1,s2]` - Audit static prefix bloat and save/switch lean MCP config profiles with timestamped backups.
- `python bin/atg.py watch [--once --json] [--notify]` - Zero-API-call prompt-cache TTL watcher across App, IDE, CLI, and ACP.
- `python bin/atg.py compact [--dry-run] [--status [--json]] [--timeout 300] [--cooldown-hours 24] [--prune-backups-days 7]` - Silent locked background compaction for Antigravity CLI threads (`antigravity-cli`) via `agy conversations compact` with per-conversation cooldowns and backup telemetry (GUI App chats use `/compact` on the UI tip).
- `python bin/atg.py serena [--trust "<glob>"] [--dry-run] [--check]` - Configure or drift-check `~/.serena/serena_config.yml` for REPL-only mode.
- `python bin/atg.py statusline [--compact]` - Live CLI statusline formatter (supports native nested JSON, flat shorthand keys, and optional `idle_seconds` cache TTL cues).
- `python bin/atg.py fast <subcmd>` - Pass through to the opt-in Rust `atg-fast` binary (`snapshot`, `mcp`, `search`, `outline`, `checks`, `version`).
- `python bin/atg.py version` - Print current semver (`v1.5.0`).

## Component Map

| File | Role |
| :--- | :--- |
| `bin/_common.py` | Shared stdlib-only primitives (`gemini_root`, `env_int`, `env_bool`, ownership-safe `FileLock`, `atomic_write_text`, `atomic_write_json`, `SURFACE_DIRS`). |
| `bin/token_guard.py` | `PreInvocation` + `PreToolUse` hook with isolated per-conversation state (`cache/conv_<hash>.json`), separate telemetry (`cache/token_guard_stats.json`), Inline Auto-Outline (`>=350L @>=25k`), Context-Adaptive Read Caps (`150L @>=120k`, `100L @>=180k`), Command Spin-Loop Breaker, high-noise lockfile/minified guard, 200/250L & 16 KB caps, line-2+ spill guard, exact/sub-slice/contiguous-union read dedupe, `run_command` auto-bounding, `grep_search`/`find_by_name` dedupe, immediate edit-time cache invalidation, expanded prefix-edit cache guard (`GEMINI.md`, `hooks.json`, `mcp_config.json`, `.mcp.json`, skills/rules), 4m warm-cache TTL pre-warnings, chunked transcript fallback, and 0-token UI tips. |
| `bin/outline.py` | Multi-language AST/regex/schema/Shell/SQL/diff/log outliner with multi-file, `--git-diff`, & `--json` support. |
| `bin/run_bounded.py` | Streaming bounded command runner with CSI+OSC ANSI-safe error extraction, `--error-context` source snippets, lossless `[xN repeated]` spam collapsing, per-line truncation, hard summary budget, and 7-day spill cleanup. |
| `bin/handoff.py` | Zero-LLM-token `<=30`-line `HANDOFF.md` generator from local transcript, read anchors, git delta, and spill logs. |
| `bin/prefix_audit.py` | Static prefix-bloat & MCP schema auditor (`atg audit-prefix`) plus lean MCP profile switcher (`atg profile`). |
| `bin/cache_watch.py` | Zero-API-call prompt-cache TTL watcher (`atg watch`) with `--once --json` and `--notify` desktop alerts. |
| `bin/token_report.py` | Multi-surface JSONL transcript auditor (`antigravity`, `antigravity-cli`, `antigravity-ide`, `antigravity-acp`, plus rotated `chunks/transcript_full/*.jsonl` & `chunks/transcript/*.jsonl`) with Cold-Miss Impact estimator, `--cost` weighted burn/leaks, `--json [--by-tool|--cost]`, and `--csv` export. |
| `bin/idle_compact.py` | Silent locked background compactor with 24h per-conversation cooldowns + stale `conversations_precompact` backup pruner. |
| `bin/statusline.py` | Live CLI statusline formatter (`ctx`, `cache%`, `/compact` nudges, cache TTL/cold cues, `quota%`). |
| `bin/configure_serena.py` | Portable indentation-aware Serena MCP configurator (`repl_only_mode: true`, headless dashboard off). |
| `bin/test_level2_suite.py` | Self-contained synthetic + live verification suite (98 checks, resolves scripts from `__file__`). |
| `crates/atg-fast/` / `experimental/plugin/` | Opt-in zero-`unsafe`, zero-network Rust acceleration engine (`SessionStart` snapshot + batched stdio MCP) and Antigravity plugin (`install.py --experimental`). |
| `CHANGELOG.md` / `SECURITY.md` | Full Keep-a-Changelog release history (`v1.0.0` -> `v1.5.0`) and local-only security policy. |
| `.github/workflows/ci.yml` | Cross-platform GitHub Actions CI matrix (Ubuntu, macOS, Windows x Python 3.10/3.12). |
| `config/hooks.json` | Portable hook registration for `PreInvocation` and `PreToolUse`. |
| `GEMINI.md` | Compact global Antigravity system ruleset. |
| `install.py` / `install.ps1` / `install.sh` | Non-destructive cross-platform installer & `--uninstall` cleaner with timestamped `.bak.<ts>` backups, absolute interpreter + hook paths, scheduled task cleanup, and `hooks.json` merge. |

## Verification Workflow for Agents Modifying This Repo

1. Edit scripts under `bin/`, `config/`, or `GEMINI.md`.
2. Test an isolated install: `python install.py --target /tmp/atg-verify`.
3. Run the full suite: `python /tmp/atg-verify/bin/atg.py doctor --json && python /tmp/atg-verify/bin/atg.py test`.
4. Test clean removal: `python install.py --target /tmp/atg-verify --uninstall`.
5. Confirm **0 failures** and **0 personal path residue** before committing.
