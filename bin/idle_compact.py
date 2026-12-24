"""Background idle conversation compactor using native `agy conversations compact`.

Features:
- Runs silently without popping up console windows and enforces a single-instance advisory lock
  so overlapping scheduled runs never pile up.
- Tracks per-conversation cooldowns (`--cooldown-hours 24`) when a giant/uncompactable thread
  times out or errors, then compacts remaining eligible conversations individually by ID so
  one stuck chat never blocks compacting healthy threads.
- Keeps native `--undo` backups intact, prunes stale precompact backups older than N days,
  and logs activity to `~/.gemini/logs/idle_compact.log`.
- Supports `--status` (with optional `--json`) to inspect backup footprint, active cooldowns,
  and recent log entries without compacting.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import SURFACE_DIRS, atomic_write_json, gemini_root

GEMINI_ROOT = gemini_root()
LOG_PATH = os.path.join(GEMINI_ROOT, "logs", "idle_compact.log")
LOCK_PATH = os.path.join(GEMINI_ROOT, "cache", "idle_compact.lock")
STATE_PATH = os.path.join(GEMINI_ROOT, "cache", "idle_compact_state.json")
MAX_LOG_BYTES = 200_000

UUID_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")
NOOP_COMPACT_RE = re.compile(r"(?i)(?:skipped:\s*nothing\s+to\s+reclaim|\bcompacted\s+0\s+conversation\(s\))")
COMPACTED_ANY_RE = re.compile(r"(?i)\bcompacted\s+[1-9]\d*\s+conversation\(s\)")


def _summarize_output(out: str) -> str:
    """Keep both opening context and final verdict lines in compact single-line log entries."""
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines:
        return "(no output)"
    if len(lines) <= 4:
        return " | ".join(lines)
    return " | ".join([*lines[:2], "...", *lines[-2:]])


def _is_noop_compaction(out: str) -> bool:
    """Detect exit=0 runs where agy skipped compaction because nothing could be reclaimed."""
    return bool(out) and bool(NOOP_COMPACT_RE.search(out)) and not bool(COMPACTED_ANY_RE.search(out))


class _single_instance_lock:
    """Non-blocking cross-platform single-instance lock."""

    def __init__(self, path: str = LOCK_PATH) -> None:
        self._path = path
        self._fh = None
        self.acquired = False

    def __enter__(self):
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            self._fh = open(self._path, "a+b")
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except OSError:
            self.acquired = False
            if self._fh is not None:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is None:
            return
        try:
            if self.acquired:
                if os.name == "nt":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._fh.close()
        except Exception:
            pass
        self._fh = None
        self.acquired = False


def _load_cooldowns() -> dict[str, dict]:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        raw = data.get("cooldowns") if isinstance(data, dict) else {}
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_cooldowns(cooldowns: dict[str, dict]) -> None:
    atomic_write_json(STATE_PATH, {"cooldowns": cooldowns}, indent=2)


def _active_cooldowns(cooldowns: dict[str, dict], now: float | None = None) -> dict[str, dict]:
    ts = time.time() if now is None else now
    return {
        cid: info
        for cid, info in cooldowns.items()
        if isinstance(info, dict) and float(info.get("until") or 0) > ts
    }


def _parse_matched_ids(dry_run_output: str) -> list[str]:
    ids: list[str] = []
    for line in dry_run_output.splitlines():
        m = UUID_LINE_RE.match(line)
        if m:
            cid = m.group(1)
            if cid not in ids:
                ids.append(cid)
    return ids


def _find_agy_binary() -> str | None:
    bin_dir = os.path.join(GEMINI_ROOT, "bin")
    names = ("agy.exe", "agy.cmd", "agy.bat", "agy") if os.name == "nt" else ("agy", "agy.exe")
    for name in names:
        candidate = os.path.join(bin_dir, name)
        if os.path.isfile(candidate):
            return candidate
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _last_log_message() -> str:
    if not os.path.isfile(LOG_PATH):
        return ""
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as fh:
            last = ""
            for ln in fh:
                s = ln.strip()
                if s:
                    last = s
        if "] " in last:
            return last.split("] ", 1)[1]
        return last
    except OSError:
        return ""


def _append_log(msg: str, dedup_consecutive: bool = False) -> None:
    if dedup_consecutive and _last_log_message() == msg:
        return
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    try:
        if os.path.isfile(LOG_PATH) and os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            with open(LOG_PATH, "rb") as fh:
                fh.seek(-MAX_LOG_BYTES // 2, os.SEEK_END)
                tail = fh.read()
            nl = tail.find(b"\n")
            if nl != -1 and nl + 1 < len(tail):
                tail = tail[nl + 1 :]
            else:
                # Avoid splitting a multi-byte UTF-8 sequence if no newline was found
                idx = 0
                while idx < len(tail) and (tail[idx] & 0xC0) == 0x80:
                    idx += 1
                tail = tail[idx:]
            with open(LOG_PATH, "wb") as fh:
                fh.write(tail)
    except OSError:
        pass
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
        fh.write(f"[{ts}] {msg}\n")


def _inspect_backups(max_age_days: int = 7) -> dict:
    cutoff = datetime.now(timezone.utc).timestamp() - (max(0, max_age_days) * 86400)
    total_files = 0
    total_bytes = 0
    stale_files = 0
    stale_bytes = 0
    for surf in SURFACE_DIRS:
        backup_dir = os.path.join(GEMINI_ROOT, surf, "conversations_precompact")
        if not os.path.isdir(backup_dir):
            continue
        try:
            names = os.listdir(backup_dir)
        except OSError:
            continue
        for name in names:
            path = os.path.join(backup_dir, name)
            try:
                if not os.path.isfile(path):
                    continue
                st = os.stat(path)
            except OSError:
                continue
            total_files += 1
            total_bytes += st.st_size
            if max_age_days > 0 and st.st_mtime < cutoff:
                stale_files += 1
                stale_bytes += st.st_size
    return {
        "total_files": total_files,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "stale_files": stale_files,
        "stale_mb": round(stale_bytes / (1024 * 1024), 2),
        "prune_threshold_days": max_age_days,
    }


def _prune_stale_backups(max_age_days: int, dry_run: bool = False) -> tuple[int, int]:
    """Remove conversations_precompact backups older than max_age_days so re-compaction isn't blocked."""
    if max_age_days <= 0:
        return 0, 0
    cutoff = datetime.now(timezone.utc).timestamp() - (max_age_days * 86400)
    removed_files = 0
    reclaimed_bytes = 0
    for surf in SURFACE_DIRS:
        backup_dir = os.path.join(GEMINI_ROOT, surf, "conversations_precompact")
        if not os.path.isdir(backup_dir):
            continue
        try:
            names = os.listdir(backup_dir)
        except OSError:
            continue
        for name in names:
            path = os.path.join(backup_dir, name)
            try:
                if not os.path.isfile(path):
                    continue
                st = os.stat(path)
                if st.st_mtime < cutoff:
                    if not dry_run:
                        os.remove(path)
                    removed_files += 1
                    reclaimed_bytes += st.st_size
            except OSError:
                continue
    return removed_files, reclaimed_bytes


