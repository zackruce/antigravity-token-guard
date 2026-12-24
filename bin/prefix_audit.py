"""Static Prefix-Bloat & MCP Schema Auditor + Workspace MCP Profile Manager (`atg audit-prefix`, `atg profile`).

Helps cut the fixed per-turn token tax paid on every prompt and every cold cache miss:
  - `atg audit-prefix`: Measures byte/token overhead across GEMINI.md, AGENTS.md, rules,
    SKILL.md files, and configured MCP servers; detects volatile/cache-busting patterns.
  - `atg profile <list|save|use|show>`: Saves and switches lean MCP config profiles
    between sessions with automatic timestamped backups.
"""

import argparse
from datetime import datetime, timezone
import glob
import json
import os
import re
import shutil
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import SURFACE_DIRS, atomic_write_json, gemini_root

# Heuristic average schema tokens per MCP server when live introspection isn't running.
KNOWN_MCP_SCHEMA_EST = {
    "serena": 1160,  # REPL mode (2 tools)
    "atg-fast": 600,  # 3 compact Rust schemas (<=1280B each)
    "fxckmcp": 3200,
    "github": 6500,
    "playwright": 5500,
    "filesystem": 2400,
    "postgres": 1800,
    "sqlite": 1600,
    "memory": 1400,
    "fetch": 600,
}
DEFAULT_MCP_SCHEMA_EST = 2800
RULE_TRUNCATION_CAP_BYTES = 24_000

VOLATILE_PATTERNS = (
    (re.compile(r"\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}"), "embedded timestamp (risk of frequent edits breaking cache)"),
    (re.compile(r"(?i)\b(?:current\s+date|today\s+is|last\s+updated\s*:\s*20\d{2})"), "date-stamped line in static prefix"),
)


