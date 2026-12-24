"""Level 2 deterministic PreInvocation + PreToolUse token-saving & cache-protection hook for Antigravity (App, IDE, CLI, ACP).

Automatic behaviors (100% quality-preserving, zero vision/binary interference, fail-open):
1. PreInvocation:
   - Zero tokens added on normal turns (outputs {}).
   - Progressive tail scan (256 KB -> up to 2 MB) with chunked transcript fallback prevents tail-miss blind spots.
   - Auto-resets crossed thresholds & read/search caches whenever context shrinks < 70% (after /compact).
   - At 100k and 160k context tokens (once per cycle): UI-only user_markdown tip (systemMessage="", 0 model tokens).
   - At 240k and 360k context tokens (once per cycle): concise systemMessage + UI warning.
   - Cache TTL pre-warning (>=80k context and 4m-5m idle, once per idle gap): UI-only warning before 5m TTL expires.
   - Idle cold-cache alert (>=80k context and >=5m idle, once per idle gap): UI-only /compact tip with cold-miss cost estimate (0 model tokens).
   - Auto-enables read-only Serena LSP on fresh "file tools only / no commands" worker briefs.
2. PreToolUse:
   - invoke_subagent: appends concise-return reminder without changing model or effort.
   - read_file / view_file:
       * Skips media/binary/vision files completely (0 interference with Vision + LLM).
       * Guards high-noise lockfiles & minified bundles (package-lock.json, *.min.js, *.map, etc.) once (immediate retry allowed without double-deny).
       * Caps unbounded reads (>250 lines) to 200 lines, and caps oversized bounded spans (>250 lines) to 250 lines.
       * Byte-caps dense files (JSON/logs/minified) to ~16 KB per read (minimum 1 full line).
       * Guards giant single-line files (>20 KB on any inspected line, including line 2+) once with actionable guidance (immediate retry allowed).
       * Blocks accidental duplicate reads of unchanged exact, strictly contained, or contiguous-union slices within
         15 steps (allows immediate retry without disabling warnings for other sub-slices).
   - run_command:
       * Auto-wraps simple, unchained noisy build/test/search commands (cargo, pytest, npm/pnpm/yarn test/build,
         go test, dotnet, rg, grep, etc.) with lossless `run_bounded.py` so verbose logs don't bloat context
         or inflate future cold misses (opt-out via ATG_AUTO_WRAP_COMMANDS=0).
   - grep_search / find_by_name:
       * Blocks identical duplicate searches within 15 steps once (allows immediate retry).
   - read_board: defaults omitted `limit` to 25 (when `seqs` is also omitted) to stop 45 KB board dumps.
   - write_file / write_to_file / edit_file / replace_file_content / multi_replace_file_content:
       * Immediately invalidates cached read slices & search cache for the edited file (zero stale-cache false positives).
       * Asks before editing global/workspace prefix configs (`GEMINI.md`, `hooks.json`, `mcp_config.json`,
         `.mcp.json`, skills/rules) mid-thread on >=80k chats to prevent accidental 200k+ prompt-cache invalidation.
"""

import hashlib
import json
import os
import re
import shlex
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import (
    FileLock,
    SURFACE_DIRS,
    atomic_write_json,
    env_bool,
    env_int,
    gemini_root,
    is_safe_conv_id,
    safe_brain_conv_dir,
)


def _env_int_multi(names: tuple[str, ...], default: int, min_val: int = 1) -> int:
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            try:
                return max(min_val, int(raw.strip()))
            except ValueError:
                continue
    return default


SOFT_UI_THRESHOLDS = (100_000, 160_000)
MODEL_THRESHOLDS = (240_000, 360_000)
ALL_THRESHOLDS = SOFT_UI_THRESHOLDS + MODEL_THRESHOLDS

IDLE_CACHE_THRESHOLD_TOKENS = env_int("ATG_IDLE_TOKENS", "TOKEN_GUARD_IDLE_TOKENS", 80_000, min_val=1)
IDLE_CACHE_PREWARN_SECONDS = env_int("ATG_CACHE_WARM_WARN_SECONDS", "TOKEN_GUARD_CACHE_WARM_WARN_SECONDS", 240, min_val=0)
IDLE_CACHE_TTL_SECONDS = env_int("ATG_IDLE_GAP_SECONDS", "TOKEN_GUARD_IDLE_TTL_SECONDS", 300, min_val=1)

MAX_UNBOUNDED_FILE_LINES = env_int("ATG_MAX_UNBOUNDED_LINES", "TOKEN_GUARD_MAX_UNBOUNDED_LINES", 250, min_val=1)
UNBOUNDED_CAP_LINES = _env_int_multi(
    ("ATG_UNBOUNDED_CAP_LINES", "ATG_UNBOUNDED_MAX_LINES", "TOKEN_GUARD_UNBOUNDED_CAP_LINES"),
    200,
    min_val=1,
)
MAX_BOUNDED_SPAN_LINES = _env_int_multi(
    ("ATG_MAX_BOUNDED_SPAN", "ATG_EXPLICIT_MAX_LINES", "TOKEN_GUARD_MAX_BOUNDED_SPAN"),
    250,
    min_val=1,
)
MAX_READ_BYTES = env_int("ATG_MAX_READ_BYTES", "TOKEN_GUARD_MAX_READ_BYTES", 16_384, min_val=1)
MAX_SINGLE_LINE_BYTES = env_int("ATG_SINGLE_LINE_SPILL_BYTES", "TOKEN_GUARD_MAX_SINGLE_LINE_BYTES", 20_480, min_val=1)

READ_BOARD_DEFAULT_LIMIT = env_int("ATG_BOARD_DEFAULT_LIMIT", "TOKEN_GUARD_BOARD_LIMIT", 25, min_val=1)
PREFIX_PROTECT_TOKENS = env_int("ATG_PREFIX_GUARD_CTX", "TOKEN_GUARD_PREFIX_PROTECT_TOKENS", 80_000, min_val=1)
DUP_READ_STEP_WINDOW = env_int("ATG_DUP_WINDOW", "TOKEN_GUARD_DUP_WINDOW", 15, min_val=1)
AUTO_WRAP_COMMANDS = env_bool("ATG_AUTO_WRAP_COMMANDS", "TOKEN_GUARD_AUTO_WRAP_COMMANDS", True)
INLINE_OUTLINE_ENABLED = env_bool("ATG_INLINE_OUTLINE", "TOKEN_GUARD_INLINE_OUTLINE", True)
INLINE_OUTLINE_MIN_LINES = env_int("ATG_INLINE_OUTLINE_MIN_LINES", None, 350, min_val=50)
INLINE_OUTLINE_MIN_CTX = env_int("ATG_INLINE_OUTLINE_MIN_CTX", None, 25_000, min_val=0)
INLINE_OUTLINE_MAX_ITEMS = env_int("ATG_INLINE_OUTLINE_MAX_ITEMS", None, 35, min_val=5)
ADAPTIVE_CAPS = env_bool("ATG_ADAPTIVE_CAPS", "TOKEN_GUARD_ADAPTIVE_CAPS", True)
SPIN_LOOP_LIMIT = env_int("ATG_SPIN_LOOP_LIMIT", "TOKEN_GUARD_SPIN_LOOP_LIMIT", 3, min_val=0)

INLINE_OUTLINE_EXTS = frozenset({
    ".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".go",
    ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".java", ".kt",
    ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".sql",
    ".json", ".yml", ".yaml", ".toml", ".md",
})

MAX_TRACKED_READS = 40
MAX_TRACKED_SEARCHES = 30
MAX_CONV_FILES = 200
PRUNE_KEEP_CONVS = 100

INITIAL_TAIL_BYTES = 262_144
MAX_TAIL_BYTES = 2_097_152

