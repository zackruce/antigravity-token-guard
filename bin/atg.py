"""Unified CLI for the Antigravity Token-Saving Pipeline (`atg`).

Provides a single entry point for every layer of the pipeline:
  - atg doctor      : Verify hooks, binaries, Python, Serena MCP, statusline, and fail-open health (--json)
  - atg stats       : Live hook telemetry (reads capped, duplicates blocked, estimated tokens saved) (--json/--reset)
  - atg config      : Show effective Token Guard thresholds, paths, and active env overrides (--json)
  - atg test        : Run the full zero-quality-loss regression, concurrency, and benchmark suite
  - atg report      : Cross-surface (App/IDE/CLI/ACP) daily token, cache-hit, and top-tool audit (--json/--csv)
  - atg outline     : Fast [Lstart-Lend] AST/structure outliner for code, shell, SQL, JSON, YAML, TOML, diffs, logs
  - atg run         : Lossless bounded command runner with ANSI-safe spill-to-file + error extraction
  - atg compact     : Silent background idle conversation compactor (--dry-run, --status [--json])
  - atg serena      : Tune ~/.serena/serena_config.yml for Level 2 LSP operation (--dry-run, --check)
  - atg statusline  : Live context window + cache-hit + quota statusline (stdin JSON, --compact)
  - atg guard       : Deterministic PreInvocation / PreToolUse hook entrypoint (stdin JSON)
  - atg version     : Print Antigravity Token Guard version
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys

ATG_VERSION = "1.5.0"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import FileLock, atomic_write_json, gemini_root


def _gemini_root() -> str:
    return gemini_root()


def _find_atg_fast_bin() -> str | None:
    env_bin = (os.environ.get("ATG_FAST_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    names = ("atg-fast.exe", "atg-fast") if os.name == "nt" else ("atg-fast", "atg-fast.exe")
    repo_root = os.path.dirname(SCRIPT_DIR)
    search_dirs = (
        os.path.join(_gemini_root(), "bin"),
        os.path.join(repo_root, "crates", "atg-fast", "target", "release"),
        os.path.join(repo_root, "crates", "atg-fast", "target", "debug"),
    )
    for base in search_dirs:
        for name in names:
            cand = os.path.join(base, name)
            if os.path.isfile(cand):
                return cand
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def _cmd_fast(argv: list[str]) -> int:
    exe = _find_atg_fast_bin()
    if not exe:
        print(
            "atg-fast binary not found. Install it with:\n"
            "  python install.py --experimental\n"
            "or build from source:\n"
            "  cargo build --release --manifest-path crates/atg-fast/Cargo.toml",
            file=sys.stderr,
        )
        return 1
    proc = subprocess.run([exe] + argv)
    return int(proc.returncode)


def _split_cmd_tokens(cmd: str, *, posix: bool | None = None) -> list[str]:
    cmd = cmd.strip()
    if not cmd:
        return []
    use_posix = (os.name != "nt") if posix is None else posix
    try:
        toks = shlex.split(cmd, posix=use_posix)
    except ValueError:
        parts: list[str] = []
        if cmd.startswith('"'):
            end_q = cmd.find('"', 1)
            if end_q > 1:
                parts.append(cmd[1:end_q])
                rest = cmd[end_q + 1 :].strip()
                if rest:
                    parts.extend(p.strip('"') for p in rest.split())
                return parts
        return [p.strip('"').strip("'") for p in cmd.split()]
    if not use_posix:
        toks = [
            t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t
            for t in toks
        ]
    return toks


def _extract_hook_commands(hooks_dict: dict) -> list[tuple[str, str]]:
    """Return list of (hook_event, command_str) for all token-guard PreInvocation and PreToolUse hooks."""
    tg = hooks_dict.get("token-guard") or {}
    if not isinstance(tg, dict):
        return []
    cmds: list[tuple[str, str]] = []
    for entry in tg.get("PreInvocation", []) or []:
        if isinstance(entry, dict):
            cmd = str(entry.get("command") or "").strip()
            if cmd:
                cmds.append(("PreInvocation", cmd))
    for group in tg.get("PreToolUse", []) or []:
        if not isinstance(group, dict):
            continue
        for entry in group.get("hooks", []) or []:
            if isinstance(entry, dict):
                cmd = str(entry.get("command") or "").strip()
                if cmd:
                    cmds.append(("PreToolUse", cmd))
    return cmds


def _extract_hook_python(hooks_dict: dict) -> str:
    for _, cmd in _extract_hook_commands(hooks_dict):
        toks = _split_cmd_tokens(cmd)
        if toks:
            return toks[0]
    return ""


def _runner_exists(exe: str) -> bool:
    return bool(exe) and (os.path.isfile(exe) or bool(shutil.which(exe)))


def _extract_script_arg(tokens: list[str]) -> str:
    for tok in tokens[1:]:
        if not tok.startswith("-"):
            return tok
    return ""


def _cmd_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="atg doctor", description="Verify Token Guard installation health")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    parser.add_argument("--tune", action="store_true", help="Emit personalized quota-tuning recommendations from prefix & stats")
    args = parser.parse_args(argv)

    g_root = _gemini_root()
    checks: list[tuple[str, bool, str]] = []

    checks.append(("Python >= 3.10", sys.version_info >= (3, 10), sys.version.split()[0]))

    for rel in (
        "GEMINI.md",
        os.path.join("config", "hooks.json"),
        os.path.join("bin", "_common.py"),
        os.path.join("bin", "token_guard.py"),
        os.path.join("bin", "outline.py"),
        os.path.join("bin", "run_bounded.py"),
        os.path.join("bin", "token_report.py"),
        os.path.join("bin", "idle_compact.py"),
        os.path.join("bin", "configure_serena.py"),
        os.path.join("bin", "handoff.py"),
        os.path.join("bin", "prefix_audit.py"),
        os.path.join("bin", "cache_watch.py"),
        os.path.join("antigravity-cli", "statusline.py"),
    ):
        full = os.path.join(g_root, rel)
        checks.append((f"File: ~/.gemini/{rel.replace(os.sep, '/')}", os.path.isfile(full), "present" if os.path.isfile(full) else "MISSING"))

    hooks_p = os.path.join(g_root, "config", "hooks.json")
    if os.path.isfile(hooks_p):
        try:
            with open(hooks_p, "r", encoding="utf-8") as fh:
                hd = json.load(fh)
            has_tg = "token-guard" in hd
            checks.append(("hooks.json valid & token-guard registered", has_tg, "ok" if has_tg else "missing token-guard key"))
            if has_tg:
                hook_cmds = _extract_hook_commands(hd)
                has_pre_inv = any(ev == "PreInvocation" for ev, _ in hook_cmds)
                has_pre_tool = any(ev == "PreToolUse" for ev, _ in hook_cmds)
                checks.append((
                    "hooks.json PreInvocation & PreToolUse entries",
                    has_pre_inv and has_pre_tool,
                    "ok" if (has_pre_inv and has_pre_tool) else f"PreInvocation={has_pre_inv}, PreToolUse={has_pre_tool}",
                ))
                bad_runners: list[str] = []
                bad_scripts: list[str] = []
                ok_runners: list[str] = []
                for ev, cmd in hook_cmds:
                    toks = _split_cmd_tokens(cmd)
                    py_exe = toks[0] if toks else ""
                    script_p = _extract_script_arg(toks)
                    if not _runner_exists(py_exe):
                        bad_runners.append(f"{ev}: '{py_exe}'")
                    else:
                        ok_runners.append(py_exe)
                    if not script_p or not os.path.isfile(script_p):
                        bad_scripts.append(f"{ev}: '{script_p or '(missing)'}'")
                py_ok = bool(hook_cmds) and not bad_runners
                checks.append((
                    "hooks.json Python runner resolves on PATH",
                    py_ok,
                    f"{ok_runners[0]} -> ok" if py_ok else f"not found: {', '.join(bad_runners) or 'no commands'} (re-run install.py)",
                ))
                script_ok = bool(hook_cmds) and not bad_scripts
                checks.append((
                    "hooks.json hook script paths exist",
                    script_ok,
                    f"{len(hook_cmds)} command(s) verified" if script_ok else f"missing script: {', '.join(bad_scripts) or 'no commands'}",
                ))
        except Exception as exc:
            checks.append(("hooks.json valid JSON", False, str(exc)))

    settings_p = os.path.join(g_root, "antigravity-cli", "settings.json")
    sl_ok = False
    sl_detail = "settings.json missing or statusLine not configured (optional if --no-statusline)"
    if os.path.isfile(settings_p):
        try:
            with open(settings_p, "r", encoding="utf-8") as fh:
                sdata = json.load(fh)
            sl_obj = sdata.get("statusLine") if isinstance(sdata, dict) else None
            if isinstance(sl_obj, dict) and str(sl_obj.get("command") or "").strip():
                sl_toks = _split_cmd_tokens(str(sl_obj["command"]))
                sl_py = sl_toks[0] if sl_toks else ""
                sl_script = _extract_script_arg(sl_toks)
                if "statusline.py" in str(sl_obj["command"]):
                    if _runner_exists(sl_py) and sl_script and os.path.isfile(sl_script):
                        sl_ok = True
                        sl_detail = f"wired -> {sl_script}"
                    else:
                        sl_detail = f"broken statusLine command (runner_ok={_runner_exists(sl_py)}, script='{sl_script}')"
                else:
                    sl_ok = True
                    sl_detail = f"custom statusLine configured ({sl_py})"
            else:
                sl_detail = "statusLine key not configured in antigravity-cli/settings.json"
        except Exception as exc:
            sl_detail = f"invalid settings.json: {exc}"
    checks.append(("statusLine wiring (antigravity-cli/settings.json)", sl_ok, sl_detail))

    agy_names = ("agy.exe", "agy.cmd", "agy.bat", "agy") if os.name == "nt" else ("agy", "agy.exe")
    agy_path = next(
        (os.path.join(g_root, "bin", n) for n in agy_names if os.path.isfile(os.path.join(g_root, "bin", n))),
        None,
    ) or next((shutil.which(n) for n in agy_names if shutil.which(n)), None)
    checks.append(("Antigravity CLI (agy)", bool(agy_path), "detected" if agy_path else "not found (optional for hooks)"))

    serena_names = ("serena.exe", "serena") if os.name == "nt" else ("serena", "serena.exe")
    serena_path = next(
        (
            cand
            for base in (os.path.expanduser("~/.local/bin"), os.path.join(g_root, "bin"))
            for n in serena_names
            for cand in (os.path.join(base, n),)
            if os.path.isfile(cand)
        ),
        None,
    ) or next((shutil.which(n) for n in serena_names if shutil.which(n)), None)
    checks.append(("Serena LSP MCP binary", bool(serena_path), "detected" if serena_path else "not installed (optional)"))

    serena_cfg = os.path.expanduser("~/.serena/serena_config.yml")
    checks.append(("Serena config (~/.serena/serena_config.yml)", os.path.isfile(serena_cfg), "present" if os.path.isfile(serena_cfg) else "not initialized"))

    fast_path = _find_atg_fast_bin()
    checks.append(("atg-fast Rust accelerator (optional)", bool(fast_path), fast_path if fast_path else "not installed (opt-in: install.py --experimental)"))

    tg_path = os.path.join(g_root, "bin", "token_guard.py")
    if os.path.isfile(tg_path):
        try:
            proc = subprocess.run(
                [sys.executable, tg_path],
                input=b"{}",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            ok = proc.returncode == 0 and proc.stdout.strip() == b"{}"
            checks.append(("token_guard.py fail-open smoke test", ok, f"rc={proc.returncode}"))
        except Exception as exc:
            checks.append(("token_guard.py fail-open smoke test", False, str(exc)))

        try:
            proc_pt = subprocess.run(
                [sys.executable, tg_path],
                input=b'{"hookEventName":"PreToolUse","toolCall":{"name":"read_file","args":{}}}',
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            pt_out = json.loads(proc_pt.stdout.decode("utf-8", errors="replace") or "{}")
            ok_pt = proc_pt.returncode == 0 and pt_out.get("decision") == "allow"
            checks.append(("token_guard.py PreToolUse fail-open smoke test", ok_pt, f"rc={proc_pt.returncode}"))
        except Exception as exc:
            checks.append(("token_guard.py PreToolUse fail-open smoke test", False, str(exc)))

    failed = 0
    passed = 0
    warnings = 0
    rows = []
    for label, ok, detail in checks:
        if ok:
            status = "PASS"
            passed += 1
        elif label.startswith(("Python", "File:", "hooks.json", "token_guard")):
            status = "FAIL"
            failed += 1
        else:
            status = "WARN"
            warnings += 1
        rows.append({"label": label, "status": status, "ok": ok, "detail": detail})

    tuning: list[str] = []
    if args.tune:
        try:
            import prefix_audit as pa
            tuning.extend(pa.audit_prefix(g_root=g_root).get("recommendations", []))
        except Exception:
            pass
        st_data = _load_json_dict(os.path.join(g_root, "cache", "token_guard_stats.json"))
        if int(st_data.get("reads_capped") or 0) >= 10 and int(st_data.get("inline_outlines_served") or 0) == 0:
            tuning.append("Set ATG_INLINE_OUTLINE_MIN_CTX=0 to serve inline symbol outlines even on turn-1 unbounded reads.")
        if int(st_data.get("idle_tips_emitted") or 0) >= 3:
            tuning.append("Run `atg watch --notify` in the background to get desktop alerts 45-60s before your 5m prompt cache expires.")
        if not serena_path:
            tuning.append("Install Serena LSP MCP and run `atg serena` for 15x-500x smaller symbol navigation.")
        if not tuning:
            tuning.append("Your setup is well-tuned; keep using `atg handoff` before long breaks.")
    if args.as_json:
        out_doc = {
            "version": ATG_VERSION,
            "healthy": failed == 0,
            "passed": passed,
            "warnings": warnings,
            "total": len(checks),
            "failures": failed,
            "checks": rows,
        }
        if args.tune: out_doc["tuning"] = tuning
        print(json.dumps(out_doc, indent=2))
        return 0 if failed == 0 else 1
    print("=== Antigravity Token Guard Doctor ===")
    for r in rows:
        print(f"  [{r['status']}] {r['label']} ({r['detail']})")
    print(f"\nDoctor summary: {passed}/{len(checks)} passed, {warnings} warning(s), {failed} failure(s).")
    if args.tune:
        print("\nPersonalized Tuning Recommendations:")
        for tip in tuning: print(f"  * {tip}")
    return 0 if failed == 0 else 1


def _load_json_dict(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _cmd_stats(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="atg stats", description="Show live Token Guard hook telemetry")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument("--reset", action="store_true", help="Reset accumulated hook telemetry counters")
    args = parser.parse_args(argv)

    g_root = _gemini_root()
    state_path = (
        os.environ.get("ATG_STATE")
        or os.environ.get("TOKEN_GUARD_STATE")
        or os.path.join(g_root, "cache", "token_guard_state.json")
    )
    cache_dir = os.path.dirname(os.path.abspath(state_path))
    stats_path = (
        os.environ.get("ATG_STATS")
        or os.environ.get("TOKEN_GUARD_STATS")
        or os.path.join(cache_dir, "token_guard_stats.json")
    )

    if args.reset:
        with FileLock(stats_path + ".lock"):
            atomic_write_json(stats_path, {})
        if os.path.isfile(state_path):
            with FileLock(state_path + ".lock"):
                legacy = _load_json_dict(state_path)
                if "__stats__" in legacy:
                    legacy["__stats__"] = {}
                    atomic_write_json(state_path, legacy)
        if args.as_json:
            print(json.dumps({"reset": True}))
        else:
            print("Token Guard telemetry counters reset.")
        return 0

    raw_stats = _load_json_dict(stats_path)
    legacy_state = _load_json_dict(state_path)
    if not raw_stats and isinstance(legacy_state.get("__stats__"), dict):
        raw_stats = legacy_state["__stats__"]

    tracked_convs = 0
    if os.path.isdir(cache_dir):
        try:
            tracked_convs = sum(
                1 for name in os.listdir(cache_dir)
                if name.startswith("conv_") and name.endswith(".json")
            )
        except OSError:
            tracked_convs = 0
    if tracked_convs == 0 and legacy_state:
        tracked_convs = sum(1 for k in legacy_state.keys() if k != "__stats__")

    lines_saved = int(raw_stats.get("lines_saved_est") or 0)
    bytes_saved = int(raw_stats.get("bytes_saved_est") or 0)
    est_tokens_saved = (lines_saved * 12) + (bytes_saved // 4)

    summary = {
        "version": ATG_VERSION,
        "tracked_conversations": tracked_convs,
        "reads_capped": int(raw_stats.get("reads_capped") or 0),
        "inline_outlines_served": int(raw_stats.get("inline_outlines_served") or 0),
        "dup_reads_blocked": int(raw_stats.get("dup_reads_blocked") or 0),
        "single_line_blocked": int(raw_stats.get("single_line_blocked") or 0),
        "noise_reads_blocked": int(raw_stats.get("noise_reads_blocked") or 0),
        "commands_bounded": int(raw_stats.get("commands_bounded") or 0),
        "spin_loops_caught": int(raw_stats.get("spin_loops_caught") or 0),
        "dup_searches_blocked": int(raw_stats.get("dup_searches_blocked") or 0),
        "board_capped": int(raw_stats.get("board_capped") or 0),
        "subagents_annotated": int(raw_stats.get("subagents_annotated") or 0),
        "prefix_edits_guarded": int(raw_stats.get("prefix_edits_guarded") or 0),
        "ui_tips_emitted": int(raw_stats.get("ui_tips_emitted") or 0),
        "cache_prewarns_emitted": int(raw_stats.get("cache_prewarns_emitted") or 0),
        "idle_tips_emitted": int(raw_stats.get("idle_tips_emitted") or 0),
        "model_warnings_emitted": int(raw_stats.get("model_warnings_emitted") or 0),
        "serena_hints_emitted": int(raw_stats.get("serena_hints_emitted") or 0),
        "lines_saved_est": lines_saved,
        "bytes_saved_est": bytes_saved,
        "est_tokens_saved": est_tokens_saved,
        "updated_at": str(raw_stats.get("updated_at") or ""),
    }

    if args.as_json:
        print(json.dumps(summary, indent=2))
        return 0

    print(f"=== Antigravity Token Guard Live Telemetry (v{ATG_VERSION}) ===")
    print(f"  Tracked conversations : {summary['tracked_conversations']}")
    print(f"  Oversized reads capped: {summary['reads_capped']}")
    print(f"  Inline outlines served: {summary['inline_outlines_served']}")
    print(f"  Duplicate reads caught: {summary['dup_reads_blocked']}")
    print(f"  Single-line spills    : {summary['single_line_blocked']}")
    print(f"  High-noise reads guard: {summary['noise_reads_blocked']}")
    print(f"  Noisy cmds auto-bound : {summary['commands_bounded']}")
    print(f"  Spin loops caught     : {summary['spin_loops_caught']}")
    print(f"  Duplicate searches    : {summary['dup_searches_blocked']}")
    print(f"  Board reads bounded   : {summary['board_capped']}")
    print(f"  Subagents annotated   : {summary['subagents_annotated']}")
    print(f"  Prefix edits guarded  : {summary['prefix_edits_guarded']}")
    print(
        f"  Alerts emitted        : {summary['ui_tips_emitted']} UI tips | "
        f"{summary['cache_prewarns_emitted']} TTL pre-warns | "
        f"{summary['idle_tips_emitted']} idle tips | {summary['model_warnings_emitted']} >=240k warnings"
    )
    print(f"  Estimated saved       : ~{summary['est_tokens_saved']:,d} tokens ({lines_saved:,d} lines, {bytes_saved:,d} spill bytes)")
    if summary["updated_at"]:
        print(f"  Last updated          : {summary['updated_at']}")
    return 0


def _cmd_config(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="atg config", description="Show effective Token Guard thresholds & env overrides")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    import token_guard as tg

    env_specs = [
        ("ATG_MAX_UNBOUNDED_LINES", ("ATG_MAX_UNBOUNDED_LINES", "TOKEN_GUARD_MAX_UNBOUNDED_LINES"), tg.MAX_UNBOUNDED_FILE_LINES, 250),
        ("ATG_UNBOUNDED_CAP_LINES", ("ATG_UNBOUNDED_CAP_LINES", "ATG_UNBOUNDED_MAX_LINES", "TOKEN_GUARD_UNBOUNDED_CAP_LINES"), tg.UNBOUNDED_CAP_LINES, 200),
        ("ATG_MAX_BOUNDED_SPAN", ("ATG_MAX_BOUNDED_SPAN", "ATG_EXPLICIT_MAX_LINES", "TOKEN_GUARD_MAX_BOUNDED_SPAN"), tg.MAX_BOUNDED_SPAN_LINES, 250),
        ("ATG_MAX_READ_BYTES", ("ATG_MAX_READ_BYTES", "TOKEN_GUARD_MAX_READ_BYTES"), tg.MAX_READ_BYTES, 16384),
        ("ATG_SINGLE_LINE_SPILL_BYTES", ("ATG_SINGLE_LINE_SPILL_BYTES", "TOKEN_GUARD_MAX_SINGLE_LINE_BYTES"), tg.MAX_SINGLE_LINE_BYTES, 20480),
        ("ATG_BOARD_DEFAULT_LIMIT", ("ATG_BOARD_DEFAULT_LIMIT", "TOKEN_GUARD_BOARD_LIMIT"), tg.READ_BOARD_DEFAULT_LIMIT, 25),
        ("ATG_DUP_WINDOW", ("ATG_DUP_WINDOW", "TOKEN_GUARD_DUP_WINDOW"), tg.DUP_READ_STEP_WINDOW, 15),
        ("ATG_IDLE_TOKENS", ("ATG_IDLE_TOKENS", "TOKEN_GUARD_IDLE_TOKENS"), tg.IDLE_CACHE_THRESHOLD_TOKENS, 80000),
        ("ATG_CACHE_WARM_WARN_SECONDS", ("ATG_CACHE_WARM_WARN_SECONDS", "TOKEN_GUARD_CACHE_WARM_WARN_SECONDS"), tg.IDLE_CACHE_PREWARN_SECONDS, 240),
        ("ATG_IDLE_GAP_SECONDS", ("ATG_IDLE_GAP_SECONDS", "TOKEN_GUARD_IDLE_TTL_SECONDS"), tg.IDLE_CACHE_TTL_SECONDS, 300),
        ("ATG_PREFIX_GUARD_CTX", ("ATG_PREFIX_GUARD_CTX", "TOKEN_GUARD_PREFIX_PROTECT_TOKENS"), tg.PREFIX_PROTECT_TOKENS, 80000),
        ("ATG_AUTO_WRAP_COMMANDS", ("ATG_AUTO_WRAP_COMMANDS", "TOKEN_GUARD_AUTO_WRAP_COMMANDS"), tg.AUTO_WRAP_COMMANDS, True),
        ("ATG_INLINE_OUTLINE", ("ATG_INLINE_OUTLINE", "TOKEN_GUARD_INLINE_OUTLINE"), tg.INLINE_OUTLINE_ENABLED, True),
        ("ATG_INLINE_OUTLINE_MIN_LINES", ("ATG_INLINE_OUTLINE_MIN_LINES",), tg.INLINE_OUTLINE_MIN_LINES, 350),
        ("ATG_INLINE_OUTLINE_MIN_CTX", ("ATG_INLINE_OUTLINE_MIN_CTX",), tg.INLINE_OUTLINE_MIN_CTX, 25000),
        ("ATG_ADAPTIVE_CAPS", ("ATG_ADAPTIVE_CAPS", "TOKEN_GUARD_ADAPTIVE_CAPS"), tg.ADAPTIVE_CAPS, True),
        ("ATG_SPIN_LOOP_LIMIT", ("ATG_SPIN_LOOP_LIMIT", "TOKEN_GUARD_SPIN_LOOP_LIMIT"), tg.SPIN_LOOP_LIMIT, 3),
    ]
    thresholds = {}
    for primary, aliases, val, default in env_specs:
        active = next((a for a in aliases if (os.environ.get(a) or "").strip() != ""), None)
        thresholds[primary] = {
            "value": val,
            "default": default,
            "aliases": list(aliases),
            "active_env": active,
            "overridden": active is not None,
        }
    payload = {
        "version": ATG_VERSION,
        "gemini_home": _gemini_root(),
        "cache_dir": tg.CACHE_DIR,
        "state_path": tg.STATE_PATH,
        "stats_path": tg.STATS_PATH,
        "soft_ui_thresholds": list(tg.SOFT_UI_THRESHOLDS),
        "model_thresholds": list(tg.MODEL_THRESHOLDS),
        "media_passthrough_extensions": len(tg.SKIP_MEDIA_BINARY_EXTS),
        "thresholds": thresholds,
    }

    if args.as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"=== Antigravity Token Guard Effective Config (v{ATG_VERSION}) ===")
    print(f"  GEMINI_HOME           : {payload['gemini_home']}")
    print(f"  Cache dir             : {payload['cache_dir']}")
    print(f"  Stats path            : {payload['stats_path']}")
    print(f"  Soft UI alerts        : {payload['soft_ui_thresholds']} (0 model tok)")
    print(f"  Model warnings        : {payload['model_thresholds']}")
    print(f"  Vision/binary bypass  : {payload['media_passthrough_extensions']} extensions")
    print("\nThresholds (override via ATG_* or legacy TOKEN_GUARD_* env vars):")
    for k, info in thresholds.items():
        tag = f" [env:{info['active_env']}]" if info["overridden"] else ""
        print(f"  {k:30s} = {info['value']}{tag}")
    return 0


def _print_help() -> None:
    print(
        f"Antigravity Token Guard v{ATG_VERSION} - Unified Zero-Quality-Loss Pipeline CLI\n\n"
        "Usage: python atg.py <command> [args...]\n\n"
        "Commands:\n"
        "  doctor        Verify hooks, files, binaries, Serena MCP, and fail-open health (--json, --tune)\n"
        "  stats         Show live hook telemetry & estimated tokens saved (--json, --reset)\n"
        "  config        Show effective thresholds, paths, and active env overrides (--json)\n"
        "  test          Run full regression, concurrency, Serena probe, and benchmark suite\n"
        "  report        Cross-surface daily token, cache-hit, cold-miss, cost & top-tool audit (--json, --csv, --cost)\n"
        "  outline       Fast [Lstart-Lend] symbol/structure outliner for large files & --git-diff\n"
        "  run           Lossless bounded command runner with ANSI-safe spill-to-file & error snippets\n"
        "  handoff       Generate a zero-LLM-token <=30-line HANDOFF.md for fresh-thread resume\n"
        "  audit-prefix  Audit static prefix bloat (GEMINI.md, rules, skills, MCP schemas) (--surface, --json)\n"
        "  profile       Save & switch lean MCP config profiles (list, save, use, show)\n"
        "  watch         Zero-token prompt-cache TTL watcher with optional desktop alerts (--notify)\n"
        "  compact       Silent idle conversation compactor (--dry-run, --status [--json])\n"
        "  serena        Tune ~/.serena/serena_config.yml for Level 2 operation (--dry-run, --check)\n"
        "  statusline    Antigravity CLI live statusLine formatter (stdin JSON, --compact)\n"
        "  guard         PreInvocation / PreToolUse hook entrypoint (reads JSON from stdin)\n"
        "  fast          Pass-through to optional Rust acceleration engine (atg-fast mcp|snapshot|search|outline|checks)\n"
        "  version       Print version information\n"
    )


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        _print_help()
        return 0

    cmd = sys.argv[1].lower()
    if cmd in ("version", "-v", "--version"):
        print(f"Antigravity Token Guard v{ATG_VERSION}")
        return 0

    if cmd == "doctor":
        return _cmd_doctor(sys.argv[2:])

    if cmd == "stats":
        return _cmd_stats(sys.argv[2:])

    if cmd == "config":
        return _cmd_config(sys.argv[2:])

    if cmd == "profile":
        import prefix_audit as pa
        return pa.cmd_profile(sys.argv[2:])

    if cmd == "fast":
        return _cmd_fast(sys.argv[2:])

    sub_argv = [f"atg {cmd}"] + sys.argv[2:]
    module_map = {
        "guard": "token_guard",
        "outline": "outline",
        "run": "run_bounded",
        "report": "token_report",
        "handoff": "handoff",
        "audit-prefix": "prefix_audit",
        "watch": "cache_watch",
        "compact": "idle_compact",
        "serena": "configure_serena",
        "statusline": "statusline",
        "test": "test_level2_suite",
    }

    mod_name = module_map.get(cmd)
    if not mod_name:
        print(f"Unknown command: {cmd}\n", file=sys.stderr)
        _print_help()
        return 2

    sys.argv = sub_argv
    if mod_name == "statusline":
        cli_dir = os.path.join(_gemini_root(), "antigravity-cli")
        if os.path.isdir(cli_dir) and cli_dir not in sys.path:
            sys.path.insert(0, cli_dir)
    mod = __import__(mod_name)
    return int(mod.main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
