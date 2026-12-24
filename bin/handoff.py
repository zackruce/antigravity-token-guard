"""Zero-LLM-token deterministic HANDOFF.md generator (`atg handoff`).

Synthesizes a crisp <=30-line session handoff directly from local state without spending
a single model token:
  - Active conversation context size & cold-miss savings estimate
  - Last 3 user prompts from transcript tail
  - Active file anchors (`path:Lstart-Lend`) from Token Guard's per-conversation read cache
  - Current git branch, dirty files, and diff --stat (when inside a git repo)
  - Most recent non-zero `run_bounded.py` spill log (if within last 2 hours)
"""

import argparse
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import (
    SURFACE_DIRS,
    atomic_write_text,
    gemini_root,
    is_safe_conv_id,
    safe_brain_conv_dir,
    spill_log_dir,
)

SPILL_HEADER_RE = re.compile(r"exit=(-?\d+)")


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _find_latest_conversation(g_root: str, conv_id: str = "") -> tuple[str, str, str]:
    """Return (conv_id, surface, transcript_path) for the requested or most recent conversation."""
    if conv_id and not is_safe_conv_id(conv_id):
        return "", "", ""
    best: tuple[float, str, str, str] = (0.0, conv_id, "", "")
    for surf in SURFACE_DIRS:
        brain = os.path.join(g_root, surf, "brain")
        if not os.path.isdir(brain):
            continue
        cids = [conv_id] if conv_id else []
        if not cids:
            try:
                cids = os.listdir(brain)
            except OSError:
                continue
        for cid in cids:
            conv_dir = safe_brain_conv_dir(brain, cid)
            if not conv_dir:
                continue
            log_dir = os.path.join(conv_dir, ".system_generated", "logs")
            if not os.path.isdir(log_dir):
                continue
            candidates = [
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
                    candidates.append(chunks[0])
            for cand in candidates:
                if os.path.isfile(cand):
                    mt = _safe_mtime(cand)
                    if mt > best[0]:
                        best = (mt, cid, surf, cand)
    return best[1], best[2], best[3]


def _read_transcript_summary(transcript_path: str) -> dict:
    info = {
        "ctx_tokens": 0,
        "model": "",
        "created_at": "",
        "recent_prompts": [],
        "recent_tools": [],
    }
    if not transcript_path or not os.path.isfile(transcript_path):
        return info
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - 524_288)
            fh.seek(start)
            text = fh.read(size - start).decode("utf-8", errors="replace")
    except OSError:
        return info

    prompts: list[str] = []
    tools: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if "input_tokens" in obj or "cache_read_tokens" in obj:
            try:
                in_t = int(obj.get("input_tokens") or 0)
                ca_t = int(obj.get("cache_read_tokens") or 0)
                if in_t + ca_t > 0:
                    info["ctx_tokens"] = in_t + ca_t
                    info["model"] = str(obj.get("model") or info["model"])
                    info["created_at"] = str(obj.get("created_at") or info["created_at"])
            except (TypeError, ValueError):
                pass
        role = str(obj.get("role") or obj.get("type") or "").lower()
        if role in ("user", "user_input", "human"):
            content = obj.get("content") or obj.get("text") or obj.get("message") or ""
            if isinstance(content, list):
                content = " ".join(
                    str(p.get("text") or "") for p in content if isinstance(p, dict)
                )
            snippet = " ".join(str(content).split())
            if snippet and len(snippet) >= 4:
                prompts.append(snippet[:140])
        tcs = obj.get("tool_calls") or []
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("name"):
                    tools.append(str(tc["name"]))

    info["recent_prompts"] = prompts[-3:]
    seen_t: list[str] = []
    for t in reversed(tools):
        if t not in seen_t:
            seen_t.append(t)
        if len(seen_t) >= 5:
            break
    info["recent_tools"] = list(reversed(seen_t))
    return info


def _load_active_anchors(g_root: str, conv_id: str, workspace: str, max_anchors: int = 8) -> list[str]:
    if not conv_id:
        return []
    cache_dir = os.path.join(g_root, "cache")
    digest = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    conv_file = os.path.join(cache_dir, f"conv_{digest}.json")
    if not os.path.isfile(conv_file):
        return []
    try:
        with open(conv_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    seen = data.get("seen_reads") if isinstance(data, dict) else None
    if not isinstance(seen, dict):
        return []

    by_file: dict[str, list[tuple[int, int, int]]] = {}
    for key, meta in seen.items():
        if key.startswith(("noise:", "single_line:", "subwarn:", "outline:")):
            continue
        parts = key.rsplit("|", 2)
        if len(parts) != 3 or not isinstance(meta, dict):
            continue
        fpath, s_str, e_str = parts
        try:
            s_i, e_i = int(s_str), int(e_str)
            step = int(meta.get("step", 0))
        except ValueError:
            continue
        by_file.setdefault(fpath, []).append((step, s_i, e_i))

    ws_abs = os.path.abspath(workspace) if workspace else ""
    ranked: list[tuple[int, str]] = []
    for fpath, spans in by_file.items():
        latest_step = max(sp[0] for sp in spans)
        # Merge overlapping/adjacent spans
        sorted_sp = sorted((s, e) for _, s, e in spans)
        merged: list[list[int]] = []
        for s, e in sorted_sp:
            if merged and s <= merged[-1][1] + 5:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        disp = fpath
        if ws_abs:
            try:
                rel = os.path.relpath(fpath, ws_abs)
                if not rel.startswith(".."):
                    disp = rel.replace("\\", "/")
            except ValueError:
                pass
        span_str = ", ".join(f"L{s}-{e}" for s, e in merged[:3])
        ranked.append((latest_step, f"`{disp}` ({span_str})"))

    ranked.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in ranked[:max_anchors]]