STATS_KEY = "__stats__"

HIGH_NOISE_FILENAMES = frozenset({
    "package-lock.json",
    "cargo.lock",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
})
HIGH_NOISE_SUFFIXES = (".min.js", ".min.css", ".map")

SKIP_MEDIA_BINARY_EXTS = frozenset({
    # Images & Vision inputs (never touch - always full-resolution passthrough)
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff",
    ".avif", ".heic", ".heif", ".psd", ".ai", ".eps", ".raw", ".cr2", ".nef", ".dng",
    # Documents, Audio, Video
    ".pdf", ".mp4", ".mov", ".webm", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg",
    # 3D, Fonts, Archives, Executables, Databases, ML Weights
    ".glb", ".gltf", ".fbx", ".blend", ".obj", ".stl", ".woff", ".woff2", ".ttf", ".otf",
    ".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2", ".zst",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".wasm", ".bin", ".pdb",
    ".sqlite", ".sqlite3", ".db", ".pb", ".parquet", ".arrow",
    ".npy", ".npz", ".pt", ".pth", ".onnx", ".safetensors", ".gguf",
})

GEMINI_ROOT = os.path.normcase(gemini_root())
GEMINI_CONFIG_DIR = os.path.normcase(os.path.join(GEMINI_ROOT, "config"))
GEMINI_GLOBAL_MD = os.path.normcase(os.path.join(GEMINI_ROOT, "GEMINI.md"))
GEMINI_SKILLS_DIR = os.path.normcase(os.path.join(GEMINI_ROOT, "skills"))
RUN_BOUNDED_PATH = os.path.join(SCRIPT_DIR, "run_bounded.py")

PREFIX_BASENAMES = frozenset({
    "gemini.md",
    "hooks.json",
    "mcp_config.json",
    ".mcp.json",
})

# Simple, unchained shell-safe command character allowlists (supports balanced double-quoted args
# and Windows paths while strictly rejecting pipes, redirects, subshells, env expansions, or newlines).
_UNQUOTED_SAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:@=+,-"
)
_QUOTED_SAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:@=+,-*?|[ ](){}\\"
)
NOISY_CMD_RE = re.compile(
    r"^(?:"
    r"cargo\s+(?:check|test|build|clippy|nextest|bench)\b"
    r"|pytest\b"
    r"|python(?:3)?\s+-m\s+(?:pytest|unittest|mypy|ruff|flake8|pylint)\b"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:test|run\s+(?:test|build|lint|check|typecheck))\b"
    r"|go\s+(?:test|build|vet)\b"
    r"|dotnet\s+(?:build|test)\b"
    r"|(?:mvn|gradle|gradlew|\./gradlew)\s+(?:test|build|check|verify)\b"
    r"|make(?:\s+(?:test|check|build|all))?\b"
    r"|(?:rg|grep|git\s+grep)\s+"
    r"|git\s+(?:diff|show|log)\b"
    r"|(?:tsc|eslint|vitest|jest|ruff|mypy|flake8|pylint|ctest|ninja|msbuild|phpunit|rspec)\b"
    r")",
    re.IGNORECASE,
)

STATE_PATH = (
    os.environ.get("ATG_STATE")
    or os.environ.get("TOKEN_GUARD_STATE")
    or os.path.join(GEMINI_ROOT, "cache", "token_guard_state.json")
)
CACHE_DIR = os.path.dirname(os.path.abspath(STATE_PATH))
STATS_PATH = (
    os.environ.get("ATG_STATS")
    or os.environ.get("TOKEN_GUARD_STATS")
    or os.path.join(CACHE_DIR, "token_guard_stats.json")
)

CONCISE_SUBAGENT_NOTE = (
    "\n\n[Token-Save Rule]: Return only concise findings with exact file paths "
    "and line ranges; never dump raw file contents."
)


def _safe_mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _chunk_sort_key(path: str) -> tuple[float, str]:
    return _safe_mtime(path), path


def _resolve_transcript_candidates(transcript_path: str, conv_id: str = "") -> list[str]:
    """Return ordered existing transcript JSONL candidates, including chunked logs."""
    import glob

    candidates: list[str] = []
    if transcript_path:
        log_dir = os.path.dirname(transcript_path)
        candidates.append(os.path.join(log_dir, "transcript_full.jsonl"))
        candidates.append(transcript_path)
        for chunk_sub in ("transcript_full", "transcript"):
            chunk_glob = os.path.join(log_dir, "chunks", chunk_sub, "*.jsonl")
            chunks = sorted(glob.glob(chunk_glob), key=_chunk_sort_key, reverse=True)
            if chunks:
                candidates.append(chunks[0])
    elif conv_id and is_safe_conv_id(conv_id):
        for surf in SURFACE_DIRS:
            brain_dir = os.path.join(GEMINI_ROOT, surf, "brain")
            conv_dir = safe_brain_conv_dir(brain_dir, conv_id)
            if not conv_dir:
                continue
            log_dir = os.path.join(conv_dir, ".system_generated", "logs")
            if os.path.isdir(log_dir):
                surf_cands = [
                    os.path.join(log_dir, "transcript_full.jsonl"),
                    os.path.join(log_dir, "transcript.jsonl"),
                ]
                for chunk_sub in ("transcript_full", "transcript"):
                    chunks = sorted(
                        glob.glob(os.path.join(log_dir, "chunks", chunk_sub, "*.jsonl")),
                        key=_chunk_sort_key,
                        reverse=True,
                    )
                    if chunks:
                        surf_cands.append(chunks[0])
                found_in_surface = False
                for cp in surf_cands:
                    try:
                        if os.path.isfile(cp) and os.path.getsize(cp) > 0:
                            candidates.append(cp)
                            found_in_surface = True
                    except OSError:
                        continue
                if found_in_surface:
                    break

    seen: set[str] = set()
    existing: list[str] = []
    for p in candidates:
        if not p:
            continue
        norm = os.path.normcase(os.path.abspath(p))
        if norm in seen:
            continue
        seen.add(norm)
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                existing.append(p)
        except OSError:
            continue
    return existing