def _recent_log_lines(limit: int = 5) -> list[str]:
    if not os.path.isfile(LOG_PATH):
        return []
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        return lines[-limit:]
    except OSError:
        return []


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            except Exception:
                pass
            if proc.poll() is None:
                proc.kill()
        else:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
    except OSError:
        pass


def _run_agy(cmd: list[str], timeout_s: int) -> subprocess.CompletedProcess:
    kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        out, _ = proc.communicate(timeout=max(1, timeout_s))
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout=out, stderr=None)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Silent background Antigravity CLI conversation compactor "
            "(compacts antigravity-cli threads via `agy conversations compact`; "
            "GUI App chats use `/compact` when the UI tip fires)"
        )
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview conversations eligible for compaction")
    parser.add_argument("--status", action="store_true", help="Show backup footprint, cooldowns, and recent log without running")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output (with --status)")
    parser.add_argument("--timeout", type=int, default=300, help="Per-conversation subprocess timeout in seconds (default: 300)")
    parser.add_argument(
        "--cooldown-hours",
        type=float,
        default=24.0,
        help="Hours to skip a conversation after it fails or times out (default: 24, 0 to disable)",
    )
    parser.add_argument(
        "--prune-backups-days",
        type=int,
        default=7,
        help="Prune conversations_precompact backups older than N days (default: 7, 0 to disable)",
    )
    args = parser.parse_args()

    agy_bin = _find_agy_binary()
    if args.status:
        active_cd = _active_cooldowns(_load_cooldowns())
        info = {
            "agy_detected": bool(agy_bin),
            "backups": _inspect_backups(args.prune_backups_days),
            "cooldown_conversations": len(active_cd),
            "cooldown_ids": list(active_cd.keys()),
            "log_exists": os.path.isfile(LOG_PATH),
            "recent_logs": _recent_log_lines(5),
        }
        if args.as_json:
            print(json.dumps(info, indent=2))
            return 0
        b = info["backups"]
        print("=== Antigravity Idle Compactor Status ===")
        print(f"  agy CLI detected   : {'yes' if info['agy_detected'] else 'no'}")
        print(f"  Precompact backups : {b['total_files']} file(s) ({b['total_mb']:.2f} MB)")
        print(f"  Stale (>{b['prune_threshold_days']}d)       : {b['stale_files']} file(s) ({b['stale_mb']:.2f} MB)")
        print(f"  Active cooldowns   : {info['cooldown_conversations']} conversation(s)")
        if info["recent_logs"]:
            print("  Recent log entries :")
            for ln in info["recent_logs"]:
                print(f"    {ln}")
        else:
            print("  Recent log entries : (none)")
        return 0

    with _single_instance_lock() as lock:
        if not lock.acquired:
            msg = "SKIP: another idle_compact instance is already running"
            if args.dry_run:
                print(msg)
            else:
                _append_log(msg)
            return 0

        if not agy_bin:
            msg = f"ERROR: agy binary not found in {os.path.join(GEMINI_ROOT, 'bin')} or PATH"
            _append_log(msg)
            if args.dry_run:
                print(msg, file=sys.stderr)
            return 1

        pruned_n, pruned_bytes = _prune_stale_backups(args.prune_backups_days, dry_run=args.dry_run)
        if pruned_n > 0:
            note = (
                f"{'Would prune' if args.dry_run else 'Pruned'} {pruned_n} stale precompact backup(s) "
                f"({pruned_bytes / (1024 * 1024):.1f} MB, >{args.prune_backups_days}d old)"
            )
            if args.dry_run:
                print(note)
            else:
                _append_log(note)

        # Probe eligible conversations first so cooled-down giant chats never block other threads
        try:
            probe = _run_agy([agy_bin, "conversations", "compact", "--dry-run"], timeout_s=min(max(1, args.timeout), 120))
            probe_out = probe.stdout.decode("utf-8", errors="replace").strip()
        except Exception as exc:
            _append_log(f"EXCEPTION during dry-run probe: {exc}")
            if args.dry_run:
                print(f"EXCEPTION: {exc}", file=sys.stderr)
            return 1

        matched_ids = _parse_matched_ids(probe_out)
        cooldowns = _active_cooldowns(_load_cooldowns())
        eligible_ids = [cid for cid in matched_ids if cid not in cooldowns]
        skipped_cd = [cid for cid in matched_ids if cid in cooldowns]

        if args.dry_run:
            print(probe_out)
            if skipped_cd:
                print(f"\n[idle_compact] Skipping {len(skipped_cd)} conversation(s) in cooldown: {', '.join(skipped_cd)}")
            return probe.returncode

        if not matched_ids:
            if probe.returncode != 0:
                summary = _summarize_output(probe_out)
                _append_log(f"probe exit={probe.returncode} {summary}")
            return probe.returncode

        if not eligible_ids:
            _append_log(f"SKIP: {len(skipped_cd)} matched conversation(s) in cooldown", dedup_consecutive=True)
            return 0

        overall_rc = 0
        for cid in eligible_ids:
            try:
                proc = _run_agy([agy_bin, "conversations", "compact", "--yes", cid], timeout_s=args.timeout)
                out = proc.stdout.decode("utf-8", errors="replace").strip()
                summary = _summarize_output(out)
                noop_skip = proc.returncode == 0 and _is_noop_compaction(out)
                if proc.returncode != 0:
                    overall_rc = proc.returncode
                    if args.cooldown_hours > 0:
                        cooldowns[cid] = {
                            "until": time.time() + (args.cooldown_hours * 3600.0),
                            "reason": f"exit={proc.returncode}",
                        }
                        _save_cooldowns(cooldowns)
                elif noop_skip and args.cooldown_hours > 0:
                    cooldowns[cid] = {
                        "until": time.time() + (args.cooldown_hours * 3600.0),
                        "reason": "noop:nothing-to-reclaim",
                    }
                    _save_cooldowns(cooldowns)
                    summary = f"{summary} (cooldown {args.cooldown_hours:.0f}h)"
                if out or proc.returncode != 0:
                    _append_log(f"id={cid[:8]} exit={proc.returncode} {summary}")
            except subprocess.TimeoutExpired:
                overall_rc = 1
                if args.cooldown_hours > 0:
                    cooldowns[cid] = {
                        "until": time.time() + (args.cooldown_hours * 3600.0),
                        "reason": f"timeout>{args.timeout}s",
                    }
                    _save_cooldowns(cooldowns)
                _append_log(f"id={cid[:8]} TIMEOUT after {args.timeout}s (cooldown {args.cooldown_hours:.0f}h)")
            except Exception as exc:
                overall_rc = 1
                _append_log(f"id={cid[:8]} EXCEPTION: {exc}")
        return overall_rc


if __name__ == "__main__":
    raise SystemExit(main())
