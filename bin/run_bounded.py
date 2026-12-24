"""Lossless bounded command runner for noisy builds, tests, and searches.

- Streams child output line-by-line so multi-hundred-MB logs never blow up RAM.
- Strips ANSI escape codes (CSI + OSC) before error matching and consecutive spam deduplication
  (disable with --no-ansi-strip) while preserving the complete raw output verbatim in the spilled log file.
- Collapses consecutive identical spam lines (e.g. progress bars) into `[xN repeated]` lossless summaries.
- If output <= 12,000 chars: prints 100% verbatim and preserves exit code.
- If > 12,000 chars: saves the complete raw output to <temp>/agy_cmd_logs/ and prints:
    1) First 40 lines
    2) Up to 40 extracted error/warning/FAIL/panic lines
    3) Last 60 lines (where root causes and test summaries live)
    4) Exact full log path so any middle line can be inspected on demand
- Automatically prunes spill logs older than 7 days to keep temp storage clean.
"""

import argparse
from collections import deque
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from _common import spill_log_dir

MAX_VERBATIM_CHARS = 12_000
HEAD_LINES = 40
TAIL_LINES = 60
MAX_ERR_LINES = 40
SPILL_RETENTION_DAYS = 7

ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")

ERR_RE = re.compile(
    r"(?i)\b(error(?:\[E\d+\])?:|panicked at|FAIL(?:ED)?|traceback|exception:|fatal:|thread '.+' panicked|"
    r"(?:Syntax|Type|Value|Assertion|Attribute|Key|Index)Error:)"
)

MAX_SUMMARY_LINE_CHARS = 400
MIN_SUMMARY_BUDGET = 512
MAX_READLINE_BYTES = 131_072
MAX_ERR_SNIPPETS = 2

ERR_LOC_RES = (
    re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)'),
    re.compile(r'-->\s+([^:\s]+):(\d+)(?::\d+)?'),
    re.compile(r'([A-Za-z0-9_./\\-]+\.(?:rs|py|ts|tsx|js|jsx|go|c|cpp|h|hpp|java|kt|cs))\((\d+)(?:,\d+)?\)'),
    re.compile(r'([A-Za-z0-9_./\\-]+\.(?:rs|py|ts|tsx|js|jsx|go|c|cpp|h|hpp|java|kt|cs)):(\d+)(?::\d+)?'),
)

SNIPPET_ALLOWED_EXTS = frozenset({
    ".rs", ".py", ".ts", ".tsx", ".js", ".jsx", ".go",
    ".c", ".cpp", ".h", ".hpp", ".java", ".kt", ".cs",
})

SNIPPET_DENIED_EXTS = frozenset({
    ".env", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".crt", ".cer",
})

SNIPPET_DENIED_NAMES = frozenset({
    ".env", ".netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
})

SNIPPET_DENIED_NAME_RE = re.compile(
    r"(?i)(?:^\.env(?:\.|$)|(?:^|[._-])(?:credentials?|secrets?|passwd|htpasswd|private[_-]?key)(?:$|[._-]))"
)


def _is_denied_snippet_name(path: str) -> bool:
    base = os.path.basename(path).lower()
    if not base:
        return True
    if base in SNIPPET_DENIED_NAMES:
        return True
    if SNIPPET_DENIED_NAME_RE.search(base):
        return True
    _, ext = os.path.splitext(base)
    return ext in SNIPPET_DENIED_EXTS


def _is_safe_snippet_path(cand_path: str, workspace_root: str) -> str | None:
    """Resolve cand_path and allow only non-secret source files inside workspace_root."""
    if not cand_path or _is_denied_snippet_name(cand_path):
        return None
    try:
        ws_real = os.path.realpath(workspace_root)
        target = cand_path if os.path.isabs(cand_path) else os.path.join(ws_real, cand_path)
        cand_real = os.path.realpath(target)
    except OSError:
        return None
    if not os.path.isfile(cand_real):
        return None
    try:
        if os.path.commonpath([os.path.normcase(ws_real), os.path.normcase(cand_real)]) != os.path.normcase(ws_real):
            return None
    except ValueError:
        return None
    if _is_denied_snippet_name(cand_real):
        return None
    _, ext = os.path.splitext(os.path.basename(cand_real).lower())
    if ext not in SNIPPET_ALLOWED_EXTS:
        return None
    return cand_real