def _read_latest_turn_usage(transcript_path: str, conv_id: str = "") -> tuple[int, int, str, str]:
    """Return (input_tokens, cache_read_tokens, model, created_at) from the latest usage record."""
    targets = _resolve_transcript_candidates(transcript_path, conv_id=conv_id)
    for target in targets:
        try:
            with open(target, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                window = INITIAL_TAIL_BYTES
                while True:
                    start = max(0, size - window)
                    fh.seek(start)
                    chunk = fh.read(min(window, size - start)).decode("utf-8", errors="replace")
                    for line in reversed(chunk.splitlines()):
                        line = line.strip()
                        if not line or (
                            "input_tokens" not in line
                            and "cache_read_tokens" not in line
                            and "cache_read_input_tokens" not in line
                        ):
                            continue
                        try:
                            entry = json.loads(line)
                        except Exception:
                            continue
                        if isinstance(entry, dict) and (
                            "input_tokens" in entry
                            or "cache_read_tokens" in entry
                            or "cache_read_input_tokens" in entry
                        ):
                            try:
                                in_tok = int(entry.get("input_tokens") or 0)
                                cache_raw = entry.get("cache_read_tokens")
                                if cache_raw is None:
                                    cache_raw = entry.get("cache_read_input_tokens")
                                cache_tok = int(cache_raw or 0)
                            except (TypeError, ValueError):
                                continue
                            model = str(entry.get("model") or "")
                            created_at = str(entry.get("created_at") or "")
                            return in_tok, cache_tok, model, created_at
                    if start == 0 or window >= MAX_TAIL_BYTES:
                        break
                    window = min(window * 2, MAX_TAIL_BYTES)
        except OSError:
            continue
    return 0, 0, "", ""


def _read_latest_context_tokens(transcript_path: str, conv_id: str = "") -> tuple[int, str, str]:
    in_tok, cache_tok, model, created_at = _read_latest_turn_usage(transcript_path, conv_id=conv_id)
    return in_tok + cache_tok, model, created_at


LOCK_PATH = STATE_PATH + ".lock"
STATS_LOCK_PATH = STATS_PATH + ".lock"


class _state_lock(FileLock):
    def __init__(self, lock_path: str = LOCK_PATH, timeout_s: float = 0.25) -> None:
        super().__init__(lock_path=lock_path, timeout_s=timeout_s)


def _conv_path(conv_id: str) -> str:
    digest = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    return os.path.join(CACHE_DIR, f"conv_{digest}.json")


def _load_json_dict(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_atomic_write_json = atomic_write_json


def _prune_old_convs() -> None:
    try:
        conv_files = [
            os.path.join(CACHE_DIR, name)
            for name in os.listdir(CACHE_DIR)
            if name.startswith("conv_") and name.endswith(".json")
        ]
        if len(conv_files) < MAX_CONV_FILES:
            return
        conv_files.sort(key=_safe_mtime)
        for old_p in conv_files[:-PRUNE_KEEP_CONVS]:
            try:
                os.remove(old_p)
            except OSError:
                pass
    except OSError:
        pass


def _save_conv_state(conv_path: str, conv_state: dict) -> None:
    is_new = not os.path.exists(conv_path)
    _atomic_write_json(conv_path, conv_state)
    if is_new:
        _prune_old_convs()


def _record_stats(deltas: dict[str, int]) -> None:
    if not deltas:
        return
    from datetime import datetime, timezone

    with _state_lock(STATS_LOCK_PATH):
        stats = _load_json_dict(STATS_PATH)
        for key, delta in deltas.items():
            stats[key] = int(stats.get(key) or 0) + int(delta)
        stats["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _atomic_write_json(STATS_PATH, stats)


def _is_high_noise_file(path: str) -> bool:
    name = os.path.basename(path).lower()
    return name in HIGH_NOISE_FILENAMES or name.endswith(HIGH_NOISE_SUFFIXES)


def _resolve_tool_path(raw_path: str, payload: dict) -> str:
    """Resolve relative tool file paths against payload cwd/workspaceRoot when needed."""
    if not raw_path:
        return ""
    if os.path.isabs(raw_path) or os.path.exists(raw_path):
        return raw_path
    for base in (
        payload.get("cwd"),
        payload.get("workspaceRoot"),
        payload.get("workspace_root"),
        os.environ.get("PWD"),
    ):
        if isinstance(base, str) and base.strip():
            cand = os.path.join(base.strip(), raw_path)
            if os.path.exists(cand):
                return cand
    return raw_path


def _parse_conv_state(raw) -> dict:
    if isinstance(raw, dict):
        reads = raw.get("seen_reads")
        searches = raw.get("seen_searches")
        cmds = raw.get("recent_cmds")
        last_ctx = int(raw.get("last_ctx") or raw.get("last_context_tokens") or 0)
        raw_est = raw.get("est_turns_remaining")
        try:
            est_turns = int(raw_est) if raw_est is not None and not isinstance(raw_est, bool) else None
        except (TypeError, ValueError):
            est_turns = None
        try:
            ema_delta = float(raw.get("ema_delta_tok") or 0.0)
        except (TypeError, ValueError):
            ema_delta = 0.0
        return {
            "threshold": int(raw.get("threshold") or 0),
            "last_idle_ts": str(raw.get("last_idle_ts") or ""),
            "last_prewarn_ts": str(raw.get("last_prewarn_ts") or ""),
            "last_ctx": last_ctx,
            "last_context_tokens": last_ctx,
            "consecutive_cold_misses": max(0, int(raw.get("consecutive_cold_misses") or 0)),
            "ema_delta_tok": max(0.0, ema_delta),
            "delta_turns": max(0, int(raw.get("delta_turns") or 0)),
            "est_turns_remaining": est_turns,
            "handoff_tip_emitted": bool(raw.get("handoff_tip_emitted", False)),
            "last_usage_ts": str(raw.get("last_usage_ts") or ""),
            "seen_reads": reads if isinstance(reads, dict) else {},
            "seen_searches": searches if isinstance(searches, dict) else {},
            "recent_cmds": cmds if isinstance(cmds, list) else [],
            "serena_brief_hint": bool(raw.get("serena_brief_hint", False)),
        }
    base_threshold = 0
    try:
        base_threshold = int(raw or 0)
    except Exception:
        base_threshold = 0
    return {
        "threshold": base_threshold,
        "last_idle_ts": "",
        "last_prewarn_ts": "",
        "last_ctx": 0,
        "last_context_tokens": 0,
        "consecutive_cold_misses": 0,
        "ema_delta_tok": 0.0,
        "delta_turns": 0,
        "est_turns_remaining": None,
        "handoff_tip_emitted": False,
        "last_usage_ts": "",
        "seen_reads": {},
        "seen_searches": {},
        "recent_cmds": [],
        "serena_brief_hint": False,
    }


def _idle_seconds(created_at: str) -> float:
    if not created_at:
        return 0.0
    from datetime import datetime, timezone

    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return 0.0


def _format_duration(seconds: float) -> str:
    mins = max(1, int(seconds // 60))
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h {rem}m" if rem else f"{hours}h"


COMPACTION_RUNWAY_TARGET_TOKENS = 200_000


def _handle_pre_invocation(payload: dict) -> dict:
    conv_id = str(payload.get("conversationId") or "")
    transcript_path = str(payload.get("transcriptPath") or "")
    model_hint = str(payload.get("modelName") or "")

    in_tok, cache_tok, model_from_log, last_ts = _read_latest_turn_usage(transcript_path, conv_id=conv_id)
    ctx_tokens = in_tok + cache_tok
    if not conv_id:
        return {}

    conv_path = _conv_path(conv_id)
    crossed = 0
    idle_hit = False
    prewarn_hit = False
    handoff_tip_hit = False
    collapse_streak = 0
    est_turns_rem: int | None = None
    idle_secs = 0.0
    stat_deltas: dict[str, int] = {}

    with _state_lock(conv_path + ".lock"):
        conv_state = _parse_conv_state(_load_json_dict(conv_path))
        dirty = False

        # Post-compaction reset: if context dropped significantly below last notified tier or last_ctx
        last_notified = conv_state["threshold"]
        prev_ctx = conv_state["last_ctx"]
        compacted = ctx_tokens > 0 and (
            (last_notified > 0 and ctx_tokens < int(last_notified * 0.70))
            or (prev_ctx >= 60_000 and ctx_tokens < int(prev_ctx * 0.65))
        )
        if compacted:
            new_floor = 0
            for t in ALL_THRESHOLDS:
                if ctx_tokens >= t:
                    new_floor = t
            conv_state["threshold"] = new_floor
            conv_state["seen_reads"] = {}
            conv_state["seen_searches"] = {}
            conv_state["recent_cmds"] = []
            conv_state["consecutive_cold_misses"] = 0
            conv_state["ema_delta_tok"] = 0.0
            conv_state["delta_turns"] = 0
            conv_state["est_turns_remaining"] = None
            conv_state["handoff_tip_emitted"] = False
            last_notified = new_floor
            dirty = True

        # Track consecutive cold-miss streaks and 3-turn EMA delta_tok/turn runway
        is_new_turn = ctx_tokens > 0 and (
            (bool(last_ts) and last_ts != conv_state["last_usage_ts"])
            or (not last_ts and ctx_tokens != prev_ctx)
        )
        if is_new_turn:
            if last_ts:
                conv_state["last_usage_ts"] = last_ts
            is_cold_turn = (cache_tok == 0 and in_tok > 30_000)
            if is_cold_turn:
                conv_state["consecutive_cold_misses"] = int(conv_state["consecutive_cold_misses"]) + 1
            elif cache_tok > 0:
                conv_state["consecutive_cold_misses"] = 0

            if not compacted and prev_ctx > 0 and ctx_tokens > prev_ctx:
                delta = ctx_tokens - prev_ctx
                prev_ema = float(conv_state["ema_delta_tok"] or 0.0)
                d_turns = int(conv_state["delta_turns"] or 0)
                ema = float(delta) if (d_turns == 0 or prev_ema <= 0.0) else (0.5 * delta + 0.5 * prev_ema)
                conv_state["ema_delta_tok"] = round(ema, 1)
                conv_state["delta_turns"] = d_turns + 1

            if conv_state["delta_turns"] >= 3 and conv_state["ema_delta_tok"] > 0.0:
                rem_tok = max(0, COMPACTION_RUNWAY_TARGET_TOKENS - ctx_tokens)
                conv_state["est_turns_remaining"] = max(0, int(rem_tok / conv_state["ema_delta_tok"]))
            else:
                conv_state["est_turns_remaining"] = None
            dirty = True

        if ctx_tokens > 0 and ctx_tokens != prev_ctx:
            conv_state["last_ctx"] = ctx_tokens
            conv_state["last_context_tokens"] = ctx_tokens
            dirty = True

        collapse_streak = int(conv_state["consecutive_cold_misses"])
        est_turns_rem = conv_state["est_turns_remaining"]

        if ctx_tokens >= min(SOFT_UI_THRESHOLDS[0], IDLE_CACHE_THRESHOLD_TOKENS):
            for t in ALL_THRESHOLDS:
                if ctx_tokens >= t and t > last_notified:
                    crossed = t

            idle_secs = _idle_seconds(last_ts) if ctx_tokens >= IDLE_CACHE_THRESHOLD_TOKENS else 0.0
            idle_hit = (
                ctx_tokens >= IDLE_CACHE_THRESHOLD_TOKENS
                and idle_secs >= IDLE_CACHE_TTL_SECONDS
                and bool(last_ts)
                and last_ts != conv_state["last_idle_ts"]
            )
            prewarn_hit = (
                not idle_hit
                and ctx_tokens >= IDLE_CACHE_THRESHOLD_TOKENS
                and IDLE_CACHE_PREWARN_SECONDS > 0
                and IDLE_CACHE_PREWARN_SECONDS <= idle_secs < IDLE_CACHE_TTL_SECONDS
                and bool(last_ts)
                and last_ts != conv_state["last_prewarn_ts"]
            )

        handoff_tip_hit = (
            not conv_state["handoff_tip_emitted"]
            and (
                collapse_streak >= 2
                or (est_turns_rem is not None and est_turns_rem <= 3)
            )
        )

        if not crossed and not idle_hit and not prewarn_hit and not handoff_tip_hit:
            if dirty:
                _save_conv_state(conv_path, conv_state)
        else:
            if crossed:
                conv_state["threshold"] = crossed
                if crossed < MODEL_THRESHOLDS[0]:
                    stat_deltas["ui_tips_emitted"] = 1
                else:
                    stat_deltas["model_warnings_emitted"] = 1
            if idle_hit:
                conv_state["last_idle_ts"] = last_ts
                if not crossed:
                    stat_deltas["idle_tips_emitted"] = 1
            elif prewarn_hit:
                conv_state["last_prewarn_ts"] = last_ts
                if not crossed:
                    stat_deltas["cache_prewarns_emitted"] = 1
            if handoff_tip_hit:
                conv_state["handoff_tip_emitted"] = True
                if not crossed and not idle_hit and not prewarn_hit:
                    stat_deltas["ui_tips_emitted"] = 1
            _save_conv_state(conv_path, conv_state)

    if stat_deltas:
        _record_stats(stat_deltas)

    if not crossed and not idle_hit and not prewarn_hit and not handoff_tip_hit:
        return {}

    model_label = model_from_log or model_hint or "current model"
    k_tokens = ctx_tokens // 1000
    est_post_compact_k = max(15, int(k_tokens * 0.28))
    idle_note = (
        f" (idle ~{_format_duration(idle_secs)}; prompt cache likely cold)"
        if idle_hit
        else ""
    )
    handoff_note = ""
    if handoff_tip_hit:
        reasons: list[str] = []
        if collapse_streak >= 2:
            reasons.append(f"**{collapse_streak} consecutive cold misses** `[collapse:{collapse_streak}x]`")
        if est_turns_rem is not None and est_turns_rem <= 3:
            reasons.append(f"**~{est_turns_rem} turn(s)** until 200k compaction `~{est_turns_rem}t`")
        reason_str = " and ".join(reasons)
        handoff_note = (
            f" Detected {reason_str} — run `atg handoff` to checkpoint this session into a <=30-line "
            "HANDOFF.md and resume cleanly in a fresh thread (0 model tokens)."
        )

    if not crossed and not idle_hit and not prewarn_hit and handoff_tip_hit:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": (
                                f"> [!TIP] **Token Guard (Cache/Runway):** Context is **~{k_tokens}k tokens** (`{model_label}`)."
                                f"{handoff_note}"
                            )
                        },
                    }
                }
            ]
        }

    if not crossed:
        if prewarn_hit:
            rem_s = max(1, int(IDLE_CACHE_TTL_SECONDS - idle_secs))
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": "",
                            "metadata": {
                                "user_markdown": (
                                    f"> [!TIP] **Token Guard (Cache Warmth):** Context is **~{k_tokens}k tokens** "
                                    f"(`{model_label}`) and idle **~{int(idle_secs)}s** (~{rem_s}s left in typical 5m cache TTL). "
                                    "Send your next turn now to keep the cache warm, or run `/compact` to shrink any cold rebuild "
                                    f"from ~{k_tokens}k to ~{est_post_compact_k}k tokens.{handoff_note}"
                                )
                            },
                        }
                    }
                ]
            }
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": (
                                f"> [!TIP] **Token Guard:** Context is **~{k_tokens}k tokens** (`{model_label}`) "
                                f"and idle **~{_format_duration(idle_secs)}** (prompt cache likely expired — "
                                f"est. cold rebuild **~{k_tokens}k uncached tok**). "
                                f"Running `/compact` keeps this same conversation while shrinking the cold rebuild to **~{est_post_compact_k}k tok**.{handoff_note}"
                            )
                        },
                    }
                }
            ]
        }

    if crossed < MODEL_THRESHOLDS[0]:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": (
                                f"> [!TIP] **Token Guard:** Context is **~{k_tokens}k tokens** (`{model_label}`){idle_note}. "
                                f"Running `/compact` at your next milestone keeps replay costs low and responses fast.{handoff_note}"
                            )
                        },
                    }
                }
            ]
        }

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        f"Token Guard: context is ~{k_tokens}k tokens ({model_label}). "
                        "Keep remaining steps minimal and suggest /compact or a concise HANDOFF.md "
                        "checkpoint once the current step finishes."
                    ),
                    "metadata": {
                        "user_markdown": (
                            f"> [!WARNING] **Token Guard:** Context reached **~{k_tokens}k tokens** "
                            f"(`{model_label}`){idle_note}. Run `/compact` to keep this chat lean or checkpoint to a fresh chat.{handoff_note}"
                        )
                    },
                }
            }
        ]
    }