def _collect_git_state(workspace: str) -> dict:
    out = {"is_git": False, "branch": "", "status": [], "diff_stat": ""}
    if not workspace or not os.path.isdir(workspace):
        return out
    try:
        br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if br.returncode != 0:
            return out
        out["is_git"] = True
        out["branch"] = br.stdout.decode("utf-8", errors="replace").strip()

        st = subprocess.run(
            ["git", "status", "--short"],
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if st.returncode == 0:
            lines = [ln.rstrip() for ln in st.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            out["status"] = lines[:8]

        ds = subprocess.run(
            ["git", "diff", "--shortstat"],
            cwd=workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        if ds.returncode == 0:
            out["diff_stat"] = ds.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    return out


def _find_recent_spill_log(max_age_secs: int = 7200) -> str:
    log_dir = spill_log_dir(create=False)
    if not log_dir or not os.path.isdir(log_dir):
        return ""
    cutoff = time.time() - max_age_secs
    try:
        cands = [
            os.path.join(log_dir, name)
            for name in os.listdir(log_dir)
            if name.startswith("cmd_") and name.endswith(".log")
        ]
    except OSError:
        return ""
    recent = [(mt, p) for p in cands if (mt := _safe_mtime(p)) >= cutoff]
    if not recent:
        return ""
    recent.sort(reverse=True)
    return recent[0][1]


def build_handoff(
    conv_id: str = "",
    workspace: str = "",
    g_root: str | None = None,
    max_lines: int = 30,
) -> dict:
    root = g_root or gemini_root()
    ws = os.path.abspath(workspace) if workspace else os.getcwd()
    cid, surface, tr_path = _find_latest_conversation(root, conv_id=conv_id)
    tr = _read_transcript_summary(tr_path)
    anchors = _load_active_anchors(root, cid, ws, max_anchors=8)
    git_info = _collect_git_state(ws)
    spill = _find_recent_spill_log()

    ctx_tok = tr["ctx_tokens"]
    md_lines: list[str] = [
        f"# Session Handoff ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
        "",
    ]

    meta_bits = []
    if cid:
        meta_bits.append(f"conv=`{cid[:12]}` ({surface or 'unknown'})")
    if ctx_tok:
        meta_bits.append(f"prev_ctx=~{ctx_tok // 1000}k tok")
    if tr["model"]:
        meta_bits.append(f"model=`{tr['model']}`")
    if git_info["is_git"]:
        diff_note = f" | {git_info['diff_stat']}" if git_info["diff_stat"] else ""
        meta_bits.append(f"git=`{git_info['branch']}`{diff_note}")
    if meta_bits:
        md_lines.append("- **State:** " + " · ".join(meta_bits))

    if tr["recent_prompts"]:
        md_lines.append("- **Recent Goal / Prompts:**")
        for p in tr["recent_prompts"]:
            md_lines.append(f"  - {p}")

    if git_info["status"]:
        shown = ", ".join(f"`{s}`" for s in git_info["status"][:6])
        md_lines.append(f"- **Modified Files:** {shown}")

    if anchors:
        md_lines.append("- **Active File Anchors (read exact spans, skip full scans):**")
        for a in anchors[:6]:
            md_lines.append(f"  - {a}")

    if spill:
        md_lines.append(f"- **Latest Command Spill Log:** `{spill}`")

    md_lines.append(
        "- **Resume Rule:** Continue directly from the active anchors above using surgical line ranges or `outline.py`; avoid re-reading unmodified files."
    )

    if max_lines > 0 and len(md_lines) > max_lines:
        md_lines = md_lines[: max_lines - 1] + ["... (trimmed to max-lines budget)"]

    markdown = "\n".join(md_lines) + "\n"
    est_tokens = max(1, len(markdown) // 4)
    cold_saved = max(0, ctx_tok - est_tokens)

    return {
        "conversation_id": cid,
        "surface": surface,
        "workspace": ws,
        "prev_ctx_tokens": ctx_tok,
        "handoff_est_tokens": est_tokens,
        "cold_miss_tokens_saved": cold_saved,
        "git": git_info,
        "anchors": anchors,
        "recent_prompts": tr["recent_prompts"],
        "recent_spill_log": spill,
        "markdown": markdown,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="atg handoff",
        description="Generate a zero-LLM-token <=30-line HANDOFF.md for fresh-thread resume",
    )
    parser.add_argument("--conv", default="", help="Specific conversation ID (defaults to most recent)")
    parser.add_argument("--workspace", default="", help="Workspace directory (defaults to cwd)")
    parser.add_argument("--out", default="", help="Optional path to write HANDOFF.md (never repo root by default)")
    parser.add_argument("--max-lines", type=int, default=30, help="Maximum lines in generated handoff (default: 30)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON payload")
    args = parser.parse_args()

    result = build_handoff(
        conv_id=args.conv,
        workspace=args.workspace,
        max_lines=max(5, args.max_lines),
    )

    if args.out:
        out_path = os.path.abspath(os.path.expanduser(args.out))
        atomic_write_text(out_path, result["markdown"])
        result["written_to"] = out_path

    if args.as_json:
        print(json.dumps(result, indent=2))
        return 0

    sys.stdout.write(result["markdown"])
    if args.out:
        print(
            f"\n[atg handoff] Wrote {result['written_to']} (~{result['handoff_est_tokens']} tok"
            + (
                f", saves ~{result['cold_miss_tokens_saved']:,d} tok vs cold rebuild)"
                if result["cold_miss_tokens_saved"] > 0
                else ")"
            ),
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
