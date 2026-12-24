<p align="center">
  <img src="assets/banner.svg" alt="Antigravity Token Guard — Unified Zero-Quality-Loss Token-Saving Pipeline" width="100%">
</p>

<p align="center">
  <a href="https://github.com/zackruce/antigravity-token-guard/releases/latest"><img src="https://img.shields.io/badge/Release-v1.5.0-22c55e?style=for-the-badge&logo=github&logoColor=white" alt="Release v1.5.0"></a>
  <a href="#benchmarks-real-measured-data"><img src="https://img.shields.io/badge/Total_Tokens-4.15x_Less_(--75.9%25)-0ea5e9?style=for-the-badge" alt="4.15x Total Token Reduction"></a>
  <a href="#benchmarks-real-measured-data"><img src="https://img.shields.io/badge/Uncached_Burn-3.75x_Less_(--73.4%25)-6366f1?style=for-the-badge" alt="3.75x Uncached Burn Reduction"></a>
  <a href="#zero-quality-loss--zero-issues-guarantee"><img src="https://img.shields.io/badge/Quality_Loss-0%25_(Full--Res_Vision)-10b981?style=for-the-badge" alt="Zero Quality Loss"></a>
  <a href="#verification--test-suite"><img src="https://img.shields.io/badge/Test_Suite-98%2F98_Python_%2B_13_Rust-22c55e?style=for-the-badge" alt="98/98 Python + 13 Rust Tests Passed"></a>
  <a href="AGENTS.md"><img src="https://img.shields.io/badge/AI_Ready-AGENTS.md_%7C_llms.txt-a855f7?style=for-the-badge" alt="AI Ready"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-f59e0b?style=for-the-badge" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B_(stdlib_only)-3776ab?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/Platform-Windows_%7C_macOS_%7C_Linux-334155?style=for-the-badge" alt="Cross-Platform">
</p>

<p align="center">
  <strong>Cut Google Antigravity token consumption by 3.75x–4.15x with zero reasoning, code, or vision quality loss.</strong><br>
  One unified CLI · One cross-platform installer · Zero third-party Python dependencies · Works across <strong>App, CLI, IDE, and ACP</strong>.
</p>

---

## Why This Exists

In production Antigravity usage, **two silent failure modes burn >75% of your token quota** without improving answer quality by a single bit:

1. **Unbounded File Reads & Noisy Command Output:** Reading a 6,000-line file (`~29,075 tokens`) just to inspect a 40-line function—or dumping a 200-line compiler spam log into context—inflates the conversation window past `160k–200k` tokens, where every subsequent turn re-pays for that bloat.
2. **Prompt-Cache Cold Misses:** Editing `GEMINI.md`/MCP configs mid-session or pausing >5 minutes at `>100k` context invalidates the cached prefix. In our real 30-day audit of **7,913 steps**, **206 cold misses alone accounted for 46.9M uncached tokens (50.6% of all uncached burn)**.

**Antigravity Token Guard** solves both automatically through a unified **5-layer pipeline** that enforces surgical reads, auto-bounds noisy commands, routes code discovery through **Serena LSP REPL** and **`outline.py`**, protects prompt-cache prefixes, and compacts idle conversations—**all while guaranteeing 100% full-resolution Vision/media passthrough and fail-open reliability**.

---

## How Prompt-Cache Protection Actually Works (No Background AFK Pings)

To be 100% transparent about what this tool does and does **not** do:

- **What `atg` does NOT do:** It does **not** send background API keep-alive pings or replay dummy requests while you are AFK. Pinging a model while you are away would silently burn quota even when idle.
- **What `atg` DOES do to prevent cold misses & shrink any unavoidable cold miss:**
  1. **Prevents self-inflicted mid-session cache busts:** The **Prefix-Edit Cache Guard** intercepts `write_file`, `write_to_file`, `edit_file`, `replace_file_content`, and `multi_replace_file_content` targeting `GEMINI.md`, `hooks.json`, `mcp_config.json`, `.mcp.json`, skills (`SKILL.md`), or rules (`/.gemini/rules/`, `/.agents/rules/`) whenever context is `>=80k`, prompting `"decision": "ask"` with the exact `~Nk`-token rebuild cost before you accidentally invalidate a warm cache.
  2. **Warns before *and* after the 5-minute TTL window (0 model tokens):** Between **4m and 5m idle** (`>=80k` ctx), `PreInvocation` emits a 0-model-token **Cache Warmth** UI tip (`~Ns left in typical 5m cache TTL`) so you can send your next turn while the cache is still hot—or run `/compact`. After **>=5m idle**, it estimates the cold-rebuild cost (`~Nk -> ~Mk` after `/compact`). `statusline.py` also renders `[cache:expiring Ns]` / `[cache:cold ~Nk]` when `idle_seconds` is supplied.
  3. **Makes every unavoidable cold miss 3x–4x smaller:** Even when you step away for an hour and a cold miss is unavoidable, keeping your active context at `~45k` instead of `~200k` cuts the cold rebuild by **~155k uncached tokens every single time**. `atg` keeps context lean automatically by bounding `read_file`/`view_file` (`200/250L`, `16 KB` byte cap), **auto-wrapping noisy `run_command` builds/tests/searches** with `run_bounded.py`, deduplicating identical `grep_search`/`find_by_name` calls, and compacting idle threads safely via `idle_compact.py` (with single-instance locking and per-conversation cooldowns).

