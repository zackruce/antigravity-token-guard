"""Zero-LLM-token Cache-TTL Rescue Watcher (`atg watch`).

Monitors active Antigravity transcripts across App, IDE, CLI, and ACP with zero API calls.
Identifies active conversations >=80k context approaching the typical 5-minute prompt-cache
TTL (240s-300s idle) and optionally fires a subtle native OS desktop notification so GUI App
users can send their next prompt while cache is warm or run `/compact` before a cold miss.
"""

import argparse
from datetime import datetime, timezone
import glob
import json
import os
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import SURFACE_DIRS, env_int, gemini_root

DEFAULT_MIN_CTX = env_int("ATG_IDLE_TOKENS", "TOKEN_GUARD_IDLE_TOKENS", 80_000, min_val=1)
DEFAULT_WARN_SECS = env_int("ATG_CACHE_WARM_WARN_SECONDS", "TOKEN_GUARD_CACHE_WARM_WARN_SECONDS", 240, min_val=1)
DEFAULT_TTL_SECS = env_int("ATG_IDLE_GAP_SECONDS", "TOKEN_GUARD_IDLE_TTL_SECONDS", 300, min_val=1)


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _read_tail_ctx(path: str) -> tuple[int, str, str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - 262_144)
            fh.seek(start)
            chunk = fh.read(size - start).decode("utf-8", errors="replace")
        for line in reversed(chunk.splitlines()):
            line = line.strip()
            if not line or ("input_tokens" not in line and "cache_read_tokens" not in line):
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if isinstance(entry, dict) and ("input_tokens" in entry or "cache_read_tokens" in entry):
                in_t = int(entry.get("input_tokens") or 0)
                ca_t = int(entry.get("cache_read_tokens") or 0)
                return in_t + ca_t, str(entry.get("model") or ""), str(entry.get("created_at") or "")
    except Exception:
        pass
    return 0, "", ""


def _idle_secs(created_at: str, fallback_mtime: float) -> float:
    if created_at:
        try:
            dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
        except Exception:
            pass
    if fallback_mtime > 0:
        return max(0.0, time.time() - fallback_mtime)
    return 0.0


def scan_sessions(
    g_root: str | None = None,
    min_ctx: int = DEFAULT_MIN_CTX,
    warn_secs: int = DEFAULT_WARN_SECS,
    ttl_secs: int = DEFAULT_TTL_SECS,
    max_age_secs: int = 3600,
) -> list[dict]:
    root = g_root or gemini_root()
    cutoff = time.time() - max_age_secs
    results: list[dict] = []

    for surf in SURFACE_DIRS:
        brain = os.path.join(root, surf, "brain")
        if not os.path.isdir(brain):
            continue
        try:
            cids = os.listdir(brain)
        except OSError:
            continue
        for cid in cids:
            log_dir = os.path.join(brain, cid, ".system_generated", "logs")
            if not os.path.isdir(log_dir):
                continue
            cands = [
                os.path.join(log_dir, "transcript_full.jsonl"),
                os.path.join(log_dir, "transcript.jsonl"),
            ]
            for sub in ("transcript_full", "transcript"):
                chunks = sorted(
                    glob.glob(os.path.join(log_dir, "chunks", sub, "*.jsonl")),
                    key=_safe_mtime,
                    reverse=True,
                )
                if chunks:
                    cands.append(chunks[0])
            best_p = ""
            best_mt = 0.0
            for p in cands:
                if os.path.isfile(p):
                    mt = _safe_mtime(p)
                    if mt > best_mt:
                        best_mt = mt
                        best_p = p
            if not best_p or best_mt < cutoff:
                continue
            ctx, model, created_at = _read_tail_ctx(best_p)
            if ctx < min_ctx:
                continue
            idle = _idle_secs(created_at, best_mt)
            if idle >= ttl_secs:
                state = "cold"
                rem = 0
            elif idle >= warn_secs:
                state = "expiring"
                rem = max(1, int(ttl_secs - idle))
            else:
                state = "warm"
                rem = max(1, int(ttl_secs - idle))
            results.append({
                "conversation_id": cid,
                "surface": surf,
                "ctx_tokens": ctx,
                "model": model,
                "idle_seconds": round(idle, 1),
                "ttl_remaining_seconds": rem,
                "cache_state": state,
                "created_at": created_at,
            })

    results.sort(key=lambda r: (r["cache_state"] != "expiring", -r["ctx_tokens"], r["idle_seconds"]))
    return results


def send_desktop_notification(title: str, message: str) -> bool:
    """Best-effort native OS desktop notification (zero third-party deps)."""
    try:
        if os.name == "nt":
            safe_title = title.replace("'", "''")
            safe_msg = message.replace("'", "''")
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                "$n.Visible = $true; "
                f"$n.ShowBalloonTip(5000, '{safe_title}', '{safe_msg}', [System.Windows.Forms.ToolTipIcon]::Info); "
                "Start-Sleep -Milliseconds 300; $n.Dispose()"
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        if sys.platform == "darwin":
            safe_t = title.replace('"', '\\"')
            safe_m = message.replace('"', '\\"')
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_m}" with title "{safe_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        subprocess.Popen(
            ["notify-send", title, message],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="atg watch",
        description="Zero-token prompt-cache TTL watcher with optional desktop alerts",
    )
    parser.add_argument("--once", action="store_true", help="Scan once and exit")
    parser.add_argument("--notify", action="store_true", help="Send desktop alert for expiring >=80k sessions")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--min-ctx", type=int, default=DEFAULT_MIN_CTX, help="Minimum context tokens to watch")
    parser.add_argument("--warn-secs", type=int, default=DEFAULT_WARN_SECS, help="Warn threshold seconds (default: 240)")
    parser.add_argument("--ttl-secs", type=int, default=DEFAULT_TTL_SECS, help="Cache TTL seconds (default: 300)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output (implies --once)")
    args = parser.parse_args()

    notified: set[tuple[str, str]] = set()
    once = args.once or args.as_json

    while True:
        sessions = scan_sessions(
            min_ctx=max(1, args.min_ctx),
            warn_secs=max(1, args.warn_secs),
            ttl_secs=max(1, args.ttl_secs),
        )
        if args.notify:
            for s in sessions:
                key = (s["conversation_id"], s["created_at"])
                if s["cache_state"] == "expiring" and key not in notified:
                    notified.add(key)
                    k_tok = s["ctx_tokens"] // 1000
                    send_desktop_notification(
                        "Antigravity Cache Expiring",
                        f"~{k_tok}k ctx ({s['surface']}) expires in ~{s['ttl_remaining_seconds']}s. Send next turn or /compact.",
                    )

        if args.as_json:
            print(json.dumps({"sessions": sessions}, indent=2))
            return 0

        if not sessions:
            print(f"[atg watch] No active sessions >= {args.min_ctx // 1000}k tokens in the last hour.")
        else:
            print(f"{'Surface':16s} | {'Conv':12s} | {'Ctx':>6s} | {'Idle':>6s} | {'State':9s} | {'TTL Rem'}")
            print("-" * 74)
            for s in sessions:
                rem_txt = f"{s['ttl_remaining_seconds']}s" if s["ttl_remaining_seconds"] > 0 else "cold"
                print(
                    f"{s['surface']:16s} | {s['conversation_id'][:12]:12s} | "
                    f"{s['ctx_tokens']//1000:5d}k | {int(s['idle_seconds']):5d}s | "
                    f"{s['cache_state']:9s} | {rem_txt}"
                )

        if once:
            return 0
        try:
            time.sleep(max(5, args.interval))
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