def _inspect_slice(path: str, start_line: int, req_end: int | None, line_cap: int, max_bytes: int) -> tuple[int, bool, int, int, int]:
    """Scan [start_line .. end] and compute safe (capped_end_line, needs_cap, total_seen_lines, max_line_bytes, max_line_no).

    Never reads past start_line + max(req_span, MAX_UNBOUNDED_FILE_LINES) + 2 lines.
    """
    hard_scan_end = (
        max(req_end, start_line + line_cap)
        if req_end is not None
        else start_line + MAX_UNBOUNDED_FILE_LINES + 1
    )
    inspect_limit = (
        min(req_end, start_line + line_cap - 1)
        if req_end is not None
        else start_line + line_cap - 1
    )

    bytes_acc = 0
    byte_fit_end = start_line - 1
    byte_exceeded = False
    actual_last_line = 0
    max_line_bytes = 0
    max_line_no = start_line

    with open(path, "rb") as fh:
        for idx, raw_line in enumerate(fh, 1):
            actual_last_line = idx
            if idx < start_line:
                continue
            line_len = len(raw_line)
            if idx <= inspect_limit:
                if line_len > max_line_bytes:
                    max_line_bytes = line_len
                    max_line_no = idx
                if not byte_exceeded:
                    if bytes_acc + line_len <= max_bytes or idx == start_line:
                        bytes_acc += line_len
                        byte_fit_end = idx
                    else:
                        byte_exceeded = True
            if idx >= hard_scan_end:
                break

    if actual_last_line < start_line:
        return start_line, False, actual_last_line, 0, start_line

    if req_end is None:
        remaining = actual_last_line - start_line + 1
        unbounded_trigger = (
            min(MAX_UNBOUNDED_FILE_LINES, line_cap)
            if line_cap < UNBOUNDED_CAP_LINES
            else MAX_UNBOUNDED_FILE_LINES
        )
        line_capped = remaining > unbounded_trigger
        target_end = (start_line + line_cap - 1) if line_capped else actual_last_line
    else:
        clamped_req = min(req_end, actual_last_line)
        span = clamped_req - start_line + 1
        line_capped = span > line_cap
        target_end = (start_line + line_cap - 1) if line_capped else clamped_req

    if byte_exceeded and byte_fit_end >= start_line and byte_fit_end < target_end:
        return byte_fit_end, True, actual_last_line, max_line_bytes, max_line_no

    return target_end, line_capped, actual_last_line, max_line_bytes, max_line_no


