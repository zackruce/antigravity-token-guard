"""Fast cross-surface daily token, cache-hit, cold-miss, high-context, and top-tool audit report.

Covers all Antigravity surfaces (App, IDE, CLI, ACP) and supports monolithic
`transcript_full.jsonl`, `transcript.jsonl`, and rotated `chunks/transcript_full/*.jsonl`
or `chunks/transcript/*.jsonl` logs.
"""

import argparse
from collections import Counter, defaultdict, deque
import csv
from datetime import datetime, timezone
import glob
import json
import os
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import gemini_root

GEMINI_ROOT = gemini_root()

SURFACES = (
    ("App", os.path.join(GEMINI_ROOT, "antigravity", "brain")),
    ("IDE", os.path.join(GEMINI_ROOT, "antigravity-ide", "brain")),
    ("CLI", os.path.join(GEMINI_ROOT, "antigravity-cli", "brain")),
    ("ACP", os.path.join(GEMINI_ROOT, "antigravity-acp", "brain")),
)

CSV_FIELDS = (
    "day",
    "surface",
    "convs",
    "steps",
    "avg_ctx",
    "uncached",
    "unc_per_step",
    "cached",
    "hit_pct",
    "cold_miss",
    "cold_tokens",
    "hi160_pct",
    "output",
    "top_tool",
)


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _day_from_mtime(path: str) -> str:
    ts = _safe_mtime(path)
    if ts <= 0:
        return "unknown"
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return "unknown"


def _parse_iso_ts(raw) -> float | None:
    if not isinstance(raw, str) or len(raw) < 19:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _classify_cold_miss(
    *,
    prev_ts: float | None,
    cur_ts: float | None,
    prev_model: str,
    cur_model: str,
    prev_ctx: int,
    cur_ctx: int,
) -> str:
    if prev_model and cur_model and cur_model != prev_model:
        return "model_switch"
    if prev_ctx > 0 and cur_ctx < int(prev_ctx * 0.65):
        return "compaction_reset"
    if prev_ts is not None and cur_ts is not None:
        gap_s = cur_ts - prev_ts
        if gap_s >= 300.0:
            return "idle_gap_5m"
        if gap_s >= 60.0:
            return "active_slow_gap"
    return "first_turn_or_prefix_shift"


def _iter_conversation_transcripts(root: str, cutoff_mtime: float):
    """Yield (conversation_id, list_of_jsonl_paths) for each active conversation under brain root."""
    if not os.path.isdir(root):
        return
    try:
        cids = os.listdir(root)
    except OSError:
        return
    for cid in cids:
        log_dir = os.path.join(root, cid, ".system_generated", "logs")
        if not os.path.isdir(log_dir):
            continue
        full_p = os.path.join(log_dir, "transcript_full.jsonl")
        try:
            if os.path.isfile(full_p) and os.path.getsize(full_p) > 0:
                if _safe_mtime(full_p) >= cutoff_mtime:
                    yield cid, [full_p]
                continue
        except OSError:
            pass

        chunks = sorted(
            glob.glob(os.path.join(log_dir, "chunks", "transcript_full", "*.jsonl")),
            key=lambda p: (_safe_mtime(p), p),
        )
        if not chunks:
            chunks = sorted(
                glob.glob(os.path.join(log_dir, "chunks", "transcript", "*.jsonl")),
                key=lambda p: (_safe_mtime(p), p),
            )
        if not chunks:
            std_p = os.path.join(log_dir, "transcript.jsonl")
            try:
                if os.path.isfile(std_p) and os.path.getsize(std_p) > 0:
                    chunks = [std_p]
            except OSError:
                pass
        if not chunks:
            continue
        newest_mtime = max((_safe_mtime(p) for p in chunks), default=0.0)
        if newest_mtime >= cutoff_mtime:
            yield cid, chunks


