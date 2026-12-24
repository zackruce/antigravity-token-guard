"""Cross-platform installer & uninstaller for the Antigravity Token-Saving Pipeline (Windows, macOS, Linux).

Installs into `~/.gemini/` (or `$GEMINI_HOME`):
  - `GEMINI.md` (backs up existing file to `GEMINI.md.bak.<timestamp>` if different)
  - `bin/{_common,atg,token_guard,outline,run_bounded,token_report,handoff,prefix_audit,cache_watch,idle_compact,configure_serena,test_level2_suite}.py`
  - `antigravity-cli/statusline.py`
  - Merges `token-guard` into `config/hooks.json` with absolute interpreter + hook paths without clobbering user hooks
  - Optionally configures `antigravity-cli/settings.json` statusLine
  - Optionally tunes `~/.serena/serena_config.yml` (`--configure-serena`)
  - Optionally registers a silent background idle-compact schedule (`--schedule`)
  - Supports `--uninstall` to cleanly remove hooks, scripts, scheduled task, and restore `GEMINI.md.bak*`
"""

import argparse
from datetime import datetime, timezone
import glob
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
BIN_DIR_SRC = os.path.join(REPO_ROOT, "bin")
if BIN_DIR_SRC not in sys.path:
    sys.path.insert(0, BIN_DIR_SRC)

from _common import atomic_write_json

BIN_SCRIPTS = (
    "_common.py",
    "atg.py",
    "token_guard.py",
    "outline.py",
    "run_bounded.py",
    "token_report.py",
    "handoff.py",
    "prefix_audit.py",
    "cache_watch.py",
    "idle_compact.py",
    "configure_serena.py",
    "test_level2_suite.py",
)