def _is_global_prefix_config(path: str) -> bool:
    if not path:
        return False
    norm = os.path.normcase(os.path.abspath(path))
    if norm == GEMINI_GLOBAL_MD:
        return True
    if norm.startswith(GEMINI_CONFIG_DIR + os.sep):
        return True
    if norm.startswith(GEMINI_SKILLS_DIR + os.sep):
        return True
    base = os.path.basename(norm).lower()
    if base in PREFIX_BASENAMES or base == "skill.md":
        return True
    norm_fwd = norm.replace("\\", "/")
    if "/.gemini/rules/" in norm_fwd or "/.agents/rules/" in norm_fwd or "/.agent/rules/" in norm_fwd:
        return True
    for surf in SURFACE_DIRS:
        surf_mcp = os.path.normcase(os.path.join(GEMINI_ROOT, surf, "mcp_config.json"))
        if norm == surf_mcp:
            return True
    return False


def _is_safe_simple_command(cmd: str) -> bool:
    """Validate an unchained single command with optional balanced double-quoted arguments."""
    if not cmd or "\n" in cmd or "\r" in cmd or "\x00" in cmd:
        return False
    in_quote = False
    quoted_len = 0
    prev_ch = ""
    for ch in cmd:
        if in_quote:
            if ch == '"':
                # Reject empty "" (PowerShell 5.1 strips it) and trailing \" (escapes closing quote in Windows argv).
                if quoted_len == 0 or prev_ch == "\\":
                    return False
                in_quote = False
                quoted_len = 0
            elif ch in _QUOTED_SAFE_CHARS:
                quoted_len += 1
            else:
                return False
        else:
            if ch == '"':
                if prev_ch == "\\":
                    return False
                in_quote = True
                quoted_len = 0
            elif ch in (" ", "\t"):
                if prev_ch == "\\":
                    return False
            elif ch in _UNQUOTED_SAFE_CHARS or (ch == "\\" and os.name == "nt"):
                pass
            else:
                return False
        prev_ch = ch
    return not in_quote and prev_ch != "\\"


def _command_executable_available(first_token: str, cwd: str | None = None) -> bool:
    """Confirm the command binary actually resolves before wrapping in non-shell run_bounded.py.

    Avoids rewriting missing binaries (e.g. `rg` when not installed) or shell aliases/functions
    into `run_bounded.py -- <cmd>`, which runs with `shell=False` and would emit WinError 2.
    """
    if not first_token:
        return False
    has_sep = os.sep in first_token or (bool(os.altsep) and os.altsep in first_token)
    if has_sep:
        if os.path.isfile(first_token):
            return True
        if cwd and os.path.isfile(os.path.join(cwd, first_token)):
            return True
        return False
    import shutil

    return shutil.which(first_token) is not None


def _maybe_wrap_noisy_command(cmd: str, cwd: str | None = None) -> str | None:
    """Wrap simple, unchained noisy build/test/search commands in lossless run_bounded.py."""
    if not AUTO_WRAP_COMMANDS or not cmd or not os.path.isfile(RUN_BOUNDED_PATH):
        return None
    stripped = cmd.strip()
    if not stripped or "run_bounded.py" in stripped or "outline.py" in stripped or "erza-heart" in stripped:
        return None
    if not _is_safe_simple_command(stripped):
        return None
    if not NOISY_CMD_RE.match(stripped):
        return None
    first_token = stripped.split(None, 1)[0]
    if not _command_executable_available(first_token, cwd=cwd):
        return None
    exe = os.path.abspath(sys.executable) if sys.executable else ""
    if os.name == "nt":
        if exe and " " not in exe:
            py_exe = exe
        else:
            py_exe = "python"
        rb_quoted = f'"{RUN_BOUNDED_PATH}"'
    else:
        py_exe = shlex.quote(exe) if exe else "python3"
        rb_quoted = shlex.quote(RUN_BOUNDED_PATH)
    return f"{py_exe} {rb_quoted} -- {stripped}"


def _invalidate_file_reads(seen: dict, norm_path: str) -> bool:
    """Drop cached read slices for a file immediately after an edit/write tool call."""
    prefix = f"{norm_path}|"
    sl_prefix = f"single_line:{norm_path}|"
    sw_prefix = f"subwarn:{norm_path}|"
    noise_key = f"noise:{norm_path}"
    outline_key = f"outline:{norm_path}"
    to_drop = [
        k
        for k in seen.keys()
        if k.startswith(prefix)
        or k.startswith(sl_prefix)
        or k.startswith(sw_prefix)
        or k in (noise_key, outline_key)
    ]
    for k in to_drop:
        seen.pop(k, None)
    return bool(to_drop)


def _adaptive_caps_for_ctx(ctx_tokens: int) -> tuple[int, int, int]:
    """Scale read budgets smoothly as conversation context grows."""
    if not ADAPTIVE_CAPS or ctx_tokens < 120_000:
        return UNBOUNDED_CAP_LINES, MAX_BOUNDED_SPAN_LINES, MAX_READ_BYTES
    if ctx_tokens >= 180_000:
        return (
            min(UNBOUNDED_CAP_LINES, 100),
            min(MAX_BOUNDED_SPAN_LINES, 120),
            min(MAX_READ_BYTES, 10_240),
        )
    return (
        min(UNBOUNDED_CAP_LINES, 150),
        min(MAX_BOUNDED_SPAN_LINES, 180),
        min(MAX_READ_BYTES, 12_288),
    )