<p align="center">
  <img src="assets/benchmark-savings.svg" alt="Measured Before vs After Token Consumption Benchmarks" width="100%">
</p>

---

## Benchmarks (Real Measured Data)

All numbers below were measured directly on real production Antigravity transcripts and live benchmarks via `atg test` and `atg report 30 --by-tool`:

### 1. Real 100-Session Production Replay (4,308 Steps)

| Metric | Baseline (Unguarded) | Antigravity Token Guard (L2) | Measured Improvement |
| :--- | ---: | ---: | :---: |
| **Total Input Tokens** | `886,354,723 tok` | `213,628,470 tok` | **4.15x smaller (-75.9%)** |
| **Uncached Tokens (Primary Cost)** | `57,536,510 tok` | `15,323,447 tok` | **3.75x smaller (-73.4%)** |
| **Cached Input Tokens** | `828,818,213 tok` | `198,305,023 tok` | **4.18x smaller (-76.1%)** |
| **Average Context Window / Step** | `205,746 tok` | `49,588 tok` | **4.15x leaner (-75.9%)** |
| **Hard-Cap Payload Savings Alone** | `46.8M chars` raw reads | `12.05M chars` shed directly | **`read_file` -23.3%, `read_board` -251k, `run_cmd` -892k** |

> **Community Real-World Telemetry (Windows Antigravity GUI App — [@Hunther4](https://github.com/zackruce/antigravity-token-guard/issues/4)):** Across 14 days of daily usage (2,497 steps, `v1.3.1` → `v1.3.3`), `AvgCtx` dropped from `64k–261k` (14d avg `144.7k`) to **`56.2k–67.9k`**, uncached burn fell from `~21k–25k` to **`8.5k–11.3k`/step**, and `>=160k` steps dropped from `33.6%` to **`0.0%`**. A 54-session replay (`atg test`, 3,719 steps) measured **`2.87x` total / `3.08x` uncached** — so typical day-to-day GUI App usage usually lands around **~2.5x–3x** (climbing toward `4x+` on heavier/longer sessions).

### 2. Per-Task Discovery & Output Compression

| Task | Raw Unbounded Read | With Token Guard | Reduction | Measured Latency |
| :--- | ---: | ---: | :---: | :---: |
| **6,000-line Rust module (`outline.py --filter`)** | `116,303 chars` (`~29,075 tok`) | `281 chars` (`~70 tok`) | **413.9x smaller** | `50 ms` |
| **6,000-line Rust module (Serena LSP REPL)** | `116,303 chars` (`~29,075 tok`) | `7,395 chars` (`~1,848 tok`) | **15.7x smaller** | `200 ms` |
| **194 KB JSON telemetry map (`outline.py`)** | `193,800 chars` (`~48,450 tok`) | `267 chars` (`~66 tok`) | **725.8x smaller** | `37 ms` |
| **22 KB noisy build log (`run_bounded.py`)** | `22,000 chars` | `9,680 chars` (`exit=7` + middle `error[E0308]` kept) | **2.27x smaller** | `< 20 ms` |
| **200x repeated compiler progress lines** | `200 lines` | `1 line + [x200 repeated]` | **200x smaller** | `< 5 ms` |
| **8-way parallel `PreToolUse` hook stress** | — | **0 lock errors, 0 dropped updates** | **Fail-open** | `~55 ms` median |

### 3. Where Tokens Actually Go (30-Day Telemetry Audit)

<p align="center">
  <img src="assets/tool-payload-breakdown.svg" alt="30-Day Production Tool Payload Breakdown" width="100%">
</p>

---

## Architecture & How Every Layer Works

<p align="center">
  <img src="assets/pipeline-architecture.svg" alt="Unified 5-Layer Pipeline Architecture" width="100%">
</p>

```mermaid
flowchart LR
    U[User Prompt / Turn] --> L1[Layer 1: PreInvocation Hook<br/>token_guard.py]
    L1 -->|100k/160k · 4m TTL Pre-Warn · >=5m Idle| UI[UI-Only Tip<br/>0 Model Tokens]
    L1 -->|>=240k Context| SM[Concise Compact Warning]
    L1 --> A[Antigravity Agent]

    A --> T{Tool Call}
    T -->|Image / PDF / Video / ByteOffset| V[100% Full-Res Bypass<br/>Zero Quality Loss]
    T -->|read_file / view_file| L2[Layer 2: PreToolUse Hook<br/>200/250L · 16KB Cap · Union Dedupe]
    T -->|run_command / grep_search| B[Auto-Bound Noisy Cmds<br/>& Dedupe Identical Searches]
    T -->|edit/write Prefix Config @>=80k| P[Prefix-Edit Cache Guard<br/>Ask Before Busting Cache]
    T -->|Code Discovery| L3[Layer 3: Serena LSP REPL<br/>or outline.py AST/Schema]
    T -->|Builds / Tests / Logs| L4[Layer 4: run_bounded.py<br/>12KB Cap · Spam Collapse · Spill Log]

    L2 & B & L3 & L4 & V --> R[Lean, High-Signal Context]
    R --> L5[Layer 5: statusline.py · idle_compact.py · token_report.py]
```

### Layer 1: `PreInvocation` Context & Cache Guard (`bin/token_guard.py`)
- **Zero-Token UI Nudges & Cache-TTL Pre-Warning:** Scans the tail of `transcript_full.jsonl` (including rotated `chunks/transcript_full/*.jsonl` and `antigravity-acp` sessions) in `<15ms`. Emits `user_markdown` UI-only tips (**0 model tokens**) at **100k** and **160k** context, at **4m–5m idle** (`>=80k` ctx, before typical 5m cache TTL expires), and at **>=5m idle** (with estimated cold-rebuild vs post-`/compact` savings).
- **240k / 360k Hard Warning:** Only at `>=240k` does it inject a concise one-line `systemMessage` telling the model to finish the current step and recommend `/compact`.
- **Auto-Re-arm on `/compact`:** Automatically detects context drops after `/compact` and resets thresholds, read cache, and search cache cleanly.
- **Headless Serena Auto-Enable:** If a prompt says *"file tools only"* or *"no shell commands"*, it reminds the agent once per session that `mcp(serena/*)` is globally pre-approved and safe to use for read-only LSP discovery.

### Layer 2: `PreToolUse` Surgical Read, Command & Prefix Guard (`bin/token_guard.py`)
- **Inline Auto-Outline & Context-Adaptive Read Caps:** On large supported files (`>=350` lines) at `>=25k` context, an unbounded `read_file`/`view_file` is denied once with an **inline `[Lstart-Lend]` symbol outline** embedded directly in the hook reason so the agent jumps straight to the target lines without an extra shell call (retrying unbounded still works, capped to `1..200`). As context grows, **adaptive read caps** automatically tighten from `200/250L` (`16 KB`) down to `150/180L` (`12 KB`) at `>=120k` and `100/120L` (`10 KB`) at `>=180k`. High-noise lockfiles & minified bundles (`package-lock.json`, `Cargo.lock`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `poetry.lock`, `*.min.js`, `*.min.css`, `*.map`) are denied once with `outline.py`/search guidance and allow immediate single-step retry without double-denying.
- **Single-Line Spill Guard (Line 1 & Line 2+):** Files with `>20 KB` (`20,480` bytes) on any inspected line (e.g. minified bundles or spilled `output.txt`) are denied once with exact `ByteOffset` / `serena_repl` instructions; retrying explicitly is allowed so you're never stuck.
- **Isolated Per-Conversation Duplicate, Sub-Slice & Contiguous-Union Read Dedupe:** Tracks `(path, mtime_ns, start..end)` in isolated per-conversation files (`cache/conv_<hash>.json`) with ownership-safe cross-platform advisory locks (`msvcrt.locking` on Windows / `fcntl.flock` on POSIX) and separate telemetry (`cache/token_guard_stats.json`). Re-reading an identical, strictly-contained, or contiguous-union unchanged slice is denied once (and retrying one sub-slice does not silence warnings for other sub-slices); editing the file immediately invalidates its cache.
- **Automatic Noisy-Command Bounding & Spin-Loop Breaker (`run_command`):** Transparently wraps simple, unchained noisy build/test/search commands (`cargo check/test/build/clippy`, `pytest`, `npm/pnpm/yarn/bun test/build/lint`, `go test/build`, `dotnet build/test`, `rg`, `grep`, `make`) with lossless streaming `run_bounded.py` so verbose output never bloats context or inflates future cold misses. Complex piped/redirected commands pass through untouched; disable anytime with `ATG_AUTO_WRAP_COMMANDS=0`. Also catches **command spin loops** (3 identical `run_command` invocations with no file edits in between), denying once with recovery guidance and allowing immediate retry (`ATG_SPIN_LOOP_LIMIT`).
- **Search Dedupe (`grep_search` / `find_by_name`):** Blocks identical repeated searches within 15 steps once (allowing immediate retry and auto-invalidating on any file write).
- **Expanded Prefix-Edit Cache Guard:** Intercepts `write_file`, `write_to_file`, `edit_file`, `replace_file_content`, and `multi_replace_file_content` targeting `GEMINI.md`, `~/.gemini/config/*`, `~/.gemini/skills/*`, `SKILL.md`, `hooks.json`, `mcp_config.json`, `.mcp.json`, or `.gemini/rules/` / `.agents/rules/` when context is `>=80k`, returning `"decision": "ask"` with the estimated `~Nk`-token cold-rebuild cost.
- **Subagent Budget Injection & Board Cap:** Automatically appends a compact token-budget rule to `invoke_subagent` prompts (idempotently) and defaults `read_board` to `limit=25` when omitted.

### Layer 3: Symbol-First Discovery (`Serena LSP REPL` + `bin/outline.py`)
- **Serena LSP REPL (`configure_serena.py`):** Exposes just **2 tools** (`initial_instructions` + `serena_repl`, `~1,161 tok` total schema instead of ~25 individual MCP tool schemas) so the agent can batch `get_symbols_overview`, `find_symbol`, and `find_referencing_symbols` in a single `0.20s` round-trip.
- **Zero-Dependency `outline.py`:** Instant local symbol & structure maps with exact `[Lstart-Lend]` line numbers for:
  - **Code:** Python (true `ast` including `if`/`try`/`with` blocks and `posonly`/`kwonly` args), Rust, TypeScript/JavaScript, Go, C/C++, C#, Java, Kotlin, Shell/PowerShell, SQL
  - **Data & Config:** JSON, JSONL, YAML, TOML, Markdown
  - **Diffs & Logs:** Unified `.diff`/`.patch` (`+adds/-dels` per file) and `.log` error/traceback extraction
  - Supports multi-file input, `--git-diff` (maps dirty git hunks directly to enclosing symbols), `--filter <substr>` (case-insensitive substring), `--max <N>`, and `--json`.

### Layer 4: Bounded Command Runner (`bin/run_bounded.py`)
- **Streaming Low-RAM Execution & Lossless Spam Collapsing:** Streams child output line-by-line (never buffering multi-hundred-MB logs in RAM) and collapses 3+ consecutive identical progress/compiler lines into `line  [x200 repeated]` (with CSI+OSC ANSI-safe comparison) without losing unique lines.
- **Head + Tail + Middle Error Hunks + Source Context Snippets:** Passes output `<=12 KB` (`--max-chars 12000`) verbatim; for larger output, prints non-overlapping first `40` lines (`--head`), last `60` lines (`--tail`) with per-line truncation and hard summary budget enforcement, and **scans the omitted middle** for up to 40 `error`, `failed`, `panic`, `traceback`, Python `*Error:`, `exception`, or `fatal` lines inline. Pass `--error-context N` to embed `+-N` lines of source context around failing stack frames/diagnostics automatically.
- **Zero Lost Data:** Always spills the full untruncated raw output to `<temp>/agy_cmd_logs/`, prints its path, preserves the exact process exit code (`127` on missing executable, `124` on timeout), and automatically prunes spill logs older than 7 days.

### Layer 5: Lifecycle, Prefix Audits, Handoffs, Watcher & Telemetry (`handoff.py`, `prefix_audit.py`, `cache_watch.py`, `statusline.py`, `idle_compact.py`, `token_report.py`)
- **`handoff.py` (`atg handoff`):** Zero-LLM-token deterministic `HANDOFF.md` generator (`<=30` lines) combining recent transcript prompts, active read-cache file anchors, current git branch/delta, and recent failed spill logs for clean fresh-thread resumes.
- **`prefix_audit.py` (`atg audit-prefix`, `atg profile`):** Audits fixed static-prefix token overhead (`GEMINI.md`, `AGENTS.md`, rules, skills, and MCP server schemas), flags volatile timestamp cache-busters, and saves/switches lean MCP server profiles (`atg profile save lean --servers serena` / `atg profile use lean`) with automatic `.bak.*` backups.
- **`cache_watch.py` (`atg watch`):** Zero-API-call prompt-cache TTL watcher across App, IDE, CLI, and ACP (`--once --json` or `--notify` desktop notifications) that alerts before your 5-minute warm cache expires on `>=80k` sessions.
- **`statusline.py`:** Compact CLI status bar (`--compact` supported) showing live context usage, prompt-cache hit %, `/compact` nudges at `>=160k`/`>=200k`, cache TTL/cold cues (`[cache:expiring Ns]` / `[cache:cold ~Nk]` when `idle_seconds` is provided), and quota remaining.
- **`idle_compact.py`:** Silent background compactor for **Antigravity CLI threads (`antigravity-cli`)** using native `agy conversations compact` with a **single-instance advisory lock**, **per-conversation 24h cooldowns** (`--cooldown-hours 24`) so one giant uncompactable chat never blocks compacting healthy threads, 7-day stale backup pruning (`--prune-backups-days 7`), and `--status [--json]` inspection. *(GUI App chats stay untouched by the background job—run `/compact` directly in the App when the 0-model-token UI tip fires.)*
- **`token_report.py`:** Audits daily token burn, average context, uncached/step, cache hit %, cold misses, **Cold-Miss Impact & Context-Diet estimator**, **weighted cost burn & leak diagnostics (`--cost`)**, and `--by-tool` payload breakdown across **App, CLI, IDE, and ACP** (including rotated `chunks/transcript_full/*.jsonl` and `chunks/transcript/*.jsonl`), with `--csv` and structured `--json` (`--by-tool` / `--cost`) output (`days`, `summary`, `cold_miss_impact`, `weighted_burn`, `leaks`, `tools`).

---

## Zero Quality Loss & Zero Issues Guarantee

Why does Antigravity Token Guard save **73%–76% of tokens** without degrading accuracy?

| Invariant | How It Is Enforced |
| :--- | :--- |
| **100% Full-Res Vision & Media** | Images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`, `.ico`, `.svg`, `.avif`, `.heic`, `.heif`, `.tif`, `.tiff`), documents (`.pdf`), audio/video, archives, databases, and ML weights bypass every read cap immediately (`{"decision": "allow"}`). Screenshots and visual inputs are **never** downscaled, cropped, or truncated. |
| **Exact Code Precision** | We never summarize or lossily paraphrase source code. The agent gets an exact `[Lstart-Lend]` symbol map via Serena LSP or `outline.py`, then reads the **exact, verbatim lines** it needs. |
| **Never Blocks Critical Work** | Every guard is **fail-open** (malformed JSON, empty stdin, missing transcripts, or lock timeouts always return `allow` with exit code `0`). Duplicate-read, duplicate-search, high-noise, and single-line spill guards all allow immediate explicit retries. |
| **Preserves Middle Errors & Exit Codes** | `run_bounded.py` never hides a failure buried in the middle of a build log and always propagates the exact exit code. |
| **Zero Concurrency Races** | Isolated per-conversation state files + ownership-safe advisory locking + atomic temp-file `os.replace` verified under 8-way parallel hook stress (`0` lock errors). |

---

## Download & Releases

Download a standalone release archive directly from **[GitHub Releases (v1.5.0)](https://github.com/zackruce/antigravity-token-guard/releases/latest)** (Python 3.10+ stdlib only, zero `pip install` needed):

- **[`antigravity-token-guard-v1.5.0.zip`](https://github.com/zackruce/antigravity-token-guard/releases/download/v1.5.0/antigravity-token-guard-v1.5.0.zip)** (Windows / cross-platform)
- **[`antigravity-token-guard-v1.5.0.tar.gz`](https://github.com/zackruce/antigravity-token-guard/releases/download/v1.5.0/antigravity-token-guard-v1.5.0.tar.gz)** (macOS / Linux)

> **Prefer automated setup?** Give `https://github.com/zackruce/antigravity-token-guard` to your local AI and ask it to clone and set it up on your PC (it will follow [`AGENTS.md`](AGENTS.md)).

---

## Quick Start & Installation

Requires **Python 3.10+** (standard library only — zero `pip install` needed).

### Windows (PowerShell)
```powershell
git clone https://github.com/zackruce/antigravity-token-guard.git
cd antigravity-token-guard
.\install.ps1
```

### macOS / Linux
```bash
git clone https://github.com/zackruce/antigravity-token-guard.git
cd antigravity-token-guard
chmod +x install.sh && ./install.sh
```

### Direct Python Installer (All Platforms)
```bash
# Standard install (backs up existing files, merges hooks.json with absolute paths, runs doctor + test)
python install.py

# Also configure Serena LSP REPL (~/.serena/serena_config.yml) and register background idle compaction
python install.py --configure-serena --schedule

# Opt-in experimental Rust engine (`atg-fast` binary + staged Antigravity plugin; requires Rust/cargo)
python install.py --experimental

# Dry-run or test into an isolated directory
python install.py --target /tmp/test-gemini-home

# Cleanly uninstall, remove scheduled task, and restore the latest GEMINI.md.bak*
python install.py --uninstall
```

> **What the installer touches:** Copies the unified scripts into `~/.gemini/bin/`, installs compact `GEMINI.md`, merges `token_guard.py` hooks into `~/.gemini/config/hooks.json` with absolute interpreter and script paths (preserving any other hooks you already have), installs `statusline.py` into `~/.gemini/antigravity-cli/`, and automatically backs up any overwritten file to `.bak.<YYYYMMDD-HHMMSS>`.

---

## Unified `atg` CLI Reference

<p align="center">
  <img src="assets/terminal.svg" alt="Antigravity Token Guard — Live atg CLI Showcase (doctor, report, outline, test)" width="100%" />
</p>

Everything in the pipeline is accessible through one unified command:

```bash
python ~/.gemini/bin/atg.py <command> [options]
```

| Command | Description | Example |
| :--- | :--- | :--- |
| `doctor` | Check Python, files, `hooks.json` & runnable Python path, `agy`, Serena, and fail-open smoke tests (`--json`, `--tune`) | `python ~/.gemini/bin/atg.py doctor --tune` |
| `stats` | Live hook telemetry (reads capped, inline outlines, spin loops, high-noise blocked, commands bounded, duplicates caught, estimated tokens saved) | `python ~/.gemini/bin/atg.py stats` |
| `config` | Effective thresholds, cache/stats paths, and active `ATG_*` / `TOKEN_GUARD_*` overrides (`--json`) | `python ~/.gemini/bin/atg.py config` |
| `test` | Run the full 98-check regression, stress, v1.4/v1.5, P1 security, Serena LSP & replay benchmark suite | `python ~/.gemini/bin/atg.py test` |
| `report` | Daily token, cold-miss impact, weighted cost/leak & prompt-cache audit across App, CLI, IDE & ACP (`--json`, `--csv`, `--by-tool`, `--cost`) | `python ~/.gemini/bin/atg.py report 30 --cost --by-tool` |
| `outline` | Fast multi-file AST/schema/Shell/SQL/diff/log symbol map with `[Lstart-Lend]` line numbers & `--git-diff` | `python ~/.gemini/bin/atg.py outline --git-diff` |
| `run` | Streaming bounded command runner with ANSI-safe error scan, `--error-context`, spam collapse & spill log | `python ~/.gemini/bin/atg.py run --error-context 2 -- pytest -q` |
| `handoff` | Zero-LLM-token `<=30`-line `HANDOFF.md` generator from local transcript, read anchors & git delta | `python ~/.gemini/bin/atg.py handoff --workspace .` |
| `audit-prefix` | Audit static prefix bloat (`GEMINI.md`, rules, skills, MCP schemas) & detect cache-busting timestamps (`--json`) | `python ~/.gemini/bin/atg.py audit-prefix` |
| `profile` | Save & switch lean MCP config profiles (`list`, `save --servers`, `use`, `show`) with automatic backups | `python ~/.gemini/bin/atg.py profile save lean --servers serena` |
| `watch` | Zero-API-call prompt-cache TTL watcher with optional OS desktop alerts (`--once --json`, `--notify`) | `python ~/.gemini/bin/atg.py watch --notify` |
| `compact` | Silent locked idle conversation compactor + 24h cooldowns + 7d backup pruner (`--status [--json]`) | `python ~/.gemini/bin/atg.py compact --status` |
| `serena` | Configure `~/.serena/serena_config.yml` for REPL-only mode (`--dry-run`, `--check`) | `python ~/.gemini/bin/atg.py serena --check` |
| `statusline` | Render the live CLI statusline from stdin JSON (`--compact`, optional `idle_seconds` TTL cue) | `echo '{"context_tokens":100000,"idle_seconds":270}' \| python ~/.gemini/bin/atg.py statusline --compact` |
| `fast` | Pass-through to the opt-in Rust engine (`snapshot`, `mcp`, `search`, `outline`, `checks`, `version`) | `python ~/.gemini/bin/atg.py fast snapshot --raw` |

---

## Configuration (Environment Variables)

<details>
<summary><strong>Expand All Configurable Environment Variables &amp; Default Thresholds</strong></summary>

All thresholds are configurable via `ATG_*` environment variables (legacy `TOKEN_GUARD_*` aliases also work and can be inspected via `atg config`):

| Variable | Default | Purpose |
| :--- | :---: | :--- |
| `GEMINI_HOME` | `~/.gemini` | Override the Antigravity config root directory |
| `ATG_STATE` | `~/.gemini/cache/token_guard_state.json` | Override the hook state cache directory anchor |
| `ATG_STATS` | `~/.gemini/cache/token_guard_stats.json` | Override the hook telemetry counters JSON path |
| `ATG_MAX_UNBOUNDED_LINES` | `250` | File length threshold before unbounded reads are capped |
| `ATG_UNBOUNDED_CAP_LINES` | `200` | Line cap applied to unbounded reads (`ATG_UNBOUNDED_MAX_LINES` alias) |
| `ATG_MAX_BOUNDED_SPAN` | `250` | Max lines for explicit `StartLine..EndLine` slices (`ATG_EXPLICIT_MAX_LINES` alias) |
| `ATG_MAX_READ_BYTES` | `16384` | Byte-aware cap (16 KB) for dense/minified text files |
| `ATG_SINGLE_LINE_SPILL_BYTES` | `20480` | Single-line threshold (20 KB) before prompting `ByteOffset` / `serena_repl` |
| `ATG_BOARD_DEFAULT_LIMIT` | `25` | Default `limit` injected into unbounded `read_board` calls |
| `ATG_DUP_WINDOW` | `15` | Step window for duplicate read and duplicate search detection |
| `ATG_PREFIX_GUARD_CTX` | `80000` | Context threshold above which editing prefix/MCP/skill configs asks first |
| `ATG_IDLE_TOKENS` | `80000` | Minimum context tokens before cache-TTL idle tips trigger |
| `ATG_CACHE_WARM_WARN_SECONDS` | `240` | Idle gap (4m) before emitting a 0-token warm-cache TTL pre-warning |
| `ATG_IDLE_GAP_SECONDS` | `300` | Idle gap (5m) before emitting a 0-token cold-cache `/compact` tip |
| `ATG_AUTO_WRAP_COMMANDS` | `1` | Auto-wrap simple noisy `run_command` calls in `run_bounded.py` (`0` to disable) |
| `ATG_INLINE_OUTLINE` | `1` | Serve inline `[Lstart-Lend]` symbol outline once on large unbounded reads (`0` to disable) |
| `ATG_INLINE_OUTLINE_MIN_LINES` | `350` | Minimum file lines before Inline Auto-Outline triggers |
| `ATG_INLINE_OUTLINE_MIN_CTX` | `25000` | Minimum conversation context tokens before Inline Auto-Outline triggers (`0` for turn-1) |
| `ATG_INLINE_OUTLINE_MAX_ITEMS` | `35` | Maximum symbol entries embedded in an Inline Auto-Outline map |
| `ATG_ADAPTIVE_CAPS` | `1` | Tighten read line/byte caps automatically at `>=120k` and `>=180k` context (`0` to disable) |
| `ATG_SPIN_LOOP_LIMIT` | `3` | Identical unedited `run_command` repetitions before denying once (`0` to disable) |

</details>
---

## Optional: Serena LSP MCP Integration

<details>
<summary><strong>Expand Serena LSP REPL Setup &amp; Verification Steps</strong></summary>

To enable 2-tool batched LSP queries (`initial_instructions` + `serena_repl`):
1. Merge `examples/mcp_config.serena.json` into `~/.gemini/config/mcp_config.json` (or `~/.gemini/antigravity/mcp_config.json`).
2. Run `python ~/.gemini/bin/atg.py serena --trust "/path/to/your/repos/**"` to enable `repl_only_mode: true` and disable the browser dashboard.
3. Verify with `python ~/.gemini/bin/atg.py test` — Section 4 runs a live Serena MCP handshake and batched query probe automatically.

</details>
---

## Verification & Test Suite

<details>
<summary><strong>Expand 98-Check Self-Contained Regression, Concurrency &amp; Replay Suite Breakdown (+ 13 Rust Tests)</strong></summary>

Run `python ~/.gemini/bin/atg.py test` at any time (works both installed and directly from a local git checkout). The suite is **100% self-contained** (uses synthetic 6,000-line Rust, 188 KB JSON, YAML, TOML, Shell, SQL, diff, and log fixtures) and verifies:

- **Section 1 (38 checks):** Fail-open handling, `.png`/`.webp`/`.pdf` full-res passthrough, 200/250-line and 16 KB byte caps, duplicate/sub-slice/contiguous-union dedupe (with isolated sub-slice retry tracking), immediate edit-time cache invalidation, single-line 44 KB spill guard (line 1 & line 2+), high-noise lockfile & minified bundle guard (single-step retry without double-deny), UTF-8 payload & negative `env_int` clamping, relative `Path` resolution via `cwd`, `run_command` auto-bounding (including quoted/Windows-path commands, `sys.executable` resolution, `shutil.which` binary-availability check to skip missing binaries/shell aliases, and injection/unsafe-quote rejection), multi-surface transcript fallthrough when an earlier surface dir is empty, `grep_search` dedupe, expanded prefix-edit guard (`GEMINI.md`, `mcp_config.json`, `.mcp.json`, `write_to_file`), `invoke_subagent` budget injection, `read_board` limit, 256 KB tail scan, chunked transcript fallback, 240k warning, post-`/compact` reset, 4m warm-cache TTL pre-warning, 5m cold-cache idle tip, `ATG_*` env overrides, and headless Serena auto-enable.
- **Section 2 (1 check):** 8-way parallel hook concurrency & latency stress test across isolated per-conversation state files (`0` lock errors).
- **Section 3 (32 checks):** `outline.py` (Python AST incl. `if`/`try`/`with` & `posonly`/`kwonly` args, 6,000-line Rust, JSON, YAML, TOML, Shell, SQL, multi-file, unified diff `--json`, log errors, non-code `.txt` fallback skip), `token_report.py` (`--json`, `--csv`, `--json --by-tool` with `cold_miss_impact`), `run_bounded.py` (streaming output, 128 KB chunked newline-free blob spill, middle error preservation, ANSI stripping, long-line truncation, non-overlapping HEAD/TAIL, exit `127`, Windows `.cmd` shim resolution, `--timeout` child process-tree cleanup, 200x spam collapse), `statusline.py` (`--compact`, shorthand keys, cache-cold cues, malformed/bool safety), `idle_compact.py` (`--status --json` + exit `0` no-op cooldown & verdict logging), `configure_serena.py --check` (incl. 2-space indented lists & missing keys), and `atg doctor/stats/config/version`.
- **Section 3B (12 checks — v1.4.0 & v1.5.0 Upgrade Suite):** Inline Auto-Outline (deny once with symbol map -> retry capped `1..200`), Context-Adaptive Caps (`150L @150k`, `100L @200k`), Command Spin-Loop Breaker (deny 3rd identical unedited command -> retry allow), `run_bounded.py --error-context` source snippet embedding, `outline.py --git-diff` enclosing-symbol mapping, `atg handoff` `<=30`-line `HANDOFF.md` generation, `atg audit-prefix` (incl. 24 KB rule-file truncation cap) + `atg profile save/use --servers`, `atg watch --once --json` + `atg report --cost --json` (incl. cache-miss cause attribution & sustained collapse runs), `atg fast` snapshot/version passthrough, and `install.py --experimental` stage + `--uninstall` cleanup.
- **Section 3C (11 checks — P1 Security, Reliability & UX Regression Suite):** Workspace-jailed `--error-context` secret-file blocking, `PreInvocation` task-restriction precedence, `0o700`/`0o600` MCP profile permissions & secret redaction, Windows UTF-8/ANSI bounded runner hardening, nested statusline `hit_pct`/sub-1k/adaptive-cap/cost cues, and 4 MB tail-scan cache-watcher reliability.
- **Section 4 (4 checks, auto-enabled when Serena is installed):** `agy mcp list`, live MCP handshake, `initial_instructions` session, and live `serena_repl` batched query.
- **Section 5 (Benchmark):** Live before-vs-after discovery comparison + 100-session transcript replay.

</details>
---

## Troubleshooting

<details>
<summary><strong>Expand Common Troubleshooting &amp; Rollback Tips</strong></summary>

- **Hooks not firing?** Run `python ~/.gemini/bin/atg.py doctor` to verify `hooks.json` syntax, absolute Python runner resolution, and script paths.
- **Need to read a huge minified line?** Pass `ByteOffset` (or `ContentOffset`) — Token Guard always passes offset reads through untouched. Or simply retry the read once.
- **Want to disable auto-wrapping of `run_command`?** Set `ATG_AUTO_WRAP_COMMANDS=0` in your environment.
- **Want to undo a background compaction?** Native `agy conversations compact --undo` works out of the box for any backup within the 7-day retention window.

</details>
---

## FAQ

<details>
<summary><strong>Does this send background API keep-alive pings while I am AFK?</strong></summary>
No. <code>atg</code> never sends hidden or background API requests while you are away. Instead, it prevents self-inflicted mid-session cache busts (editing <code>GEMINI.md</code>, MCP configs, skills, or rules at >=80k context), gives a 0-model-token UI warning at 4m–5m idle before the typical 5-minute TTL expires, and keeps your context window 3x–4x leaner so any unavoidable cold miss costs far fewer uncached tokens.
</details>

<details>
<summary><strong>Does this reduce model intelligence, code accuracy, or image/screenshot quality?</strong></summary>
No. Source code is never summarized or paraphrased—the model reads exact verbatim slices after locating them via AST/LSP line ranges. All images, screenshots, PDFs, audio, and video bypass every hook completely untouched at full resolution.
</details>

<details>
<summary><strong>Does it require any third-party Python packages?</strong></summary>
No. Every script in <code>bin/</code> and <code>install.py</code> uses only the Python 3.10+ standard library.
</details>

<details>
<summary><strong>What happens if a hook script encounters a corrupt file or unexpected input?</strong></summary>
Every hook is strictly fail-open: any exception or malformed stdin returns <code>{"decision": "allow"}</code> (or <code>{}</code>) with exit code <code>0</code> so Antigravity is never blocked.
</details>

<details>
<summary><strong>Which Antigravity surfaces are supported?</strong></summary>
All four: Antigravity App (<code>antigravity</code>), CLI (<code>antigravity-cli</code>), IDE (<code>antigravity-ide</code>), and ACP (<code>antigravity-acp</code>), including newer rotated <code>chunks/transcript_full/*.jsonl</code> logs.
</details>

<details>
<summary><strong>Is there an AI-agent-friendly guide for coding agents using this repo?</strong></summary>
Yes — see <a href="AGENTS.md">AGENTS.md</a> and <a href="llms.txt">llms.txt</a>.
</details>

---

## Repository Structure

<details>
<summary><strong>Expand Complete Repository Directory Tree</strong></summary>

```text
antigravity-token-guard/
├── README.md                       # Full documentation, real benchmarks & architecture
├── AGENTS.md                       # Dedicated AI agent operational guide
├── llms.txt                        # LLM & AI-search index
├── LICENSE                         # MIT License
├── GEMINI.md                       # Compact global Antigravity token-efficiency ruleset
├── install.py                      # Cross-platform installer (backup, merge, doctor, test)
├── install.ps1                     # Windows PowerShell wrapper
├── install.sh                      # macOS / Linux shell wrapper
├── assets/
│   ├── banner.svg                  # Custom dark-mode hero banner
│   ├── benchmark-savings.svg       # Real measured before/after benchmark chart
│   ├── pipeline-architecture.svg   # 5-layer architecture + Vision bypass diagram
│   ├── tool-payload-breakdown.svg  # 30-day production tool payload breakdown chart
│   └── terminal.svg                # Animated atg CLI live session showcase
├── bin/
│   ├── _common.py                  # Shared stdlib primitives (FileLock, atomic writes, env helpers)
│   ├── atg.py                      # Unified CLI entrypoint
│   ├── token_guard.py              # PreInvocation + PreToolUse fail-open hook
│   ├── outline.py                  # Multi-language AST/schema/diff/log outliner + --git-diff
│   ├── run_bounded.py              # Streaming bounded command runner + --error-context + spill logs
│   ├── handoff.py                  # Zero-LLM-token <=30-line HANDOFF.md generator
│   ├── prefix_audit.py             # Static prefix-bloat auditor + lean MCP profile manager
│   ├── cache_watch.py              # Zero-API-call prompt-cache TTL watcher (--notify)
│   ├── token_report.py             # Multi-surface daily, --by-tool & --cost/leak token auditor
│   ├── idle_compact.py             # Silent background compactor + stale backup pruner
│   ├── statusline.py               # Live CLI HUD (ctx, cache%, quota%)
│   ├── configure_serena.py         # Cross-platform Serena REPL-only configurator
│   └── test_level2_suite.py        # 98-check regression, stress, v1.5.0, P1 security, LSP & replay suite
├── config/
│   └── hooks.json                  # Portable PreInvocation & PreToolUse hook config
├── crates/
│   └── atg-fast/                   # Opt-in Rust acceleration engine (SessionStart snapshot + stdio MCP)
├── experimental/
│   └── plugin/                     # Experimental Antigravity plugin manifest, hooks, rules & MCP config
└── examples/
    └── mcp_config.serena.json      # Example Serena MCP server config
```

</details>