def _extract_error_snippets(
    err_lines: list[str],
    radius: int = 2,
    workspace_root: str | None = None,
) -> list[str]:
    """Attach tiny +-radius source previews for the first unique safe workspace file:line frames."""
    if radius <= 0 or not err_lines:
        return []
    ws_root = workspace_root if workspace_root is not None else os.getcwd()
    seen_locs: set[tuple[str, int]] = set()
    snippets: list[str] = []
    for raw in err_lines:
        clean = _strip_ansi(raw)
        for pat in ERR_LOC_RES:
            m = pat.search(clean)
            if not m:
                continue
            cand_path, line_str = m.group(1), m.group(2)
            try:
                lineno = int(line_str)
            except ValueError:
                continue
            if lineno <= 0:
                continue
            safe_path = _is_safe_snippet_path(cand_path, ws_root)
            if not safe_path:
                continue
            key = (os.path.normcase(safe_path), lineno)
            if key in seen_locs:
                continue
            seen_locs.add(key)
            try:
                with open(safe_path, 'r', encoding='utf-8', errors='replace') as fh:
                    start = max(1, lineno - radius)
                    end = lineno + radius
                    block: list[str] = [f'@ {cand_path}:{lineno}']
                    for idx, src_line in enumerate(fh, 1):
                        if idx < start:
                            continue
                        if idx > end:
                            break
                        marker = '>' if idx == lineno else ' '
                        block.append(f' {marker} {idx:5d} | {_trunc_line(src_line.rstrip(), 160)}')
                    if len(block) > 1:
                        snippets.extend(block)
            except OSError:
                continue
            if len(seen_locs) >= MAX_ERR_SNIPPETS:
                return snippets
            break
    return snippets