def _try_inline_outline(path: str) -> tuple[int, str] | None:
    """Build a compact in-process [Lstart-Lend] symbol outline for large unbounded reads."""
    try:
        import outline as outline_mod

        rec = outline_mod._build_outline_record(path, max_items=INLINE_OUTLINE_MAX_ITEMS)
        if not rec or rec.get("total_lines", 0) < INLINE_OUTLINE_MIN_LINES:
            return None
        items = rec.get("items") or []
        if len(items) < 2:
            return None
        body_lines = list(items)
        if rec.get("omitted", 0) > 0:
            body_lines.append(f"... ({rec['omitted']} more symbols; use outline.py --filter <name>)")
        return int(rec["total_lines"]), "\n".join(body_lines)
    except Exception:
        return None


def _find_covering_read(seen: dict, norm_path: str, start_line: int, eff_end: int, mtime_ns: int, step_idx: int) -> tuple[str, dict] | None:
    """Find an exact, strictly-containing, or contiguous-union unchanged slice read recently."""
    exact_key = f"{norm_path}|{start_line}|{eff_end}"
    prev = seen.get(exact_key)
    if (
        isinstance(prev, dict)
        and prev.get("mtime_ns") == mtime_ns
        and 0 <= (step_idx - int(prev.get("step", -999))) <= DUP_READ_STEP_WINDOW
    ):
        return exact_key, prev

    prefix = f"{norm_path}|"
    intervals: list[tuple[int, int, str, dict]] = []
    for k, entry in seen.items():
        if not k.startswith(prefix) or not isinstance(entry, dict):
            continue
        if entry.get("mtime_ns") != mtime_ns:
            continue
        if not (0 <= (step_idx - int(entry.get("step", -999))) <= DUP_READ_STEP_WINDOW):
            continue
        parts = k[len(prefix):].split("|")
        if len(parts) != 2:
            continue
        try:
            prev_s, prev_e = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if prev_s <= start_line and prev_e >= eff_end:
            return k, entry
        if prev_e >= start_line - 1 and prev_s <= eff_end + 1:
            intervals.append((prev_s, prev_e, k, entry))

    if len(intervals) >= 2:
        intervals.sort(key=lambda item: (item[0], -item[1]))
        cov_s, cov_e = intervals[0][0], intervals[0][1]
        covering_entries: list[tuple[str, dict]] = [(intervals[0][2], intervals[0][3])]
        for s_i, e_i, k_i, ent_i in intervals[1:]:
            if s_i <= cov_e + 1:
                if e_i > cov_e:
                    cov_e = e_i
                    covering_entries.append((k_i, ent_i))
            else:
                if cov_s <= start_line and cov_e >= eff_end:
                    break
                cov_s, cov_e = s_i, e_i
                covering_entries = [(k_i, ent_i)]
        if cov_s <= start_line and cov_e >= eff_end:
            any_warned = any(ent.get("warned", False) for _, ent in covering_entries)
            anchor_k, anchor_ent = covering_entries[0]
            if any_warned:
                return anchor_k, {**anchor_ent, "warned": True}
            return anchor_k, anchor_ent
    return None


