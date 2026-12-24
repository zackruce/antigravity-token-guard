"""Antigravity CLI custom statusLine showing live context window, cache hit %, TTL cues, and quota status.

Supports both Antigravity's native nested JSON schema (`context_window.current_usage`, `quota`)
and flat shorthand keys (`context_tokens`, `cache_hit_pct`, `quota_pct`, `idle_seconds`) for easy testing/scripting.
Pass `--compact` for an ultra-short HUD format.
"""

import argparse
import hashlib
import json
import os
import sys


def _load_conv_state_for_hud(data: dict) -> dict:
    conv_id = str(
        data.get("conversation_id")
        or data.get("conversationId")
        or data.get("session_id")
        or ""
    ).strip()
    if not conv_id:
        return {}
    raw_home = (os.environ.get("GEMINI_HOME") or "").strip() or os.path.join(
        os.path.expanduser("~"), ".gemini"
    )
    g_root = os.path.abspath(os.path.expanduser(raw_home))
    state_path = (
        os.environ.get("ATG_STATE")
        or os.environ.get("TOKEN_GUARD_STATE")
        or os.path.join(g_root, "cache", "token_guard_state.json")
    )
    cache_dir = os.path.dirname(os.path.abspath(state_path))
    digest = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    conv_file = os.path.join(cache_dir, f"conv_{digest}.json")
    if not os.path.isfile(conv_file):
        return {}
    try:
        with open(conv_file, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _safe_int(val, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val, default: float | None = None) -> float | None:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _fmt_tokens(n: int) -> str:
    if n < 1000:
        return str(n)
    return f"{n // 1000}k"


def format_statusline(data: dict, compact: bool = False) -> str:
    parts: list[str] = []
    cw = data.get("context_window")
    if not isinstance(cw, dict):
        cw = {}
    used_pct = _safe_float(cw.get("used_percentage"))
    cur = cw.get("current_usage")
    if not isinstance(cur, dict):
        cur = {}

    in_tok = _safe_int(cur.get("input_tokens"), 0)
    cache_raw = cur.get("cache_read_input_tokens")
    if cache_raw is None:
        cache_raw = cur.get("cache_read_tokens")
    if cache_raw is None:
        cache_raw = cw.get("cache_read_tokens")
    cache_tok = _safe_int(cache_raw, 0)
    has_nested_usage = in_tok > 0 or (cache_raw is not None and _safe_int(cache_raw, -1) >= 0)

    ctx_now = in_tok + cache_tok
    if ctx_now == 0 and data.get("context_tokens") is not None:
        ctx_now = _safe_int(data.get("context_tokens"), 0)

    hit_pct: float | None = None
    if ctx_now > 0 and has_nested_usage:
        hit_pct = (cache_tok / ctx_now) * 100.0
    elif data.get("cache_hit_pct") is not None:
        hit_pct = _safe_float(data.get("cache_hit_pct"))

    if ctx_now > 0:
        tok_str = _fmt_tokens(ctx_now)
        if compact:
            parts.append(tok_str)
            if hit_pct is not None:
                parts.append(f"c{hit_pct:.0f}%")
        else:
            pct_str = f" ({used_pct:.0f}%)" if used_pct is not None else ""
            parts.append(f"ctx:{tok_str}{pct_str}")
            if hit_pct is not None:
                parts.append(f"cache:{hit_pct:.0f}%")
            if ctx_now >= 180_000:
                parts.append("cap:100L")
            elif ctx_now >= 120_000:
                parts.append("cap:150L")
    elif used_pct is not None:
        parts.append(f"{used_pct:.0f}%" if compact else f"ctx:{used_pct:.0f}%")

    if data.get("exceeds_200k_tokens") or ctx_now >= 200_000:
        parts.append("[/compact]" if compact else "[>200k: /compact]")
    elif ctx_now >= 160_000:
        parts.append("[/compact?]" if compact else "[>160k: /compact soon]")

    idle_s = _safe_float(data.get("idle_seconds"))
    if idle_s is not None and ctx_now >= 80_000:
        if idle_s >= 300:
            parts.append("[cold!]" if compact else f"[cache:cold ~{ctx_now // 1000}k]")
        elif idle_s >= 240:
            rem = max(1, int(300 - idle_s))
            parts.append(f"[ttl:{rem}s]" if compact else f"[cache:expiring {rem}s]")

    conv_state: dict | None = None
    raw_collapse = data.get("consecutive_cold_misses")
    raw_runway = data.get("est_turns_remaining")
    if raw_collapse is None or raw_runway is None:
        conv_state = _load_conv_state_for_hud(data)
        if raw_collapse is None:
            raw_collapse = conv_state.get("consecutive_cold_misses")
        if raw_runway is None:
            raw_runway = conv_state.get("est_turns_remaining")

    collapse_streak = _safe_int(raw_collapse, 0)
    if collapse_streak >= 2:
        parts.append(f"[collapse:{collapse_streak}x]")

    if raw_runway is not None and not isinstance(raw_runway, bool):
        est_turns = _safe_int(raw_runway, -1)
        if 0 <= est_turns <= 5:
            parts.append(f"~{est_turns}t")

    cost_obj = data.get("cost")
    cost_usd: float | None = None
    if isinstance(cost_obj, dict):
        cost_usd = _safe_float(cost_obj.get("total_cost_usd"))
    if cost_usd is None:
        cost_usd = _safe_float(data.get("cost_usd"))
    if cost_usd is not None and cost_usd >= 0:
        parts.append(f"${cost_usd:.2f}" if compact else f"cost:${cost_usd:.2f}")

    quota = data.get("quota")
    quota_pct: float | None = None
    if isinstance(quota, dict) and quota:
        fracs: list[float] = []
        for v in quota.values():
            if isinstance(v, dict):
                frac = _safe_float(v.get("remaining_fraction"))
                if frac is not None:
                    fracs.append(frac)
        if fracs:
            quota_pct = min(fracs) * 100.0
    elif data.get("quota_pct") is not None:
        quota_pct = _safe_float(data.get("quota_pct"))

    if quota_pct is not None:
        parts.append(f"q{quota_pct:.0f}%" if compact else f"quota:{quota_pct:.0f}%")

    return (" ".join(parts) if compact else " | ".join(parts)) if parts else ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity CLI live statusLine formatter")
    parser.add_argument("--compact", action="store_true", help="Emit ultra-short HUD format")
    args = parser.parse_args()

    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return 0
    except Exception:
        return 0

    out = format_statusline(data, compact=args.compact)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
