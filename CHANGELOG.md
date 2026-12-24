# Changelog

All notable changes to **Antigravity Token Guard** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.5.0] — 2026-12-25

Major v1.5.0 release adding the opt-in Rust acceleration engine (`atg-fast`) and Antigravity plugin, 24 KB rule-file silent-truncation auditing, cache-miss cause attribution & sustained collapse diagnostics, and 6 P1 security, reliability, and UX fixes (PR #6). Default Python installs remain 100% stdlib-only and unaffected unless `--experimental` is passed.

### Added
- **24 KB Rule-File Truncation Audit (`bin/prefix_audit.py`):** Flags `GEMINI.md`, `AGENTS.md`, `CLAUDE.md`, and rule files exceeding Antigravity's `24,000 B` silent truncation cap (`exceeds_rule_cap`, `rule_cap_violations`, and actionable recommendations).
- **Cache-Miss Cause Attribution & Sustained Collapse Diagnostics (`bin/token_report.py`):** `atg report --cost` now classifies cold misses into `idle_gap_5m`, `active_slow_gap`, `model_switch`, `compaction_reset`, and `first_turn_or_prefix_shift`, and detects `sustained_collapse_runs` (`>=3` consecutive cold misses).
- **Opt-In Rust Acceleration Engine & Experimental Plugin (`crates/atg-fast/`, `experimental/plugin/`, `install.py --experimental`, `atg fast`):** Zero-`unsafe`, zero-network Rust binary providing a `<=1,500 B` `SessionStart` workspace snapshot (`atg-fast snapshot`) and a compact stdio MCP server (`atg-fast mcp`, 3 schemas `<=1,280 B` each) for parallel `batch_search`, `batch_outline`, and concurrent `run_checks` with water-filling output budgets, process-tree timeout cleanup, and private FIFO spill logs. Cleanly removed by `install.py --uninstall`.
- **Expanded Verification Suite (`bin/test_level2_suite.py` + `crates/atg-fast`):** Expanded to **98 checks** (adding Section 3C P1 security/reliability/UX regressions and v1.5.0 feature checks) plus **13 Rust unit tests**.

### Fixed & Hardened (PR #6)
- **Error-context secret leak prevention (`bin/run_bounded.py`):** Resolves canonical paths via `os.path.realpath`, rejects files outside the workspace root (including symlink escapes), enforces a source-extension allowlist, and blocks `.env*`, `.pem`, `.key`, `.p12`, `.pfx`, `.netrc`, and credential/secret files.
- **Respect explicit task/user restrictions in `PreInvocation` (`bin/token_guard.py`):** Removed the unconditional Serena headless `injectSteps` override so `"file tools only"` / `"no commands"` instructions always take precedence.
- **MCP profile permissions & secret redaction (`bin/_common.py`, `bin/prefix_audit.py`):** Enforces `0o700`/`0o600` POSIX permissions on saved MCP profiles, `mcp_config.json`, and `.bak` backups, and redacts `env` values and secret keys by default in `atg profile show --json` (opt-in `--reveal-secrets`).
- **Bounded runner UTF-8 & ANSI hardening (`bin/run_bounded.py`):** Reconfigures `stdout`/`stderr` to UTF-8 (`errors="replace"`) to prevent Windows `cp1252` pipe crashes, strips ANSI escapes from spilled head/tail buffers when enabled, and normalizes ANSI before stack-frame matching.
- **Statusline accuracy & cues (`bin/statusline.py`):** Computes exact `hit_pct` (including `cache:0%`) from nested `current_usage`, renders sub-1k counts (`ctx:850` instead of `ctx:0k`), and surfaces adaptive-cap (`cap:150L`/`cap:100L`) and USD cost cues.
- **Cache watcher reliability (`bin/cache_watch.py`):** Expands tail scanning to bounded 4 MB chunks, skips 0-byte/0-token trailing records, clamps `warn_secs < ttl_secs`, reaps notification subprocesses cleanly, and extends Windows balloon display time to `5500ms`.

---

## [1.4.0] — 2026-12-21

Major v1.4.0 feature release adding in-hook Inline Auto-Outline, context-adaptive read caps, spin-loop detection, `--error-context` source snippets, `--git-diff` symbol mapping, zero-LLM-token session handoffs, static prefix & MCP profile auditing, prompt-cache TTL desktop alerts, and cost-weighted burn telemetry.

### Added
- **Inline Auto-Outline (`bin/token_guard.py`):** When an unbounded `read_file`/`view_file` targets a large supported file (`>=350` lines) at `>=25k` context, `PreToolUse` denies once and embeds a compact in-process `[Lstart-Lend]` symbol map directly in the reason so the agent jumps straight to the target lines without an extra shell round-trip (retrying unbounded still succeeds, capped to `1..200`). Configurable via `ATG_INLINE_OUTLINE`, `ATG_INLINE_OUTLINE_MIN_LINES`, `ATG_INLINE_OUTLINE_MIN_CTX`, and `ATG_INLINE_OUTLINE_MAX_ITEMS`.
- **Context-Adaptive Read Caps (`bin/token_guard.py`):** Automatically tightens read caps as conversation context grows (`150L` unbounded / `180L` bounded / `12 KB` at `>=120k` ctx; `100L` / `120L` / `10 KB` at `>=180k` ctx). Opt out with `ATG_ADAPTIVE_CAPS=0`.
- **Command Spin-Loop Breaker (`bin/token_guard.py`):** Detects when an identical `run_command` repeats `3x` (`ATG_SPIN_LOOP_LIMIT`) with no file edits in between, denying once with recovery guidance while allowing an explicit retry.
- **Error Source Snippets (`bin/run_bounded.py`):** New `--error-context N` flag embeds `+-N` lines of source context around failing stack frames/diagnostics on non-zero exits (covering both spilled logs and deduped-back-under-budget outputs).
- **Git-Diff Symbol Mapping (`bin/outline.py`):** New `--git-diff` (with `--cwd` and `--json`) maps modified git hunks directly to their enclosing functions/classes/symbols.
- **Zero-LLM-Token Session Handoff (`bin/handoff.py` / `atg handoff`):** Generates a crisp `<=30`-line `HANDOFF.md` directly from local transcript tail, active read-cache file anchors, git delta, and recent failed spill logs—spending `0` model tokens.
- **Prefix-Bloat Auditor & MCP Profile Manager (`bin/prefix_audit.py` / `atg audit-prefix`, `atg profile`):** Measures fixed per-turn token tax across `GEMINI.md`, `AGENTS.md`, rules, skills, and MCP server schemas, detects volatile date/timestamp cache-busters, and supports `atg profile <list|save|use|show>` with `--servers <csv>` filtering and timestamped `.bak.*` backups.
- **Cache-TTL Rescue Watcher (`bin/cache_watch.py` / `atg watch`):** Zero-API-call watcher across App, IDE, CLI, and ACP (`--once --json` or continuous `--notify` desktop alerts) warning before the 5-minute prompt-cache TTL expires on `>=80k` threads.
- **Weighted Cost & Leak Telemetry (`bin/token_report.py` / `atg report --cost`):** Adds weighted input/cached/output burn accounting (`weighted_burn`), automatic leak diagnostics (`leaks`), and full structured `--cost --json` payloads while keeping plain `--json` array-compatible.
- **Doctor Tuning Advisor (`bin/atg.py`):** Added `atg doctor --tune` for personalized prefix, inline-outline, watcher, and Serena recommendations, plus `inline_outlines_served` and `spin_loops_caught` telemetry counters in `atg stats`.
- **Expanded Verification Suite (`bin/test_level2_suite.py`):** Expanded from 75 to **83 checks** (new Section 3B covering all 8 v1.4.0 features end-to-end).

---

## [1.3.4] — 2026-12-21

Global `GEMINI.md` safety, Windows PowerShell 5.1 feasibility, and rule-consistency overhaul based on 6 rounds of blind A/B evaluation.

### Changed & Fixed
- **Respect user/task permission boundaries (`GEMINI.md` — closes #5 by @Hunther4):** Added an explicit precedence clause (*"user/task restrictions always override these helpers"*) and removed the `mcp(serena/*)` pre-approval carve-out on `"file tools only"` / `"no commands"` briefs so `serena_repl` never bypasses explicit task restrictions.
- **Windows PowerShell 5.1 paths & `run_bounded.py --` mode (`GEMINI.md` — #5):** Added PowerShell-safe `"$env:USERPROFILE\.gemini\bin\..."` path examples for `outline.py` and `run_bounded.py`, switched the recommended invocation from `-c "<cmd>"` (`shell=True`) to `-- <cmd>` (`shell=False`, with guidance to wrap pipes/cmdlets in `powershell -NoProfile -Command` / `cmd /c` / `sh -c`), and documented the `>12k chars after dedup` head/errors/tail + spill path behavior so agents inspect inline output first instead of re-running.
- **Consistent `>200L` vs `<=200L` threshold & cleaner tool/context guidance (`GEMINI.md` — #5):** Closed the `80–200L` threshold gap between Serena LSP and `outline.py`, removed hardcoded Serena `<9.5 KB` / `max_answer_chars=30000` constants in favor of filtering inside `serena_repl`, distinguished callable `swarm` from human-only `/swarm`, updated `/compact` to `suggest /compact` at major milestones, scoped `HANDOFF.md` to `(when writable)` in the artifact/scratch dir (`never repo root`), made the re-read rule post-compaction safe (`"still in context"`), and added `"unless the user explicitly asks"` to the mid-thread `GEMINI.md`/config edit guard.
  - Huge thanks to **@Hunther4** for running 6 rounds of blind A/B evaluation and contributing the refined cross-platform `GEMINI.md` ruleset!

---

## [1.3.3] — 2026-12-15

Reliability and edge-case hardening release eliminating missing-binary / shell-alias wrap errors, bounding peak RAM on newline-free stdout blobs, and tightening multi-surface transcript discovery and CLI documentation.

### Fixed
- **Executable check before `run_command` auto-wrapping (`bin/token_guard.py`):** Added `_command_executable_available()` (`shutil.which` + relative-path `cwd` check) inside `_maybe_wrap_noisy_command()` so unavailable binaries (e.g. `rg` when not installed) and shell aliases/functions are left untouched instead of being rewritten into `run_bounded.py -- <cmd>` (`shell=False`, which threw `[WinError 2]`).
- **Multi-surface transcript fallthrough (`bin/token_guard.py`):** Fixed `_resolve_transcript_candidates()` so an empty `.system_generated/logs/` directory in an earlier surface (`antigravity`) falls through cleanly to populated transcripts in `antigravity-cli`, `antigravity-ide`, or `antigravity-acp`.
- **Bounded chunk streaming for newline-free stdout (`bin/run_bounded.py`):** Replaced unbounded line iteration (`for raw_bytes in proc.stdout:`) with `proc.stdout.readline(131_072)` so multi-hundred-MB single-line/minified blobs spill verbatim in 128 KB chunks without blowing up RAM.
- **Additional `serena` lookup path (`bin/atg.py`):** `atg doctor` now also checks `~/.gemini/bin` in addition to `~/.local/bin` and `PATH`.

### Changed
- **Explicit CLI scope for `idle_compact.py`:** Clarified in `idle_compact.py --help`, `README.md`, and `AGENTS.md` that `idle_compact.py` compacts Antigravity CLI threads (`antigravity-cli`) via `agy conversations compact`, while GUI App chats use `/compact` when the 0-model-token UI tip fires.
- **Test & CI hardening (`bin/test_level2_suite.py`, `.github/workflows/ci.yml`):** Expanded the self-contained verification suite from 72 to **75 checks** (adding cross-platform `PATH` executable shims, unavailable-binary bypass, empty-surface transcript fallthrough, and 260 KB newline-free blob spill tests), and added a Windows PowerShell 5.1 `Parser::ParseFile` check for `install.ps1` in CI.
- **Repo hygiene:** Added `CHANGELOG.md`, `SECURITY.md`, and `.gitattributes`.

---

## [1.3.2] — 2026-12-15

### Fixed
- **Windows `.cmd`/`.bat` shims, timeout process-tree cleanup & Python interpreter resolution (PR #3 — @Hunther4):** Resolved `cmd[0]` via `shutil.which()` in `run_bounded.py`, terminated entire process trees on `--timeout` (`taskkill /T /F` on Windows; `os.killpg` on POSIX), and used `sys.executable` safely in auto-wrapped commands.
- **No-op compaction cooldown (`bin/idle_compact.py`):** Put `exit=0` no-op runs (`skipped: nothing to reclaim`) on `--cooldown-hours` cooldown and preserved opening + final verdict lines in logs.
- **Quoted & Windows-path command wrapping (`bin/token_guard.py`):** Replaced strict regex with `_is_safe_simple_command()` supporting balanced double quotes and Windows paths while rejecting shell injection, empty `""`, and trailing `\"`.
- **Safe isolated `--uninstall` (`install.py`):** Scoped Windows Scheduled Task removal strictly to the default `~/.gemini` install path.
- **Cross-drive Windows tests (`bin/test_level2_suite.py`):** Added `ValueError` fallback for cross-drive `os.path.relpath()`.
- Escaped hyphen in shields.io reduction badges so badges render reliably.

---

## [1.3.1] — 2026-12-14

### Added & Fixed
- Hardened per-conversation state isolation and advisory locking under 8-way parallel hook stress.
- Added high-noise lockfile & minified bundle guard (`package-lock.json`, `Cargo.lock`, `*.min.js`, `*.map`) with single-deny retry allowance.
- Upgraded `run_bounded.py` to streaming capture with long-line truncation, non-overlapping HEAD/TAIL, and exit `127` on missing executable.
- Hardened `outline.py` Python AST walker (`if`/`try`/`with` blocks, `posonly`/`kwonly` args, no code regex fallback on `.txt`) and `configure_serena.py` indented YAML list handling.

---

## [1.3.0] — 2026-12-14

### Added
- Client-side prompt-cache protection: expanded Prefix-Edit Cache Guard (`GEMINI.md`, `hooks.json`, `mcp_config.json`, `.mcp.json`, skills/rules), 4m–5m warm-cache TTL pre-warnings, and cold-miss cost estimates (zero background AFK pings).
- Automatic `run_command` bounding with `run_bounded.py` and `grep_search`/`find_by_name` duplicate dedupe.
- Per-conversation cooldowns in `idle_compact.py` and Cold-Miss Impact analytics in `token_report.py`.

---

## [1.2.0] — 2026-12-14

### Added
- `statusline.py --compact` HUD mode and flat shorthand JSON keys.
- `idle_compact.py --status [--json]`, `configure_serena.py --check` drift detection, and cross-platform GitHub Actions CI matrix (Ubuntu, macOS, Windows × Python 3.10 / 3.12).

---

## [1.1.0] — 2026-12-14

### Added
- Multi-file `outline.py` with Shell/PowerShell, SQL, YAML, TOML, JSONL, diff, and log support (`--json`).
- ANSI-safe error extraction and `[xN repeated]` spam collapsing in `run_bounded.py`.
- `atg config [--json]`, `token_report.py --csv`, contiguous-union read dedupe, immediate edit-time cache invalidation, and `install.py --uninstall`.

---

## [1.0.0] — 2026-12-13

### Added
- Initial public release of **Antigravity Token Guard**: unified 5-layer zero-quality-loss token-saving pipeline for Google Antigravity (`App`, `CLI`, `IDE`, `ACP`), pure Python 3.10+ stdlib only.