def collect(
    days: int = 14,
    as_json: bool = False,
    as_csv: bool = False,
    surface_filter: str = "",
    by_tool: bool = False,
    top_tools: int = 10,
    show_cost: bool = False,
    weights: tuple[float, float, float] = (1.0, 0.1, 4.0),
) -> None:
    days = max(1, days)
    cutoff_mtime = time.time() - (days + 2) * 86400
    by_day_surface = defaultdict(
        lambda: {
            "convs": set(),
            "steps": 0,
            "in": 0,
            "cache": 0,
            "out": 0,
            "cold_miss": 0,
            "cold_tokens": 0,
            "hi160": 0,
            "tool_chars": Counter(),
        }
    )
    global_tool_chars: Counter = Counter()
    cold_causes: dict[str, dict[str, int]] = {
        "idle_gap_5m": {"count": 0, "tokens": 0},
        "active_slow_gap": {"count": 0, "tokens": 0},
        "model_switch": {"count": 0, "tokens": 0},
        "compaction_reset": {"count": 0, "tokens": 0},
        "first_turn_or_prefix_shift": {"count": 0, "tokens": 0},
    }
    collapse_runs = 0
    collapse_max_streak = 0
    collapse_steps = 0
    collapse_tokens = 0
    day_cold_events: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    day_collapse_meta: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)

    active_surfaces = [
        (s, r) for s, r in SURFACES
        if not surface_filter or s.lower() == surface_filter.lower()
    ]

    for surface, root in active_surfaces:
        for cid, paths in _iter_conversation_transcripts(root, cutoff_mtime):
            last_tool = ""
            pending_by_id: dict[str, str] = {}
            pending_fifo: deque[str] = deque()
            last_day = _day_from_mtime(paths[0]) if paths else "unknown"
            prev_ts: float | None = None
            prev_model = ""
            prev_ctx = 0
            streak_len = 0
            streak_tokens = 0
            streak_day = last_day

            def _resolve_tool_name(call_id: str = "") -> str:
                if call_id and call_id in pending_by_id:
                    tname = pending_by_id.pop(call_id)
                    try:
                        pending_fifo.remove(tname)
                    except ValueError:
                        pass
                    return tname
                if pending_fifo:
                    tname = pending_fifo.popleft()
                    return tname
                return last_tool

            for path in paths:
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            has_tok = ('"input_tokens"' in line or '"cache_read_tokens"' in line)
                            has_tc = ('"tool_calls"' in line)
                            is_gen = ('"type":"GENERIC"' in line or '"type": "GENERIC"' in line)

                            if not (has_tok or has_tc or is_gen):
                                continue

                            has_call_id = ('"tool_call_id"' in line or '"call_id"' in line)
                            if is_gen and not has_tok and not has_tc and not has_call_id:
                                tool_name = _resolve_tool_name()
                                if tool_name and last_day != "unknown":
                                    sz = max(0, len(line) - 140)
                                    by_day_surface[(last_day, surface)]["tool_chars"][tool_name] += sz
                                continue

                            try:
                                d = json.loads(line)
                            except Exception:
                                continue
                            if not isinstance(d, dict):
                                continue

                            created_raw = d.get("created_at")
                            day = (str(created_raw)[:10] if isinstance(created_raw, str) and len(created_raw) >= 10 else last_day)
                            if day != "unknown":
                                last_day = day

                            tcs = d.get("tool_calls") or []
                            if tcs and isinstance(tcs, list):
                                for tc in tcs:
                                    if isinstance(tc, dict):
                                        tname = str(tc.get("name") or "")
                                        if tname:
                                            tc_id = str(tc.get("id") or tc.get("tool_call_id") or "")
                                            if tc_id:
                                                pending_by_id[tc_id] = tname
                                            pending_fifo.append(tname)
                                            last_tool = tname

                            if d.get("type") == "GENERIC":
                                res_cid = str(d.get("tool_call_id") or d.get("call_id") or "")
                                tool_name = _resolve_tool_name(res_cid)
                                if tool_name and day != "unknown":
                                    sz = len(str(d.get("content") or ""))
                                    by_day_surface[(day, surface)]["tool_chars"][tool_name] += sz

                            if not has_tok:
                                continue

                            try:
                                in_t = int(d.get("input_tokens") or 0)
                                ca_t = int(d.get("cache_read_tokens") or 0)
                                out_t = int(d.get("output_tokens") or 0)
                            except (TypeError, ValueError):
                                continue
                            ctx = in_t + ca_t
                            cur_ts = _parse_iso_ts(created_raw)
                            cur_model = str(d.get("model") or "")

                            b = by_day_surface[(day, surface)]
                            b["convs"].add(cid)
                            b["steps"] += 1
                            b["in"] += in_t
                            b["cache"] += ca_t
                            b["out"] += out_t
                            if ca_t == 0 and in_t > 30_000:
                                b["cold_miss"] += 1
                                b["cold_tokens"] += in_t
                                cause = _classify_cold_miss(
                                    prev_ts=prev_ts,
                                    cur_ts=cur_ts,
                                    prev_model=prev_model,
                                    cur_model=cur_model,
                                    prev_ctx=prev_ctx,
                                    cur_ctx=ctx,
                                )
                                day_cold_events[(day, surface)].append((cause, in_t))
                                streak_len += 1
                                streak_tokens += in_t
                                streak_day = day
                            else:
                                if streak_len >= 3:
                                    day_collapse_meta[(streak_day, surface)].append((streak_len, streak_tokens))
                                streak_len = 0
                                streak_tokens = 0
                            if ctx >= 160_000:
                                b["hi160"] += 1

                            if cur_ts is not None:
                                prev_ts = cur_ts
                            if cur_model:
                                prev_model = cur_model
                            prev_ctx = ctx
                except OSError:
                    continue
            if streak_len >= 3:
                day_collapse_meta[(streak_day, surface)].append((streak_len, streak_tokens))

    all_days = sorted({day for day, _ in by_day_surface.keys() if day != "unknown"}, reverse=True)[:days]
    kept_keys = {(day, surface) for day in all_days for surface, _ in active_surfaces}
    for key in kept_keys:
        bucket = by_day_surface.get(key)
        if bucket:
            global_tool_chars.update(bucket["tool_chars"])
        for cause, tok in day_cold_events.get(key, ()):
            cold_causes[cause]["count"] += 1
            cold_causes[cause]["tokens"] += tok
        for slen, stok in day_collapse_meta.get(key, ()):
            collapse_runs += 1
            collapse_max_streak = max(collapse_max_streak, slen)
            collapse_steps += slen
            collapse_tokens += stok

    rows = []
    for day in all_days:
        for surface, _ in active_surfaces:
            s = by_day_surface.get((day, surface))
            if not s or s["steps"] == 0:
                continue
            tot = s["in"] + s["cache"]
            rows.append({
                "day": day,
                "surface": surface,
                "convs": len(s["convs"]),
                "steps": s["steps"],
                "avg_ctx": round(tot / s["steps"]),
                "uncached": s["in"],
                "unc_per_step": round(s["in"] / s["steps"]),
                "cached": s["cache"],
                "hit_pct": round((s["cache"] / tot * 100.0) if tot else 0.0, 1),
                "cold_miss": s["cold_miss"],
                "cold_tokens": s["cold_tokens"],
                "hi160_pct": round(s["hi160"] / s["steps"] * 100.0, 1),
                "output": s["out"],
                "top_tool": s["tool_chars"].most_common(1)[0][0] if s["tool_chars"] else "-",
            })

    tot_steps = sum(r["steps"] for r in rows)
    tot_in = sum(r["uncached"] for r in rows)
    tot_ca = sum(r["cached"] for r in rows)
    tot_out = sum(r["output"] for r in rows)
    tot_cold = sum(r["cold_miss"] for r in rows)
    tot_cold_tok = sum(r["cold_tokens"] for r in rows)
    tot_hi_steps = sum(
        by_day_surface[(r["day"], r["surface"])]["hi160"] for r in rows
    )
    avg_cold_tok = round(tot_cold_tok / tot_cold) if tot_cold else 0
    cold_share_pct = round((tot_cold_tok / tot_in * 100.0), 1) if tot_in else 0.0
    lean_cold_target = 50_000
    est_lean_cold_tok = sum(
        min(avg_cold_tok, lean_cold_target) for _ in range(tot_cold)
    )
    est_cold_savings = max(0, tot_cold_tok - est_lean_cold_tok)

    w_in, w_ca, w_out = weights
    w_uncached = round(tot_in * w_in)
    w_cached = round(tot_ca * w_ca)
    w_output = round(tot_out * w_out)
    w_total = w_uncached + w_cached + w_output

    causes_payload = {
        cause: {
            "count": info["count"],
            "tokens": info["tokens"],
            "pct_of_cold_tokens": round((info["tokens"] / tot_cold_tok * 100.0), 1) if tot_cold_tok else 0.0,
        }
        for cause, info in cold_causes.items()
    }
    cache_miss_attribution = {
        "causes": causes_payload,
        "sustained_collapse_runs": {
            "runs": collapse_runs,
            "max_streak": collapse_max_streak,
            "steps": collapse_steps,
            "tokens": collapse_tokens,
        },
    }

    leaks: list[dict] = []
    if tot_cold > 0 and cold_share_pct >= 20.0:
        leaks.append({"kind": "cold_misses", "severity": "high" if cold_share_pct >= 40.0 else "medium", "detail": f"{tot_cold} cold misses = {cold_share_pct:.1f}% of uncached burn ({tot_cold_tok:,d} tok); use `atg watch --notify` or `atg handoff`."})
    if collapse_runs > 0:
        leaks.append({"kind": "sustained_cache_collapse", "severity": "high", "detail": f"{collapse_runs} sustained cache-collapse streak(s) (>=3 consecutive cold misses, max {collapse_max_streak}, {collapse_tokens:,d} tok); check mid-thread prefix edits or MCP drift."})
    if cold_causes["model_switch"]["count"] > 0:
        ms = cold_causes["model_switch"]
        leaks.append({"kind": "model_switch_misses", "severity": "medium", "detail": f"{ms['count']} cold miss(es) caused by mid-thread model switches ({ms['tokens']:,d} tok)."})
    if tot_steps > 0 and (tot_hi_steps / tot_steps * 100.0) >= 15.0:
        leaks.append({"kind": "high_context", "severity": "high", "detail": f"{tot_hi_steps/tot_steps*100:.1f}% of steps ran at >=160k ctx; compact earlier or enable adaptive caps."})
    for tool_name, chars in global_tool_chars.most_common(3):
        if chars >= 100_000:
            leaks.append({"kind": "heavy_tool", "severity": "medium", "detail": f"{tool_name} dumped ~{chars // 4:,d} est. tok across window."})

    if as_json:
        if by_tool or show_cost:
            tools_payload = [
                {
                    "tool": tool_name,
                    "chars": chars,
                    "est_tokens": chars // 4,
                }
                for tool_name, chars in global_tool_chars.most_common(max(1, top_tools))
            ]
            grand = tot_in + tot_ca
            print(
                json.dumps(
                    {
                        "days": rows,
                        "summary": {
                            "window_days": days,
                            "steps": tot_steps,
                            "avg_ctx": round(grand / tot_steps) if tot_steps else 0,
                            "uncached": tot_in,
                            "unc_per_step": round(tot_in / tot_steps) if tot_steps else 0,
                            "cached": tot_ca,
                            "hit_pct": round((tot_ca / grand * 100.0), 1) if grand else 0.0,
                            "cold_misses": tot_cold,
                            "cold_tokens": tot_cold_tok,
                            "hi160_pct": round((tot_hi_steps / tot_steps * 100.0), 1) if tot_steps else 0.0,
                        },
                        "cold_miss_impact": {
                            "cold_misses": tot_cold,
                            "cold_tokens": tot_cold_tok,
                            "avg_tokens_per_cold_miss": avg_cold_tok,
                            "pct_of_uncached_burn": cold_share_pct,
                            "est_savings_at_50k_ctx": est_cold_savings,
                        },
                        "cache_miss_attribution": cache_miss_attribution,
                        "weighted_burn": {"weights": {"uncached": w_in, "cached": w_ca, "output": w_out}, "uncached_weighted": w_uncached, "cached_weighted": w_cached, "output_weighted": w_output, "total_weighted": w_total},
                        "leaks": leaks,
                        "tools": tools_payload,
                    },
                    indent=2,
                )
            )
        else:
            print(json.dumps(rows, indent=2))
        return

    if as_csv:
        writer = csv.DictWriter(sys.stdout, fieldnames=CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow(r)
        return

    header = (
        f"{'Day':10s} | {'Surf':4s} | {'Conv':>4s} | {'Steps':>5s} | {'AvgCtx':>7s} | "
        f"{'Uncached':>10s} | {'Unc/St':>6s} | {'Hit%':>5s} | {'Cold':>4s} | {'>=160k':>6s} | {'TopTool':12s}"
    )
    print(header)
    print("-" * len(header))

    for day in all_days:
        for surface, _ in active_surfaces:
            s = by_day_surface.get((day, surface))
            if not s or s["steps"] == 0:
                continue
            tot = s["in"] + s["cache"]
            hit = (s["cache"] / tot * 100.0) if tot else 0.0
            avg_ctx_k = (tot / s["steps"]) / 1000.0
            unc_st = s["in"] // s["steps"]
            hi_pct = s["hi160"] / s["steps"] * 100.0
            top_t = s["tool_chars"].most_common(1)[0][0] if s["tool_chars"] else "-"
            print(
                f"{day:10s} | {surface:4s} | {len(s['convs']):4d} | {s['steps']:5d} | {avg_ctx_k:6.1f}k | "
                f"{s['in']:10,d} | {unc_st:6,d} | {hit:4.1f}% | {s['cold_miss']:4d} | {hi_pct:5.1f}% | {top_t[:12]:12s}"
            )

    if tot_steps:
        print("-" * len(header))
        grand = tot_in + tot_ca
        hit_total = (tot_ca / grand * 100.0) if grand else 0.0
        print(
            f"TOTAL ({days}d): steps={tot_steps:,d} | avg_ctx={(grand/tot_steps)/1000:.1f}k | "
            f"uncached={tot_in:,d} ({tot_in//tot_steps:,d}/step) | hit={hit_total:.1f}% | "
            f"cold_misses={tot_cold} ({tot_cold_tok:,d} tok) | >=160k={tot_hi_steps/tot_steps*100:.1f}%"
        )
        if tot_cold > 0:
            print(
                f"COLD-MISS IMPACT: {tot_cold} cold misses = {tot_cold_tok:,d} uncached tok "
                f"({cold_share_pct:.1f}% of uncached burn, avg {avg_cold_tok/1000:.1f}k/miss)"
                + (
                    f" -> keeping avg ctx <=50k saves ~{est_cold_savings:,d} cold-miss tok"
                    if est_cold_savings > 0
                    else " -> cold misses already lean (<=50k avg)"
                )
            )
    else:
        print("(No transcript token records found in the requested window)")

    if show_cost and tot_steps:
        pct_in = (w_uncached / w_total * 100.0) if w_total else 0.0
        pct_ca = (w_cached / w_total * 100.0) if w_total else 0.0
        pct_out = (w_output / w_total * 100.0) if w_total else 0.0
        print(f"WEIGHTED QUOTA BURN (w={w_in:g}/{w_ca:g}/{w_out:g}): total={w_total:,d} eq-tok | uncached={pct_in:.1f}% | cached={pct_ca:.1f}% | output={pct_out:.1f}%")
        if tot_cold > 0:
            print("CACHE-MISS CAUSE ATTRIBUTION:")
            for cause, info in sorted(causes_payload.items(), key=lambda kv: kv[1]["tokens"], reverse=True):
                if info["count"] > 0:
                    print(f"  {cause:28s} {info['count']:4d} misses | {info['tokens']:10,d} tok ({info['pct_of_cold_tokens']:5.1f}%)")
            if collapse_runs > 0:
                print(
                    f"  sustained_collapse_runs      {collapse_runs:4d} runs   | max_streak={collapse_max_streak}, "
                    f"{collapse_steps} steps ({collapse_tokens:,d} tok)"
                )
        if leaks:
            print("TOP LEAK DIAGNOSTICS:")
            for lk in leaks[:5]:
                print(f"  [{lk['severity'].upper():6s}] {lk['detail']}")

    if by_tool and global_tool_chars:
        print("\nTop Tool Payloads (est. tokens):")
        for tool_name, chars in global_tool_chars.most_common(max(1, top_tools)):
            print(f"  {tool_name:24s} {chars:12,d} chars (~{chars // 4:,d} tok)")


def _parse_weights(raw: str) -> tuple[float, float, float]:
    try:
        parts = [float(x.strip()) for x in raw.split(",")]
        if len(parts) == 3 and all(p >= 0 for p in parts):
            return parts[0], parts[1], parts[2]
    except ValueError:
        pass
    return 1.0, 0.1, 4.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity cross-surface token usage auditor")
    parser.add_argument("days", nargs="?", type=int, default=14)
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--csv", action="store_true", help="Emit RFC 4180 CSV output")
    parser.add_argument("--surface", default="", help="Filter by surface (App, IDE, CLI, ACP)")
    parser.add_argument("--by-tool", action="store_true", help="Show top tool payload breakdown")
    parser.add_argument("--top", type=int, default=10, help="Number of top tools to show with --by-tool (default: 10)")
    parser.add_argument("--cost", action="store_true", help="Show weighted quota-burn breakdown and top leak diagnostics")
    parser.add_argument("--weights", default="1.0,0.1,4.0", help="Weighted cost multipliers: uncached,cached,output (default: 1.0,0.1,4.0)")
    args = parser.parse_args()
    collect(
        args.days,
        as_json=args.json,
        as_csv=args.csv,
        surface_filter=args.surface,
        by_tool=args.by_tool,
        top_tools=args.top,
        show_cost=args.cost,
        weights=_parse_weights(args.weights),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