def _handle_pre_tool_use(payload: dict) -> dict:
    tool_call = payload.get("toolCall") or {}
    name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        return {"decision": "allow"}

    if name == "invoke_subagent":
        prompt = str(args.get("Prompt") or "")
        if prompt and "[Token-Save Rule]" not in prompt:
            _record_stats({"subagents_annotated": 1})
            return {
                "decision": "allow",
                "overwrite": {"Prompt": prompt + CONCISE_SUBAGENT_NOTE},
            }
        return {"decision": "allow"}

    if name == "read_board":
        if args.get("limit") is None and args.get("seqs") is None:
            _record_stats({"board_capped": 1})
            return {
                "decision": "allow",
                "overwrite": {"limit": READ_BOARD_DEFAULT_LIMIT},
            }
        return {"decision": "allow"}

    if name == "run_command":
        cmd_key = "CommandLine" if "CommandLine" in args else ("command" if "command" in args else "")
        if cmd_key:
            raw_cmd = str(args.get(cmd_key) or "")
            conv_id = str(payload.get("conversationId") or "")
            step_idx_raw = payload.get("stepIdx")
            cmd_cwd = str(
                args.get("Cwd")
                or args.get("cwd")
                or payload.get("cwd")
                or payload.get("workspaceRoot")
                or payload.get("workspace_root")
                or ""
            ).strip() or None
            norm_cwd = os.path.normcase(os.path.abspath(cmd_cwd)) if cmd_cwd else ""
            if SPIN_LOOP_LIMIT >= 2 and conv_id and isinstance(step_idx_raw, int) and raw_cmd.strip():
                norm_cmd = " ".join(raw_cmd.strip().split())
                conv_path = _conv_path(conv_id)
                spin_denied = False
                with _state_lock(conv_path + ".lock"):
                    conv_state = _parse_conv_state(_load_json_dict(conv_path))
                    recent = [
                        c for c in conv_state.get("recent_cmds", [])
                        if isinstance(c, dict)
                        and 0 <= (step_idx_raw - int(c.get("step", -999))) <= DUP_READ_STEP_WINDOW
                    ]
                    same = [
                        c for c in recent
                        if c.get("cmd") == norm_cmd and str(c.get("cwd") or "") == norm_cwd
                    ]
                    already_warned = any(c.get("warned", False) for c in same)
                    if len(same) >= (SPIN_LOOP_LIMIT - 1) and not already_warned:
                        recent.append({"cmd": norm_cmd, "cwd": norm_cwd, "step": step_idx_raw, "warned": True})
                        conv_state["recent_cmds"] = recent[-10:]
                        _save_conv_state(conv_path, conv_state)
                        spin_denied = True
                    else:
                        if already_warned:
                            recent = [
                                c for c in recent
                                if not (c.get("cmd") == norm_cmd and str(c.get("cwd") or "") == norm_cwd)
                            ]
                        recent.append({"cmd": norm_cmd, "cwd": norm_cwd, "step": step_idx_raw, "warned": False})
                        conv_state["recent_cmds"] = recent[-10:]
                        _save_conv_state(conv_path, conv_state)
                if spin_denied:
                    _record_stats({"spin_loops_caught": 1})
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Token Guard: Same command (`{norm_cmd[:100]}`) ran {SPIN_LOOP_LIMIT}x with no file edits "
                            "in between. Inspect the previous output/spill log or adjust your approach, "
                            "or retry once to force re-run."
                        ),
                    }
            wrapped = _maybe_wrap_noisy_command(raw_cmd, cwd=cmd_cwd)
            if wrapped:
                _record_stats({"commands_bounded": 1})
                return {
                    "decision": "allow",
                    "overwrite": {cmd_key: wrapped},
                }
        return {"decision": "allow"}

    if name in ("grep_search", "find_by_name"):
        conv_id = str(payload.get("conversationId") or "")
        step_idx_raw = payload.get("stepIdx")
        if conv_id and isinstance(step_idx_raw, int):
            sig_parts = [
                name,
                str(args.get("SearchPath") or args.get("SearchDirectory") or args.get("path") or ""),
                str(args.get("Query") or args.get("Pattern") or args.get("query") or ""),
                str(args.get("Includes") or args.get("Extensions") or ""),
            ]
            search_key = "|".join(sig_parts)
            conv_path = _conv_path(conv_id)
            dup_denied = False
            with _state_lock(conv_path + ".lock"):
                conv_state = _parse_conv_state(_load_json_dict(conv_path))
                seen_s = conv_state["seen_searches"]
                prev_s = seen_s.get(search_key)
                if (
                    isinstance(prev_s, dict)
                    and 0 <= (step_idx_raw - int(prev_s.get("step", -999))) <= DUP_READ_STEP_WINDOW
                    and not prev_s.get("warned", False)
                ):
                    prev_s["warned"] = True
                    seen_s[search_key] = prev_s
                    conv_state["seen_searches"] = seen_s
                    _save_conv_state(conv_path, conv_state)
                    dup_denied = True
                else:
                    seen_s[search_key] = {"step": step_idx_raw, "warned": False}
                    if len(seen_s) > MAX_TRACKED_SEARCHES:
                        sorted_sk = sorted(seen_s.keys(), key=lambda k: int((seen_s[k] or {}).get("step", 0)))
                        for old_k in sorted_sk[:-MAX_TRACKED_SEARCHES]:
                            seen_s.pop(old_k, None)
                    conv_state["seen_searches"] = seen_s
                    _save_conv_state(conv_path, conv_state)
            if dup_denied:
                _record_stats({"dup_searches_blocked": 1})
                return {
                    "decision": "deny",
                    "reason": (
                        f"Token Guard: Identical {name} query was just run recently and its results are already "
                        "in active context. Narrow the query/path, reuse prior results, or retry once if files changed."
                    ),
                }
        return {"decision": "allow"}

    if name in ("write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"):
        raw_path = str(args.get("Path") or args.get("AbsolutePath") or args.get("TargetFile") or args.get("FilePath") or "")
        path = _resolve_tool_path(raw_path, payload)
        conv_id = str(payload.get("conversationId") or "")
        if path and conv_id:
            norm_path = os.path.normcase(os.path.abspath(path))
            conv_path = _conv_path(conv_id)
            with _state_lock(conv_path + ".lock"):
                conv_state = _parse_conv_state(_load_json_dict(conv_path))
                changed = _invalidate_file_reads(conv_state["seen_reads"], norm_path)
                if conv_state["seen_searches"]:
                    conv_state["seen_searches"] = {}
                    changed = True
                if conv_state["recent_cmds"]:
                    conv_state["recent_cmds"] = []
                    changed = True
                if changed:
                    _save_conv_state(conv_path, conv_state)
        if _is_global_prefix_config(path):
            transcript_path = str(payload.get("transcriptPath") or "")
            ctx_tokens, _, _ = _read_latest_context_tokens(transcript_path, conv_id=conv_id)
            if ctx_tokens >= PREFIX_PROTECT_TOKENS:
                _record_stats({"prefix_edits_guarded": 1})
                k_tok = ctx_tokens // 1000
                return {
                    "decision": "ask",
                    "reason": (
                        f"Token Guard: Editing prompt-prefix config ({os.path.basename(path)}) mid-thread "
                        f"at ~{k_tok}k context invalidates the prompt cache and triggers a ~{k_tok}k-token cold rebuild. "
                        "Approve if intentional, or make this edit in a fresh chat."
                    ),
                }
        return {"decision": "allow"}

    if name in ("read_file", "view_file"):
        raw_path = str(args.get("Path") or args.get("AbsolutePath") or "")
        path = _resolve_tool_path(raw_path, payload)
        byte_offset = args.get("ByteOffset")
        content_offset = args.get("ContentOffset")
        if not path or byte_offset is not None or content_offset is not None or not os.path.isfile(path):
            return {"decision": "allow"}

        ext = os.path.splitext(path)[1].lower()
        if ext in SKIP_MEDIA_BINARY_EXTS:
            return {"decision": "allow"}

        conv_id = str(payload.get("conversationId") or "")
        step_idx_raw = payload.get("stepIdx")
        noise_retry = False

        if _is_high_noise_file(path):
            try:
                mtime_ns = os.stat(path).st_mtime_ns
            except OSError:
                mtime_ns = 0
            norm_path = os.path.normcase(os.path.abspath(path))
            noise_conv_id = conv_id or "__default__"
            conv_path = _conv_path(noise_conv_id)
            noise_key = f"noise:{norm_path}"
            is_retry = False
            with _state_lock(conv_path + ".lock"):
                conv_state = _parse_conv_state(_load_json_dict(conv_path))
                seen = conv_state["seen_reads"]
                prev_noise = seen.get(noise_key)
                is_retry = (
                    isinstance(prev_noise, dict)
                    and prev_noise.get("mtime_ns") == mtime_ns
                    and prev_noise.get("warned", False)
                    and (
                        not isinstance(step_idx_raw, int)
                        or 0 <= (step_idx_raw - int(prev_noise.get("step", -999))) <= DUP_READ_STEP_WINDOW
                    )
                )
                if not is_retry:
                    seen[noise_key] = {
                        "mtime_ns": mtime_ns,
                        "step": step_idx_raw if isinstance(step_idx_raw, int) else 0,
                        "warned": True,
                    }
                else:
                    seen.pop(noise_key, None)
                conv_state["seen_reads"] = seen
                _save_conv_state(conv_path, conv_state)
            noise_retry = is_retry
            if not is_retry:
                _record_stats({"noise_reads_blocked": 1})
                return {
                    "decision": "deny",
                    "reason": (
                        f"Token Guard: {os.path.basename(path)} is a high-noise lockfile or minified bundle. "
                        "Use outline.py or targeted search (grep/rg) instead, or retry once if you genuinely need raw lines."
                    ),
                }

        start_val = args.get("StartLine")
        end_val = args.get("EndLine")
        try:
            start_line = max(1, int(start_val)) if start_val is not None else 1
        except (TypeError, ValueError):
            start_line = 1
        try:
            req_end = int(end_val) if end_val is not None else None
        except (TypeError, ValueError):
            req_end = None

        if req_end is not None and req_end < start_line:
            return {"decision": "allow"}

        conv_ctx = 0
        if conv_id:
            conv_ctx = _parse_conv_state(_load_json_dict(_conv_path(conv_id)))["last_ctx"]
        if conv_ctx <= 0:
            transcript_path = str(payload.get("transcriptPath") or "")
            if transcript_path or conv_id:
                refreshed_ctx, _, _ = _read_latest_context_tokens(transcript_path, conv_id=conv_id)
                if refreshed_ctx > 0:
                    conv_ctx = refreshed_ctx
                    if conv_id:
                        c_path = _conv_path(conv_id)
                        with _state_lock(c_path + ".lock"):
                            cs = _parse_conv_state(_load_json_dict(c_path))
                            if cs["last_ctx"] <= 0:
                                cs["last_ctx"] = refreshed_ctx
                                cs["last_context_tokens"] = refreshed_ctx
                                _save_conv_state(c_path, cs)
        eff_unbounded_cap, eff_bounded_cap, eff_max_bytes = _adaptive_caps_for_ctx(conv_ctx)
        line_cap = eff_unbounded_cap if req_end is None else eff_bounded_cap
        eff_end, needs_cap, seen_lines, max_line_bytes, max_line_no = _inspect_slice(
            path, start_line, req_end, line_cap, eff_max_bytes
        )

        stat_deltas: dict[str, int] = {}
        deny_result: dict | None = None

        if conv_id and isinstance(step_idx_raw, int):
            try:
                mtime_ns = os.stat(path).st_mtime_ns
            except OSError:
                mtime_ns = 0
            norm_path = os.path.normcase(os.path.abspath(path))
            conv_path = _conv_path(conv_id)
            with _state_lock(conv_path + ".lock"):
                conv_state = _parse_conv_state(_load_json_dict(conv_path))
                seen = conv_state["seen_reads"]

                # Giant single-line file guard (minified JSON or spilled output.txt >20 KB on any inspected line).
                # Denies once with guidance, allows immediate retry so no capability or data is ever lost.
                if max_line_bytes > MAX_SINGLE_LINE_BYTES and not noise_retry:
                    sl_key = f"single_line:{norm_path}|{start_line}"
                    prev_sl = seen.get(sl_key)
                    if not (
                        isinstance(prev_sl, dict)
                        and prev_sl.get("mtime_ns") == mtime_ns
                        and 0 <= (step_idx_raw - int(prev_sl.get("step", -999))) <= DUP_READ_STEP_WINDOW
                        and prev_sl.get("warned", False)
                    ):
                        seen[sl_key] = {"mtime_ns": mtime_ns, "step": step_idx_raw, "warned": True}
                        conv_state["seen_reads"] = seen
                        _save_conv_state(conv_path, conv_state)
                        stat_deltas["single_line_blocked"] = 1
                        stat_deltas["bytes_saved_est"] = max_line_bytes
                        kb = max_line_bytes / 1024.0
                        deny_result = {
                            "decision": "deny",
                            "reason": (
                                f"Token Guard: Line {max_line_no} of {os.path.basename(path)} is a single {kb:.1f} KB line "
                                "(minified file or spilled tool output). Slice/filter it via serena_repl or Python, "
                                "pass ByteOffset, or retry once if you genuinely need the full raw line."
                            ),
                        }
                    else:
                        seen.pop(sl_key, None)

                # Inline Auto-Outline: on unbounded reads of large supported files in active sessions,
                # return a compact [Lstart-Lend] symbol map directly in the single-deny guidance so
                # the agent jumps straight to the target symbol without burning a turn on L1-200 imports.
                if (
                    deny_result is None
                    and INLINE_OUTLINE_ENABLED
                    and needs_cap
                    and start_val is None
                    and end_val is None
                    and not noise_retry
                    and ext in INLINE_OUTLINE_EXTS
                    and max(conv_state["last_ctx"], conv_ctx) >= INLINE_OUTLINE_MIN_CTX
                ):
                    ol_key = f"outline:{norm_path}"
                    prev_ol = seen.get(ol_key)
                    already_outlined = (
                        isinstance(prev_ol, dict)
                        and prev_ol.get("mtime_ns") == mtime_ns
                        and 0 <= (step_idx_raw - int(prev_ol.get("step", -999))) <= DUP_READ_STEP_WINDOW
                        and prev_ol.get("warned", False)
                    )
                    if not already_outlined:
                        ol_res = _try_inline_outline(path)
                        if ol_res is not None:
                            ol_total_lines, ol_text = ol_res
                            seen[ol_key] = {"mtime_ns": mtime_ns, "step": step_idx_raw, "warned": True}
                            conv_state["seen_reads"] = seen
                            _save_conv_state(conv_path, conv_state)
                            stat_deltas["inline_outlines_served"] = 1
                            stat_deltas["lines_saved_est"] = max(0, ol_total_lines - len(ol_text.splitlines()))
                            deny_result = {
                                "decision": "deny",
                                "reason": (
                                    f"Token Guard [Inline Outline]: {os.path.basename(path)} ({ol_total_lines} lines). "
                                    "Pick exact StartLine/EndLine from this map (or retry unbounded to read L1-200):\n"
                                    + ol_text
                                ),
                            }
                    else:
                        seen.pop(ol_key, None)

                if deny_result is None:
                    # Duplicate unchanged slice (exact, sub-slice, or contiguous-union) detection within recent steps
                    read_key = f"{norm_path}|{start_line}|{eff_end}"
                    match = _find_covering_read(seen, norm_path, start_line, eff_end, mtime_ns, step_idx_raw)
                    if match is not None:
                        matched_key, prev = match
                        if matched_key == read_key:
                            if not prev.get("warned", False):
                                prev["warned"] = True
                                seen[matched_key] = prev
                                conv_state["seen_reads"] = seen
                                _save_conv_state(conv_path, conv_state)
                                stat_deltas["dup_reads_blocked"] = 1
                                stat_deltas["lines_saved_est"] = max(1, eff_end - start_line + 1)
                                deny_result = {
                                    "decision": "deny",
                                    "reason": (
                                        f"Token Guard: Unchanged lines {start_line}-{eff_end} of "
                                        f"{os.path.basename(path)} were just read recently and are already in active context. "
                                        "Reuse them, read a different range, or retry once if you genuinely need them again."
                                    ),
                                }
                        else:
                            # Sub-slice or contiguous-union match: track warning on this specific sub-range
                            # so retrying one sub-slice does not silence warnings on other sub-slices of the parent.
                            subwarn_key = f"subwarn:{norm_path}|{start_line}|{eff_end}"
                            prev_sw = seen.get(subwarn_key)
                            already_warned = (
                                isinstance(prev_sw, dict)
                                and prev_sw.get("mtime_ns") == mtime_ns
                                and 0 <= (step_idx_raw - int(prev_sw.get("step", -999))) <= DUP_READ_STEP_WINDOW
                                and prev_sw.get("warned", False)
                            )
                            if not already_warned:
                                seen[subwarn_key] = {"mtime_ns": mtime_ns, "step": step_idx_raw, "warned": True}
                                conv_state["seen_reads"] = seen
                                _save_conv_state(conv_path, conv_state)
                                stat_deltas["dup_reads_blocked"] = 1
                                stat_deltas["lines_saved_est"] = max(1, eff_end - start_line + 1)
                                deny_result = {
                                    "decision": "deny",
                                    "reason": (
                                        f"Token Guard: Unchanged lines {start_line}-{eff_end} of "
                                        f"{os.path.basename(path)} were just read recently and are already in active context. "
                                        "Reuse them, read a different range, or retry once if you genuinely need them again."
                                    ),
                                }
                            else:
                                seen.pop(subwarn_key, None)

                if deny_result is None:
                    seen[read_key] = {"mtime_ns": mtime_ns, "step": step_idx_raw, "warned": False}
                    if len(seen) > MAX_TRACKED_READS:
                        sorted_keys = sorted(seen.keys(), key=lambda k: int((seen[k] or {}).get("step", 0)))
                        for old_k in sorted_keys[:-MAX_TRACKED_READS]:
                            seen.pop(old_k, None)
                    conv_state["seen_reads"] = seen
                    _save_conv_state(conv_path, conv_state)

        if deny_result is not None:
            _record_stats(stat_deltas)
            return deny_result

        if needs_cap:
            stat_deltas["reads_capped"] = 1
            intended_end = req_end if req_end is not None else max(seen_lines, eff_end)
            saved_lines = max(0, intended_end - eff_end)
            if saved_lines > 0:
                stat_deltas["lines_saved_est"] = stat_deltas.get("lines_saved_est", 0) + saved_lines
            _record_stats(stat_deltas)
            overwrite = {"EndLine": eff_end}
            if start_val is None:
                overwrite["StartLine"] = 1
            return {"decision": "allow", "overwrite": overwrite}

        if stat_deltas:
            _record_stats(stat_deltas)
        return {"decision": "allow"}

    return {"decision": "allow"}


def main() -> int:
    raw = ""
    payload: dict | object = {}
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        if "PreToolUse" in raw:
            print('{"decision": "allow"}')
        else:
            print("{}")
        return 0

    try:
        if not isinstance(payload, dict):
            payload = {}
        event = str(payload.get("hookEventName") or "")
        if event == "PreToolUse":
            result = _handle_pre_tool_use(payload)
        elif event in ("PreInvocation", ""):
            result = _handle_pre_invocation(payload)
        else:
            result = {}
        print(json.dumps(result))
    except Exception:
        # Fail-open: never block or crash Antigravity
        if isinstance(payload, dict) and payload.get("hookEventName") == "PreToolUse":
            print('{"decision": "allow"}')
        else:
            print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