def _read_text_stats(path: str) -> dict | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    nbytes = len(text.encode("utf-8", errors="ignore"))
    lines = text.splitlines()
    est_tokens = max(1, (nbytes + 3) // 4) if nbytes else 0
    warnings: list[str] = []
    exceeds_rule_cap = nbytes > RULE_TRUNCATION_CAP_BYTES
    if exceeds_rule_cap:
        warnings.append(
            f"exceeds {RULE_TRUNCATION_CAP_BYTES:,d}B Antigravity rule truncation cap ({nbytes:,d}B)"
        )
    for pat, msg in VOLATILE_PATTERNS:
        if pat.search(text):
            warnings.append(msg)
    return {
        "path": path,
        "lines": len(lines),
        "bytes": nbytes,
        "est_tokens": est_tokens,
        "exceeds_rule_cap": exceeds_rule_cap,
        "warnings": warnings,
    }


def _collect_mcp_servers(mcp_path: str) -> list[dict]:
    if not os.path.isfile(mcp_path):
        return []
    try:
        with open(mcp_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    servers = data.get("mcpServers") or data.get("servers") or {}
    if not isinstance(servers, dict):
        return []
    out: list[dict] = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        disabled = bool(cfg.get("disabled") is True or cfg.get("enabled") is False)
        low = str(name).lower()
        est = DEFAULT_MCP_SCHEMA_EST
        for key, val in KNOWN_MCP_SCHEMA_EST.items():
            if key in low:
                est = val
                break
        out.append({
            "name": str(name),
            "source": mcp_path,
            "disabled": disabled,
            "est_schema_tokens": 0 if disabled else est,
        })
    return out


def _merge_session_mcp_servers(surface_servers: list[dict], workspace_servers: list[dict]) -> list[dict]:
    """Combine surface and workspace MCP servers for one session, deduplicating by name (workspace overrides)."""
    merged: dict[str, dict] = {}
    order: list[str] = []
    for srv in (*surface_servers, *workspace_servers):
        name = str(srv.get("name") or "")
        if not name:
            continue
        if name not in merged:
            order.append(name)
        merged[name] = srv
    return [merged[n] for n in order]


def audit_prefix(workspace: str = "", g_root: str | None = None, surface: str | None = None) -> dict:
    root = g_root or gemini_root()
    ws = os.path.abspath(workspace) if workspace else os.getcwd()

    files_to_check: list[tuple[str, str]] = [
        ("global_gemini_md", os.path.join(root, "GEMINI.md")),
        ("workspace_gemini_md", os.path.join(ws, "GEMINI.md")),
        ("workspace_agents_md", os.path.join(ws, "AGENTS.md")),
    ]

    rule_globs = [
        ("global_rule", os.path.join(root, "rules", "*.md")),
        ("workspace_rule", os.path.join(ws, ".gemini", "rules", "*.md")),
        ("workspace_rule", os.path.join(ws, ".agents", "rules", "*.md")),
        ("workspace_rule", os.path.join(ws, ".agent", "rules", "*.md")),
        ("global_skill", os.path.join(root, "skills", "**", "SKILL.md")),
    ]
    for kind, pattern in rule_globs:
        for matched in sorted(glob.glob(pattern, recursive=True)):
            files_to_check.append((kind, matched))

    seen_paths: set[str] = set()
    file_items: list[dict] = []
    for kind, path in files_to_check:
        norm = os.path.normcase(os.path.abspath(path))
        if norm in seen_paths:
            continue
        seen_paths.add(norm)
        st = _read_text_stats(path)
        if st is not None:
            st["kind"] = kind
            file_items.append(st)

    file_tokens = sum(it["est_tokens"] for it in file_items)
    rule_cap_violations = sum(1 for it in file_items if it.get("exceeds_rule_cap"))

    ws_mcp_paths = [
        os.path.join(ws, ".mcp.json"),
        os.path.join(ws, "mcp_config.json"),
    ]
    ws_seen: set[str] = set()
    workspace_mcp: list[dict] = []
    for mp in ws_mcp_paths:
        norm = os.path.normcase(os.path.abspath(mp))
        if norm in ws_seen:
            continue
        ws_seen.add(norm)
        workspace_mcp.extend(_collect_mcp_servers(mp))

    target_surfaces = (surface,) if surface else SURFACE_DIRS
    surfaces_breakdown: dict[str, dict] = {}
    for surf in target_surfaces:
        surf_path = os.path.join(root, surf, "mcp_config.json")
        surf_norm = os.path.normcase(os.path.abspath(surf_path))
        surf_raw = [] if surf_norm in ws_seen else _collect_mcp_servers(surf_path)
        session_srvs = _merge_session_mcp_servers(surf_raw, workspace_mcp)
        enabled_srvs = [m for m in session_srvs if not m["disabled"]]
        s_mcp_tokens = sum(m["est_schema_tokens"] for m in enabled_srvs)
        surfaces_breakdown[surf] = {
            "surface": surf,
            "mcp_config": surf_path if os.path.isfile(surf_path) else "",
            "mcp_servers": session_srvs,
            "enabled_mcp_count": len(enabled_srvs),
            "mcp_est_tokens": s_mcp_tokens,
            "total_prefix_est_tokens": file_tokens + s_mcp_tokens,
        }

    if surface:
        active_surface = surface
    else:
        active_surface = max(
            target_surfaces,
            key=lambda s: (
                surfaces_breakdown[s]["mcp_est_tokens"],
                surfaces_breakdown[s]["enabled_mcp_count"],
                len(surfaces_breakdown[s]["mcp_servers"]),
            ),
        )

    active_info = surfaces_breakdown[active_surface]
    mcp_servers = active_info["mcp_servers"]
    enabled_mcp = [m for m in mcp_servers if not m["disabled"]]
    mcp_tokens = active_info["mcp_est_tokens"]
    total_prefix_tokens = active_info["total_prefix_est_tokens"]

    recommendations: list[str] = []
    for it in file_items:
        if it.get("exceeds_rule_cap"):
            recommendations.append(
                f"Split or trim {os.path.basename(it['path'])} ({it['bytes']:,d}B > {RULE_TRUNCATION_CAP_BYTES:,d}B cap) so Antigravity does not silently truncate rule instructions."
            )
        elif it["kind"] in ("global_gemini_md", "workspace_gemini_md") and it["est_tokens"] > 800:
            recommendations.append(
                f"Trim {os.path.basename(it['path'])} ({it['est_tokens']:,d} est. tok > 800) to reduce per-turn prefix tax."
            )
        if it["warnings"]:
            recommendations.append(
                f"{os.path.basename(it['path'])}: {', '.join(it['warnings'])}."
            )
    if len(enabled_mcp) >= 4:
        recommendations.append(
            f"[{active_surface}] {len(enabled_mcp)} enabled MCP servers (~{mcp_tokens:,d} est. schema tok). Use `atg profile save/use minimal --surface {active_surface}` to disable unused servers per task."
        )
    if total_prefix_tokens >= 12_000:
        recommendations.append(
            f"[{active_surface}] Total estimated static prefix is ~{total_prefix_tokens:,d} tok paid on every cold miss; keeping prefix <8k saves ~{(total_prefix_tokens - 8000):,d} tok per cold miss."
        )
    if not recommendations:
        recommendations.append("Static prefix looks lean and cache-friendly.")

    return {
        "gemini_home": root,
        "workspace": ws,
        "surface": active_surface,
        "files": file_items,
        "mcp_servers": mcp_servers,
        "surfaces": surfaces_breakdown,
        "totals": {
            "file_count": len(file_items),
            "file_est_tokens": file_tokens,
            "rule_cap_violations": rule_cap_violations,
            "rule_cap_bytes": RULE_TRUNCATION_CAP_BYTES,
            "enabled_mcp_count": len(enabled_mcp),
            "mcp_est_tokens": mcp_tokens,
            "total_prefix_est_tokens": total_prefix_tokens,
        },
        "recommendations": recommendations,
    }


def cmd_audit_prefix(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="atg audit-prefix",
        description="Audit static prompt-prefix token overhead (GEMINI.md, rules, skills, MCP schemas)",
    )
    parser.add_argument("--workspace", default="", help="Workspace directory to inspect (default: cwd)")
    parser.add_argument(
        "--surface",
        default=None,
        choices=SURFACE_DIRS,
        help="Audit a specific Antigravity surface (default: highest-token surface)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args(argv)

    rep = audit_prefix(workspace=args.workspace, surface=args.surface)
    if args.as_json:
        print(json.dumps(rep, indent=2))
        return 0

    tot = rep["totals"]
    active_surf = rep.get("surface", "antigravity")
    print(f"=== Antigravity Prefix-Bloat & MCP Schema Audit (surface: {active_surf}) ===")
    print(f"  Static files ({tot['file_count']:2d})      : ~{tot['file_est_tokens']:,d} est. tokens")
    for it in rep["files"]:
        warn = f"  [WARN: {', '.join(it['warnings'])}]" if it["warnings"] else ""
        print(f"    - [{it['kind']:19s}] {it['path']} ({it['lines']}L, ~{it['est_tokens']:,d} tok){warn}")

    print(f"  Enabled MCPs ({tot['enabled_mcp_count']:2d})      : ~{tot['mcp_est_tokens']:,d} est. schema tokens ({active_surf})")
    for m in rep["mcp_servers"]:
        st = "disabled" if m["disabled"] else f"~{m['est_schema_tokens']:,d} tok"
        print(f"    - {m['name']:22s} {st:14s} ({m['source']})")

    multi_surfs = [
        (s_name, s_info)
        for s_name, s_info in (rep.get("surfaces") or {}).items()
        if s_info.get("enabled_mcp_count", 0) > 0
    ]
    if len(multi_surfs) > 1:
        print("  Per-surface MCP subtotals:")
        for s_name, s_info in multi_surfs:
            print(
                f"    - {s_name:16s}: {s_info['enabled_mcp_count']:2d} enabled (~{s_info['mcp_est_tokens']:,d} tok; total prefix ~{s_info['total_prefix_est_tokens']:,d} tok)"
            )

    print(f"\n  TOTAL STATIC PREFIX    : ~{tot['total_prefix_est_tokens']:,d} est. tokens / cold miss")
    print("\nRecommendations:")
    for rec in rep["recommendations"]:
        print(f"  * {rec}")
    return 0


def _profiles_dir(g_root: str) -> str:
    return os.path.join(g_root, "atg_profiles")


def _mcp_config_path(g_root: str, surface: str) -> str:
    return os.path.join(g_root, surface, "mcp_config.json")


def _safe_profile_name(name: str) -> bool:
    return bool(re.match(r"^[A-Za-z0-9_.-]{1,48}$", name))


_SECRET_KEY_RE = re.compile(
    r"(?i)(?:secret|token|key|password|passwd|auth|credential|cookie|bearer|private)"
)


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def _chmod_private(path: str) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _redact_secrets(obj, in_env: bool = False):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            k_str = str(k)
            if k_str.lower() == "env" and isinstance(v, dict):
                out[k] = _redact_secrets(v, in_env=True)
            elif in_env or _SECRET_KEY_RE.search(k_str):
                if isinstance(v, dict):
                    out[k] = _redact_secrets(v, in_env=True)
                elif isinstance(v, list):
                    out[k] = _redact_secrets(v, in_env=True)
                elif v is not None and v != "":
                    out[k] = "[REDACTED]"
                else:
                    out[k] = v
            else:
                out[k] = _redact_secrets(v, in_env=False)
        return out
    if isinstance(obj, list):
        return [_redact_secrets(item, in_env=in_env) for item in obj]
    if in_env and obj is not None and obj != "":
        return "[REDACTED]"
    return obj


def cmd_profile(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="atg profile",
        description="Manage lean MCP config profiles (list, save, use, show)",
    )
    parser.add_argument("action", choices=("list", "save", "use", "show"), help="Profile action")
    parser.add_argument("name", nargs="?", default="", help="Profile name (e.g. minimal, coding, review)")
    parser.add_argument(
        "--surface",
        default="antigravity",
        choices=SURFACE_DIRS,
        help="Target Antigravity surface directory (default: antigravity)",
    )
    parser.add_argument("--servers", default="", help="Comma-separated MCP server names to keep when saving a profile")
    parser.add_argument("--dry-run", action="store_true", help="Preview without modifying mcp_config.json")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    parser.add_argument(
        "--reveal-secrets",
        action="store_true",
        help="Show raw unredacted credentials in `show --json` output",
    )
    args = parser.parse_args(argv)

    g_root = gemini_root()
    pdir = _profiles_dir(g_root)
    mcp_p = _mcp_config_path(g_root, args.surface)

    if args.action == "list":
        _ensure_private_dir(pdir)
        names = sorted(
            os.path.splitext(n)[0]
            for n in os.listdir(pdir)
            if n.endswith(".json")
        )
        if args.as_json:
            print(json.dumps({"profiles_dir": pdir, "surface": args.surface, "profiles": names}, indent=2))
        else:
            print(f"Profiles in {pdir}: " + (", ".join(names) if names else "(none saved yet)"))
        return 0

    if not args.name or not _safe_profile_name(args.name):
        print("Error: valid profile name required ([A-Za-z0-9_.-], 1-48 chars).", file=sys.stderr)
        return 2

    prof_file = os.path.join(pdir, f"{args.name}.json")

    if args.action == "save":
        if not os.path.isfile(mcp_p):
            print(f"Error: source MCP config not found at {mcp_p}", file=sys.stderr)
            return 1
        with open(mcp_p, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if args.servers.strip() and isinstance(cfg, dict):
            wanted = {s.strip() for s in args.servers.split(",") if s.strip()}
            for key in ("mcpServers", "servers"):
                if isinstance(cfg.get(key), dict):
                    cfg[key] = {k: v for k, v in cfg[key].items() if k in wanted}
        if not args.dry_run:
            _ensure_private_dir(pdir)
            atomic_write_json(prof_file, cfg, indent=2, mode=0o600)
        payload = {"action": "save", "name": args.name, "source": mcp_p, "dest": prof_file, "dry_run": args.dry_run}
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"{'[dry-run] ' if args.dry_run else ''}Saved profile '{args.name}' -> {prof_file}")
        return 0

    if args.action == "show":
        if not os.path.isfile(prof_file):
            print(f"Error: profile '{args.name}' not found at {prof_file}", file=sys.stderr)
            return 1
        with open(prof_file, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if args.as_json:
            out_cfg = cfg if args.reveal_secrets else _redact_secrets(cfg)
            print(json.dumps(out_cfg, indent=2))
        else:
            servers = (cfg.get("mcpServers") or cfg.get("servers") or {}) if isinstance(cfg, dict) else {}
            print(f"Profile '{args.name}' ({len(servers)} servers): {', '.join(servers.keys()) or '(none)'}")
        return 0

    if args.action == "use":
        if not os.path.isfile(prof_file):
            print(f"Error: profile '{args.name}' not found at {prof_file}", file=sys.stderr)
            return 1
        with open(prof_file, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        backup_path = ""
        if not args.dry_run:
            os.makedirs(os.path.dirname(mcp_p), exist_ok=True)
            if os.path.isfile(mcp_p):
                ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                backup_path = f"{mcp_p}.bak.{ts}"
                shutil.copy2(mcp_p, backup_path)
                _chmod_private(backup_path)
            atomic_write_json(mcp_p, cfg, indent=2, mode=0o600)
        payload = {
            "action": "use",
            "name": args.name,
            "target": mcp_p,
            "backup": backup_path,
            "dry_run": args.dry_run,
        }
        if args.as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"{'[dry-run] ' if args.dry_run else ''}Activated profile '{args.name}' -> {mcp_p}"
                + (f" (backup: {backup_path})" if backup_path else "")
            )
            print("Note: switch profiles between sessions to avoid mid-thread prompt-cache invalidation.")
        return 0

    return 0


def main() -> int:
    return cmd_audit_prefix(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