def _backup_path(dst: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{dst}.bak.{ts}"


def _quote_cmd_path(path: str) -> str:
    if os.name == "nt":
        return f'"{path}"'
    return shlex.quote(path)


def _quoted_python_exe() -> str:
    return _quote_cmd_path(os.path.abspath(sys.executable))


def _is_token_guard_gemini_md(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read(4096)
    except OSError:
        return False
    markers = (
        "# Global Token-Preservation Rules",
        "Antigravity Token Guard",
        "token_guard.py",
        "outline.py",
        "run_bounded.py",
    )
    return any(m in content for m in markers)


def _statusline_backup_path(gemini_root: str) -> str:
    return os.path.join(gemini_root, "antigravity-cli", "settings.statusline.bak.orig.json")


def _copy_file(src: str, dst: str, backup: bool = False, preserve_orig: bool = False) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if backup and os.path.isfile(dst):
        try:
            if preserve_orig:
                orig_bak = f"{dst}.bak.orig"
                if not os.path.exists(orig_bak) and not _is_token_guard_gemini_md(dst):
                    shutil.copy2(dst, orig_bak)
            with open(src, "rb") as f_src, open(dst, "rb") as f_dst:
                if f_src.read() != f_dst.read():
                    shutil.copy2(dst, _backup_path(dst))
        except OSError:
            pass
    shutil.copy2(src, dst)


def _localize_hook_commands(hook_group: dict, gemini_root: str) -> dict:
    """Resolve hook commands to absolute Python executable and absolute token_guard.py path."""
    data = json.loads(json.dumps(hook_group))
    tg_abs = os.path.abspath(os.path.join(gemini_root, "bin", "token_guard.py"))
    resolved_cmd = f"{_quoted_python_exe()} {_quote_cmd_path(tg_abs)}"
    for entry in data.get("PreInvocation", []):
        if isinstance(entry, dict) and "token_guard.py" in str(entry.get("command") or ""):
            entry["command"] = resolved_cmd
    for group in data.get("PreToolUse", []):
        if not isinstance(group, dict):
            continue
        for entry in group.get("hooks", []):
            if isinstance(entry, dict) and "token_guard.py" in str(entry.get("command") or ""):
                entry["command"] = resolved_cmd
    return data


def _merge_hooks(hooks_src: str, hooks_dst: str, gemini_root: str) -> None:
    os.makedirs(os.path.dirname(hooks_dst), exist_ok=True)
    with open(hooks_src, "r", encoding="utf-8") as fh:
        new_hooks = json.load(fh)
    if os.path.isfile(hooks_dst):
        try:
            with open(hooks_dst, "r", encoding="utf-8") as fh:
                existing = json.load(fh)
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            shutil.copy2(hooks_dst, _backup_path(hooks_dst))
            existing = {}
    else:
        existing = {}
    existing["token-guard"] = _localize_hook_commands(new_hooks["token-guard"], gemini_root)
    atomic_write_json(hooks_dst, existing, indent=2)


def _configure_statusline(gemini_root: str) -> None:
    settings_path = os.path.join(gemini_root, "antigravity-cli", "settings.json")
    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    data = {}
    if os.path.isfile(settings_path):
        try:
            with open(settings_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            shutil.copy2(settings_path, _backup_path(settings_path))

    sl_bak = _statusline_backup_path(gemini_root)
    existing_sl = data.get("statusLine")
    if existing_sl is not None and not os.path.exists(sl_bak):
        is_tg_sl = (
            isinstance(existing_sl, dict)
            and "statusline.py" in str(existing_sl.get("command") or "")
        )
        if not is_tg_sl:
            try:
                atomic_write_json(sl_bak, existing_sl, indent=2)
            except OSError:
                pass

    sl_path = os.path.abspath(os.path.join(gemini_root, "antigravity-cli", "statusline.py"))
    cmd = f"{_quoted_python_exe()} {_quote_cmd_path(sl_path)}"

    data["statusLine"] = {
        "type": "command",
        "command": cmd,
        "enabled": True,
        "stack_with_default": True,
    }
    atomic_write_json(settings_path, data, indent=2)


def _install_schedule(gemini_root: str) -> None:
    script = os.path.abspath(os.path.join(gemini_root, "bin", "idle_compact.py"))
    if os.name == "nt":
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        runner = pyw if os.path.isfile(pyw) else sys.executable
        cmd = [
            "schtasks", "/Create", "/F",
            "/SC", "MINUTE", "/MO", "15",
            "/TN", "AntigravityIdleCompact",
            "/TR", f'"{runner}" "{script}"',
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        print(f"Windows Scheduled Task setup (rc={proc.returncode}): {out}")
    else:
        cron_line = f"*/15 * * * * {_quoted_python_exe()} {_quote_cmd_path(script)} >/dev/null 2>&1"
        print("Add this line to your crontab (`crontab -e`) for silent 15-minute idle compaction:")
        print(f"  {cron_line}")


def _fast_bin_is_stale(built_bin: str) -> bool:
    if not os.path.isfile(built_bin):
        return True
    try:
        bin_mtime = os.path.getmtime(built_bin)
    except OSError:
        return True
    crate_dir = os.path.join(REPO_ROOT, "crates", "atg-fast")
    watch_paths = [
        os.path.join(crate_dir, "Cargo.toml"),
        os.path.join(crate_dir, "Cargo.lock"),
    ]
    src_dir = os.path.join(crate_dir, "src")
    if os.path.isdir(src_dir):
        for root, _, files in os.walk(src_dir):
            for name in files:
                if name.endswith(".rs"):
                    watch_paths.append(os.path.join(root, name))
    for p in watch_paths:
        try:
            if os.path.isfile(p) and os.path.getmtime(p) > bin_mtime:
                return True
        except OSError:
            continue
    return False


def _install_experimental(target: str) -> None:
    """Build (if missing or stale) and install the opt-in Rust `atg-fast` binary and experimental Antigravity plugin."""
    bin_name = "atg-fast.exe" if os.name == "nt" else "atg-fast"
    crate_manifest = os.path.join(REPO_ROOT, "crates", "atg-fast", "Cargo.toml")
    built_bin = os.path.join(REPO_ROOT, "crates", "atg-fast", "target", "release", bin_name)

    needs_build = _fast_bin_is_stale(built_bin)
    if needs_build:
        cargo = shutil.which("cargo")
        if cargo and os.path.isfile(crate_manifest):
            reason = "missing" if not os.path.isfile(built_bin) else "source updated"
            print(f"Building experimental Rust engine (atg-fast --release; {reason})...")
            proc = subprocess.run([cargo, "build", "--release", "--manifest-path", crate_manifest])
            if proc.returncode != 0 or not os.path.isfile(built_bin):
                raise RuntimeError(f"cargo build failed with exit code {proc.returncode}")
        elif not os.path.isfile(built_bin):
            raise RuntimeError(
                "Experimental install requires Rust (`cargo`) and crates/atg-fast/Cargo.toml (or a prebuilt release binary)."
            )
        else:
            print(
                "Warning: crates/atg-fast sources are newer than prebuilt binary, "
                "but `cargo` is not on PATH; installing existing binary.",
                file=sys.stderr,
            )

    dst_bin = os.path.join(target, "bin", bin_name)
    _copy_file(built_bin, dst_bin)
    if os.name != "nt":
        try:
            os.chmod(dst_bin, 0o755)
        except OSError:
            pass

    plugin_src = os.path.join(REPO_ROOT, "experimental", "plugin")
    plugin_dst = os.path.join(target, "experimental", "atg-fast-plugin")
    if os.path.isdir(plugin_src):
        if os.path.isdir(plugin_dst):
            shutil.rmtree(plugin_dst)
        shutil.copytree(plugin_src, plugin_dst)

        # Localize plugin hooks.json & mcp_config.json to absolute installed binary path
        abs_bin = os.path.abspath(dst_bin)
        hooks_p = os.path.join(plugin_dst, "hooks.json")
        if os.path.isfile(hooks_p):
            with open(hooks_p, "r", encoding="utf-8") as fh:
                hdata = json.load(fh)
            for group in hdata.values():
                if isinstance(group, dict):
                    for entries in group.values():
                        if isinstance(entries, list):
                            for entry in entries:
                                if isinstance(entry, dict) and str(entry.get("command") or "").startswith("atg-fast "):
                                    suffix = str(entry["command"])[len("atg-fast "):]
                                    entry["command"] = f"{_quote_cmd_path(abs_bin)} {suffix}"
            atomic_write_json(hooks_p, hdata, indent=2)

        mcp_p = os.path.join(plugin_dst, "mcp_config.json")
        if os.path.isfile(mcp_p):
            with open(mcp_p, "r", encoding="utf-8") as fh:
                mdata = json.load(fh)
            servers = mdata.get("mcpServers") if isinstance(mdata, dict) else None
            if isinstance(servers, dict) and isinstance(servers.get("fast"), dict):
                servers["fast"]["command"] = abs_bin
            atomic_write_json(mcp_p, mdata, indent=2)

        print(f"Installed experimental Rust engine -> {dst_bin}")
        print(f"Staged localized Antigravity plugin -> {plugin_dst}")
        print(f'  Validate: agy plugin validate "{plugin_dst}" --strict')
        print(f'  Install : agy plugin install "{plugin_dst}"')


def _uninstall(gemini_root: str) -> int:
    print(f"Uninstalling Antigravity Token Guard from {gemini_root}...")
    removed = 0

    for script in BIN_SCRIPTS:
        p = os.path.join(gemini_root, "bin", script)
        if os.path.isfile(p):
            os.remove(p)
            removed += 1

    for fast_name in ("atg-fast.exe", "atg-fast"):
        fp = os.path.join(gemini_root, "bin", fast_name)
        if os.path.isfile(fp):
            os.remove(fp)
            removed += 1

    exp_plugin = os.path.join(gemini_root, "experimental", "atg-fast-plugin")
    if os.path.isdir(exp_plugin):
        shutil.rmtree(exp_plugin, ignore_errors=True)
        removed += 1

    sl_p = os.path.join(gemini_root, "antigravity-cli", "statusline.py")
    if os.path.isfile(sl_p):
        os.remove(sl_p)
        removed += 1

    hooks_p = os.path.join(gemini_root, "config", "hooks.json")
    if os.path.isfile(hooks_p):
        try:
            with open(hooks_p, "r", encoding="utf-8") as fh:
                existing = json.load(fh)
            if isinstance(existing, dict) and "token-guard" in existing:
                existing.pop("token-guard", None)
                atomic_write_json(hooks_p, existing, indent=2)
                print("Removed token-guard entry from config/hooks.json (other hooks preserved).")
        except Exception as exc:
            print(f"Warning: could not update {hooks_p}: {exc}", file=sys.stderr)

    settings_p = os.path.join(gemini_root, "antigravity-cli", "settings.json")
    sl_bak = _statusline_backup_path(gemini_root)
    if os.path.isfile(settings_p):
        try:
            with open(settings_p, "r", encoding="utf-8") as fh:
                sdata = json.load(fh)
            if (
                isinstance(sdata, dict)
                and isinstance(sdata.get("statusLine"), dict)
                and "statusline.py" in str(sdata["statusLine"].get("command") or "")
            ):
                if os.path.isfile(sl_bak):
                    try:
                        with open(sl_bak, "r", encoding="utf-8") as bfh:
                            sdata["statusLine"] = json.load(bfh)
                        atomic_write_json(settings_p, sdata, indent=2)
                        os.remove(sl_bak)
                        print("Restored previous statusLine in antigravity-cli/settings.json.")
                    except Exception:
                        sdata.pop("statusLine", None)
                        atomic_write_json(settings_p, sdata, indent=2)
                        print("Removed Token Guard statusLine from antigravity-cli/settings.json.")
                else:
                    sdata.pop("statusLine", None)
                    atomic_write_json(settings_p, sdata, indent=2)
                    print("Removed Token Guard statusLine from antigravity-cli/settings.json.")
        except Exception as exc:
            print(f"Warning: could not update {settings_p}: {exc}", file=sys.stderr)

    default_root = os.path.abspath(os.path.join(os.path.expanduser("~"), ".gemini"))
    if os.name == "nt" and os.path.normcase(os.path.abspath(gemini_root)) == os.path.normcase(default_root):
        try:
            proc = subprocess.run(
                ["schtasks", "/Delete", "/TN", "AntigravityIdleCompact", "/F"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            if proc.returncode == 0:
                print("Removed Windows Scheduled Task AntigravityIdleCompact.")
        except OSError:
            pass

    gem_md = os.path.join(gemini_root, "GEMINI.md")
    orig_bak = gem_md + ".bak.orig"
    if os.path.isfile(orig_bak):
        shutil.move(orig_bak, gem_md)
        print(f"Restored pre-install GEMINI.md from {os.path.basename(orig_bak)}.")
    else:
        bak_candidates = sorted(
            glob.glob(gem_md + ".bak*"),
            key=lambda p: os.path.getmtime(p),
        )
        non_tg_baks = [p for p in bak_candidates if not _is_token_guard_gemini_md(p)]
        if non_tg_baks:
            oldest_bak = non_tg_baks[0]
            shutil.move(oldest_bak, gem_md)
            print(f"Restored previous GEMINI.md from {os.path.basename(oldest_bak)}.")
        elif os.path.isfile(gem_md):
            os.remove(gem_md)
            removed += 1

    print(f"Uninstall complete ({removed} file(s) removed).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or uninstall the Antigravity Token-Saving Pipeline")
    parser.add_argument(
        "--target",
        default=os.environ.get("GEMINI_HOME") or os.path.join(os.path.expanduser("~"), ".gemini"),
        help="Target .gemini directory (default: ~/.gemini or $GEMINI_HOME)",
    )
    parser.add_argument("--uninstall", action="store_true", help="Cleanly remove Token Guard from --target")
    parser.add_argument("--no-statusline", action="store_true", help="Skip updating antigravity-cli/settings.json")
    parser.add_argument("--configure-serena", action="store_true", help="Also tune ~/.serena/serena_config.yml")
    parser.add_argument("--schedule", action="store_true", help="Register silent 15-minute idle compaction schedule")
    parser.add_argument("--experimental", action="store_true", help="Opt-in: build & install the Rust atg-fast binary and Antigravity plugin")
    parser.add_argument("--skip-tests", action="store_true", help="Skip running post-install doctor & verification suite")
    args = parser.parse_args()

    target = os.path.abspath(os.path.expanduser(args.target))
    if args.uninstall:
        return _uninstall(target)

    print(f"Installing Antigravity Token Guard into {target} ({platform.system()})...")

    _copy_file(
        os.path.join(REPO_ROOT, "GEMINI.md"),
        os.path.join(target, "GEMINI.md"),
        backup=True,
        preserve_orig=True,
    )
    for script in BIN_SCRIPTS:
        _copy_file(os.path.join(REPO_ROOT, "bin", script), os.path.join(target, "bin", script))
    _copy_file(
        os.path.join(REPO_ROOT, "bin", "statusline.py"),
        os.path.join(target, "antigravity-cli", "statusline.py"),
    )
    _merge_hooks(
        os.path.join(REPO_ROOT, "config", "hooks.json"),
        os.path.join(target, "config", "hooks.json"),
        target,
    )

    if not args.no_statusline:
        _configure_statusline(target)

    if args.configure_serena:
        cfg_script = os.path.join(target, "bin", "configure_serena.py")
        subprocess.run([sys.executable, cfg_script], check=False)

    if args.schedule:
        _install_schedule(target)

    if args.experimental:
        try:
            _install_experimental(target)
        except Exception as exc:
            print(f"Experimental install error: {exc}", file=sys.stderr)
            return 1

    print("Files installed and hooks merged cleanly.")

    if not args.skip_tests:
        atg = os.path.join(target, "bin", "atg.py")
        env = os.environ.copy()
        env["GEMINI_HOME"] = target
        cache_dir = os.path.join(target, "cache")
        env["TOKEN_GUARD_STATE"] = os.path.join(cache_dir, "token_guard_state.json")
        env["TOKEN_GUARD_STATS"] = os.path.join(cache_dir, "token_guard_stats.json")
        env["ATG_STATE"] = env["TOKEN_GUARD_STATE"]
        env["ATG_STATS"] = env["TOKEN_GUARD_STATS"]
        rc_doc = subprocess.run([sys.executable, atg, "doctor"], env=env).returncode
        rc_tst = subprocess.run([sys.executable, atg, "test"], env=env).returncode
        if rc_doc != 0 or rc_tst != 0:
            print("Post-install verification reported issues.", file=sys.stderr)
            return 1

    print("\nInstallation complete! Run `python ~/.gemini/bin/atg.py report` to audit token usage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