def _trunc_line(line: str, limit: int = MAX_SUMMARY_LINE_CHARS) -> str:
    return line if len(line) <= limit else line[:limit] + "... [truncated]"


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _prune_old_logs(log_dir: str) -> None:
    cutoff = time.time() - SPILL_RETENTION_DAYS * 86400
    try:
        for name in os.listdir(log_dir):
            if not name.startswith("cmd_") or not name.endswith(".log"):
                continue
            p = os.path.join(log_dir, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
            except OSError:
                pass
    except OSError:
        pass


class _StreamDeduper:
    """Bounded streaming consecutive-line deduplicator."""

    def __init__(self, max_chars: int, strip_ansi: bool) -> None:
        self._max_chars = max_chars
        self._strip_ansi = strip_ansi
        self.overflowed = False
        self._out: list[str] = []
        self._out_chars = 0
        self._run_key: str | None = None
        self._run_raw: list[str] = []
        self._run_count = 0

    def _emit_line(self, line: str) -> None:
        add = len(line) + (1 if self._out else 0)
        if self._out_chars + add > self._max_chars:
            self.overflowed = True
            self._out.clear()
            return
        self._out.append(line)
        self._out_chars += add

    def _flush_run(self) -> None:
        if self.overflowed or self._run_key is None or self._run_count == 0:
            return
        if self._run_count >= 3:
            display = self._run_key if self._strip_ansi else self._run_raw[0]
            self._emit_line(f"{display}  [x{self._run_count} repeated]")
        else:
            for item in self._run_raw:
                self._emit_line(item)
                if self.overflowed:
                    break
        self._run_key = None
        self._run_raw.clear()
        self._run_count = 0

    def feed(self, line_no_nl: str) -> None:
        if self.overflowed:
            return
        key = _strip_ansi(line_no_nl) if self._strip_ansi else line_no_nl
        if self._run_key is not None and key == self._run_key:
            self._run_count += 1
            if self._run_count <= 2:
                self._run_raw.append(line_no_nl)
            return
        self._flush_run()
        if not self.overflowed:
            self._run_key = key
            self._run_raw = [line_no_nl]
            self._run_count = 1

    def finish(self, ended_with_nl: bool) -> str | None:
        self._flush_run()
        if self.overflowed:
            return None
        text = "\n".join(self._out) + ("\n" if ended_with_nl and self._out else "")
        if len(text) <= self._max_chars:
            return text
        return None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Run a shell command with lossless spill-to-file bounding")
    parser.add_argument("-c", "--cmd", help="Shell command string to execute")
    parser.add_argument("--max-chars", type=int, default=MAX_VERBATIM_CHARS)
    parser.add_argument("--head", type=int, default=HEAD_LINES)
    parser.add_argument("--tail", type=int, default=TAIL_LINES)
    parser.add_argument("--timeout", type=int, default=0, help="Optional timeout in seconds (0 = none)")
    parser.add_argument("--no-ansi-strip", action="store_true", help="Keep raw ANSI codes when matching/deduping")
    parser.add_argument("--error-context", type=int, default=2, help="Source context +-N lines for spilled error frames (0 = off)")
    parser.add_argument("rest", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    if args.cmd:
        cmd = args.cmd
        use_shell = True
    else:
        rest = args.rest
        if rest and rest[0] == "--":
            rest = rest[1:]
        if not rest:
            print('Usage: python run_bounded.py -c "<command>"  OR  python run_bounded.py -- <cmd> [args...]', file=sys.stderr)
            return 2
        cmd = rest
        use_shell = False
        if os.name == "nt":
            resolved = shutil.which(cmd[0])
            if resolved:
                cmd = [resolved, *cmd[1:]]

    max_chars = max(0, args.max_chars)
    summary_budget = max(args.max_chars, MIN_SUMMARY_BUDGET)
    head_limit = max(1, args.head)
    tail_limit = max(1, args.tail)
    strip_ansi = not args.no_ansi_strip

    try:
        proc = subprocess.Popen(
            cmd,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
        )
    except OSError as exc:
        print(f"[run_bounded] Failed to execute command: {exc}", file=sys.stderr)
        return 127

    timed_out = threading.Event()
    timer: threading.Timer | None = None

    def _on_timeout() -> None:
        timed_out.set()
        try:
            if os.name == "nt":
                # Terminate the whole process tree so shell grandchildren don't keep stdout open.
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3,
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

    if args.timeout > 0:
        timer = threading.Timer(args.timeout, _on_timeout)
        timer.daemon = True
        timer.start()

    raw_chunks: list[str] = []
    spilled = False
    spill_fh = None
    log_path = ""
    total_chars = 0
    total_lines = 0
    ended_with_nl = False

    head: list[str] = []
    tail: deque[tuple[int, str]] = deque(maxlen=tail_limit)
    mid_err_candidates: list[tuple[int, str]] = []
    deduper = _StreamDeduper(max_chars=max_chars, strip_ansi=strip_ansi)
    recent_raw_tail: deque[str] = deque()
    recent_raw_chars = 0

    def _open_spill() -> None:
        nonlocal spilled, spill_fh, log_path
        log_dir = spill_log_dir(create=True)
        _prune_old_logs(log_dir)
        for attempt in range(8):
            cand = os.path.join(log_dir, f"cmd_{time.time_ns()}_{os.getpid()}_{attempt}.log")
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                fd = os.open(cand, flags, 0o600)
                if os.name != "nt":
                    try:
                        os.chmod(cand, 0o600)
                    except OSError:
                        pass
                log_path = cand
                spill_fh = os.fdopen(fd, "w", encoding="utf-8", errors="replace")
                break
            except FileExistsError:
                continue
        else:
            raise OSError("Unable to allocate unique spill log file")
        if raw_chunks:
            spill_fh.writelines(raw_chunks)
            raw_chunks.clear()
        spilled = True

    try:
        assert proc.stdout is not None
        prev_ended_nl = True
        while True:
            raw_bytes = proc.stdout.readline(MAX_READLINE_BYTES)
            if not raw_bytes:
                break
            chunk = raw_bytes.decode("utf-8", errors="replace")
            total_chars += len(chunk)
            chunk_ended_nl = chunk.endswith(("\n", "\r"))
            ended_with_nl = chunk_ended_nl
            if max_chars > 0:
                recent_raw_tail.append(chunk)
                recent_raw_chars += len(chunk)
                while len(recent_raw_tail) > 1 and (recent_raw_chars - len(recent_raw_tail[0])) >= max_chars:
                    recent_raw_chars -= len(recent_raw_tail.popleft())

            if not spilled:
                if total_chars > max_chars:
                    _open_spill()
                    assert spill_fh is not None
                    spill_fh.write(chunk)
                else:
                    raw_chunks.append(chunk)
            else:
                assert spill_fh is not None
                spill_fh.write(chunk)

            if prev_ended_nl:
                line_no_nl = chunk.rstrip("\r\n")
                total_lines += 1
                deduper.feed(line_no_nl)

                display_line = _strip_ansi(line_no_nl) if strip_ansi else line_no_nl
                if total_lines <= head_limit:
                    head.append(_trunc_line(display_line))
                else:
                    tail.append((total_lines, _trunc_line(display_line)))
                    if len(mid_err_candidates) < MAX_ERR_LINES + tail_limit:
                        if ERR_RE.search(display_line):
                            mid_err_candidates.append((total_lines, f"L{total_lines}: {display_line[:220]}"))
            else:
                # Continuation chunk of an oversized (>128 KB) newline-free line: already spilled verbatim.
                deduper.overflowed = True
            prev_ended_nl = chunk_ended_nl
        proc.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if spill_fh is not None:
            try:
                spill_fh.close()
            except OSError:
                pass

    if timed_out.is_set():
        if log_path and os.path.exists(log_path):
            try:
                os.remove(log_path)
            except OSError:
                pass
        if max_chars > 0 and recent_raw_tail:
            partial = "".join(recent_raw_tail)
            sys.stdout.write(partial[-max_chars:])
        print(f"\n[run_bounded] Command timed out after {args.timeout}s", file=sys.stderr)
        return 124

    rc = proc.returncode if proc.returncode is not None else 0

    if not spilled:
        sys.stdout.write("".join(raw_chunks))
        return rc

    deduped_text = deduper.finish(ended_with_nl=ended_with_nl)
    if deduped_text is not None:
        if log_path and os.path.exists(log_path):
            try:
                os.remove(log_path)
            except OSError:
                pass
        if rc != 0 and args.error_context > 0:
            dedup_snips = _extract_error_snippets(deduped_text.splitlines(), radius=max(0, args.error_context))
            if dedup_snips:
                snip_block = "\n--- ERROR SOURCE SNIPPETS ---\n" + "\n".join(dedup_snips) + "\n"
                if len(deduped_text) + len(snip_block) <= summary_budget:
                    deduped_text = deduped_text.rstrip("\n") + snip_block
        sys.stdout.write(deduped_text)
        return rc

    tail_items = list(tail)
    tail_start_line = tail_items[0][0] if tail_items else total_lines + 1
    tail_lines = [txt for _, txt in tail_items]
    mid_errors = [txt for lineno, txt in mid_err_candidates if lineno < tail_start_line][:MAX_ERR_LINES]
    err_snippets = (_extract_error_snippets(mid_errors + tail_lines + head, radius=max(0, args.error_context)) if rc != 0 and args.error_context > 0 else [])

    header = (
        f"[run_bounded] Output spilled to {log_path} "
        f"({total_lines} lines, {total_chars:,} chars, exit={rc})"
    )

    def _render(h: list[str], errs: list[str], snips: list[str], t: list[str], t_start_line: int) -> str:
        parts = [header, f"--- HEAD (lines 1-{len(h)}) ---", *h]
        if errs:
            parts.extend([f"--- EXTRACTED ERRORS/PANICS IN MIDDLE ({len(errs)} shown) ---", *errs])
        if snips:
            parts.extend(["--- ERROR SOURCE SNIPPETS ---", *snips])
        if t:
            parts.extend([f"--- TAIL (lines {t_start_line}-{total_lines}) ---", *t])
        return "\n".join(parts) + "\n"

    shown_tail_start_line = tail_start_line
    rendered = _render(head, mid_errors, err_snippets, tail_lines, shown_tail_start_line)
    while len(rendered) > summary_budget and (len(head) > 1 or len(tail_lines) > 1):
        if len(head) >= len(tail_lines) and len(head) > 1:
            head.pop()
        elif len(tail_lines) > 1:
            tail_lines.pop(0)
            shown_tail_start_line += 1
        rendered = _render(head, mid_errors, err_snippets, tail_lines, shown_tail_start_line)
    while len(rendered) > summary_budget and err_snippets:
        err_snippets.clear()
        rendered = _render(head, mid_errors, err_snippets, tail_lines, shown_tail_start_line)
    while len(rendered) > summary_budget and mid_errors:
        mid_errors.pop()
        rendered = _render(head, mid_errors, err_snippets, tail_lines, shown_tail_start_line)
    if len(rendered) > summary_budget:
        suffix = "... [truncated]\n"
        rendered = rendered[: max(0, summary_budget - len(suffix))] + suffix

    sys.stdout.write(rendered)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
