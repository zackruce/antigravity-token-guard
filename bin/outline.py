"""Fast [start-end] symbol & structure outliner to map large files in ~150 tokens instead of full reads.

Supports:
  - Python (.py): AST with exact start-end lines (walks top-level if/try/with blocks, includes posonly/kwonly args)
  - Rust (.rs): brace-depth & impl-block aware symbol spans
  - TS / TSX / JS / JSX / Go: brace-depth aware symbol spans
  - C / C++ / C# / Java / Kotlin (.c/.h/.cpp/.hpp/.cc/.cs/.java/.kt): brace-depth symbol spans
  - Shell & PowerShell (.sh/.bash/.zsh/.ps1/.psm1): function & section spans
  - SQL (.sql): CREATE TABLE/VIEW/INDEX/FUNCTION/PROCEDURE/TRIGGER spans
  - JSON (.json): top-level key line spans, type/count, and byte size
  - JSONL (.jsonl): line count, byte size, first/last record schema & keys
  - YAML (.yml/.yaml) & TOML (.toml): top-level section/key spans
  - Diff / Patch (.diff/.patch): per-file [Lstart-Lend] hunks with +added/-removed counts
  - Logs (.log): error/warning/panic cluster line numbers & summary
  - Markdown (.md): heading #..### section spans
  - Multi-file support, --filter <substr>, --max <N>, and --json
"""

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys

FAST_OUTLINE_MIN_BYTES = 8192
FAST_OUTLINE_EXTS = frozenset({
    ".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".go",
    ".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".java", ".kt",
    ".sh", ".bash", ".zsh", ".md", ".sql",
})
_FAST_BIN_CACHE: tuple[tuple[str, str, str], str | None] | None = None
_FAST_SYM_RANGE_RE = re.compile(r"^\[L(\d+)-L(\d+)\]\s+\S+\s+(.+)$")
_FAST_SYM_SINGLE_RE = re.compile(r"^\[L(\d+)\]\s+\S+\s+(.+)$")
_FAST_PLAIN_SYM_RE = re.compile(r"^L(\d+)(?:-L(\d+))?:\s*(.+)$")


def _find_atg_fast_bin() -> str | None:
    global _FAST_BIN_CACHE
    env_bin = (os.environ.get("ATG_FAST_BIN") or "").strip()
    env_path = os.environ.get("PATH") or ""
    env_home = (os.environ.get("GEMINI_HOME") or "").strip()
    cache_key = (env_bin, env_path, env_home)
    if _FAST_BIN_CACHE is not None and _FAST_BIN_CACHE[0] == cache_key:
        return _FAST_BIN_CACHE[1]

    found: str | None = None
    if env_bin and os.path.isfile(env_bin):
        found = env_bin
    else:
        names = ("atg-fast.exe", "atg-fast") if os.name == "nt" else ("atg-fast", "atg-fast.exe")
        for name in names:
            hit = shutil.which(name)
            if hit:
                found = hit
                break
        if found is None:
            g_home = os.path.abspath(os.path.expanduser(env_home or os.path.join(os.path.expanduser("~"), ".gemini")))
            atg_home = os.path.join(os.path.expanduser("~"), ".antigravity-token-guard", "bin")
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            search_dirs = (
                os.path.join(g_home, "bin"),
                atg_home,
                os.path.join(repo_root, "crates", "atg-fast", "target", "release"),
            )
            for base in search_dirs:
                for name in names:
                    cand = os.path.join(base, name)
                    if os.path.isfile(cand):
                        found = cand
                        break
                if found is not None:
                    break
    _FAST_BIN_CACHE = (cache_key, found)
    return found


def _parse_atg_fast_items(raw_out: str) -> list[str]:
    items: list[str] = []
    for line in raw_out.splitlines():
        s = line.strip()
        if not s or s.startswith("===") or s.startswith("[truncated"):
            continue
        m = _FAST_SYM_RANGE_RE.match(s)
        if m:
            items.append(f"L{m.group(1)}-L{m.group(2)}: {m.group(3).strip()}")
            continue
        m = _FAST_SYM_SINGLE_RE.match(s)
        if m:
            items.append(f"L{m.group(1)}-L{m.group(1)}: {m.group(2).strip()}")
            continue
        m = _FAST_PLAIN_SYM_RE.match(s)
        if m:
            if m.group(2):
                items.append(f"L{m.group(1)}-L{m.group(2)}: {m.group(3).strip()}")
            else:
                items.append(f"L{m.group(1)}: {m.group(3).strip()}")
    return items


def _try_atg_fast_outline(path: str, timeout_s: float = 0.25) -> str | None:
    """Delegate large-file outlining to native `atg-fast` with strict timeout and fail-open fallback."""
    use_fast = (os.environ.get("ATG_USE_FAST") or "1").strip().lower()
    if use_fast in ("0", "false", "no", "off"):
        return None
    exe = _find_atg_fast_bin()
    if not exe:
        return None
    abs_path = os.path.abspath(path)
    parent_dir = os.path.dirname(abs_path) or os.getcwd()
    basename = os.path.basename(abs_path)
    payload = json.dumps({"files": [{"path": basename}], "mode": "outline"})
    try:
        proc = subprocess.run(
            [exe, "outline", "--cwd", parent_dir, "--json", payload],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    if not out or not _parse_atg_fast_items(out):
        return None
    return out


def _strip_comments_and_strings(
    line: str,
    in_block_comment: bool,
    single_quote_strings: bool = False,
    hash_comments: bool = False,
) -> tuple[str, bool]:
    """Strip //, /* */, optional # comments and quoted strings for accurate brace counting."""
    out: list[str] = []
    i = 0
    n = len(line)
    quotes = ('"', "`", "'") if single_quote_strings else ('"', "`")
    while i < n:
        if in_block_comment:
            end = line.find("*/", i)
            if end == -1:
                return "".join(out), True
            in_block_comment = False
            i = end + 2
            continue
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if hash_comments and ch == "#":
            break
        if ch in quotes:
            quote = ch
            i += 1
            while i < n:
                if line[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if line[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "'":
            if i + 2 < n and line[i + 2] == "'":
                i += 3
                continue
            if i + 3 < n and line[i + 1] == "\\" and line[i + 3] == "'":
                i += 4
                continue
        out.append(ch)
        i += 1
    return "".join(out), in_block_comment


def _format_py_args(fn_args: ast.arguments) -> str:
    parts: list[str] = []
    posonly = getattr(fn_args, "posonlyargs", [])
    if posonly:
        parts.extend(a.arg for a in posonly)
        parts.append("/")
    parts.extend(a.arg for a in fn_args.args)
    if fn_args.vararg is not None:
        parts.append(f"*{fn_args.vararg.arg}")
    elif fn_args.kwonlyargs:
        parts.append("*")
    parts.extend(a.arg for a in fn_args.kwonlyargs)
    if fn_args.kwarg is not None:
        parts.append(f"**{fn_args.kwarg.arg}")
    return ", ".join(parts)


def outline_python(src: str) -> list[str]:
    tree = ast.parse(src)
    lines: list[str] = []

    def visit(node: ast.AST, indent: int = 0) -> None:
        pad = "  " * indent
        end = getattr(node, "end_lineno", getattr(node, "lineno", 1))
        if isinstance(node, ast.ClassDef):
            lines.append(f"L{node.lineno}-L{end}: {pad}class {node.name}")
            for child in node.body:
                visit(child, indent + 1)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            sig_args = _format_py_args(node.args)
            lines.append(f"L{node.lineno}-L{end}: {pad}{prefix} {node.name}({sig_args})")
        elif isinstance(node, ast.If):
            for child in node.body:
                visit(child, indent)
            for child in node.orelse:
                visit(child, indent)
        elif isinstance(node, ast.Try):
            for child in node.body:
                visit(child, indent)
            for handler in node.handlers:
                for child in handler.body:
                    visit(child, indent)
            for child in node.orelse:
                visit(child, indent)
            for child in node.finalbody:
                visit(child, indent)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for child in node.body:
                visit(child, indent)

    for item in tree.body:
        visit(item)
    return lines


RUST_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?(?:const\s+|async\s+)?"
    r"(?:(impl\b[^{;]*)|(fn\s+\w+[^{;]*)|(struct\s+\w+)|(enum\s+\w+)|(trait\s+\w+)|(mod\s+\w+)|(macro_rules!\s+\w+))"
)

JS_TS_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:(class\s+\w+)|(interface\s+\w+)|(type\s+\w+\s*=)|(function\s+\w+\s*\([^)]*\))|(const\s+\w+\s*=\s*(?:async\s*)?\([^)]*\)\s*=>))"
)

JS_TS_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|readonly|static|abstract|override|async|get|set)\s+)*"
    r"([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::\s*[^{;=]+)?\s*\{"
)

JS_TS_CONTROL_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "else", "do", "try", "finally",
    "return", "throw", "new", "typeof", "delete", "void", "yield", "await",
    "case", "default", "with", "function", "class",
})

GO_DECL_RE = re.compile(
    r"^(?:(func\s+(?:\([^)]+\)\s*)?\w+\s*\([^)]*\))|(type\s+\w+\s+(?:struct|interface)))"
)

C_LIKE_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|final|inline|extern|abstract|sealed|async|const|constexpr)\s+)*"
    r"(?:(class\s+\w+)|(struct\s+\w+)|(interface\s+\w+)|(enum\s+\w+)|(namespace\s+[\w:]+)|([\w:<>*&]+\s+\w+\s*\([^;)]*\)\s*(?:const\s*)?(?:\{|$)))"
)

SHELL_DECL_RE = re.compile(
    r"^\s*(?:(function\s+[A-Za-z_][\w-]*\s*(?:\([^)]*\))?)|([A-Za-z_][\w-]*\s*\(\s*\)\s*\{))"
)

SQL_DECL_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+|UNIQUE\s+|MATERIALIZED\s+)?"
    r"(TABLE|VIEW|INDEX|FUNCTION|PROCEDURE|TRIGGER|SCHEMA|TYPE)\s+(?:IF\s+NOT\s+EXISTS\s+)?([^\s(;]+)",
    re.IGNORECASE,
)

NON_CODE_FALLBACK_SKIP_EXTS = frozenset({
    ".txt", ".md", ".rst", ".csv", ".tsv", ".json", ".jsonl",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".diff", ".patch", ".log",
})


def _outline_brace_lang(
    lines: list[str],
    decl_re: re.Pattern,
    track_impl: bool = False,
    single_quote_strings: bool = False,
    hash_comments: bool = False,
    class_method_re: re.Pattern | None = None,
    method_excluded_names: frozenset[str] = frozenset(),
) -> list[str]:
    results: list[tuple[int, int, str]] = []
    open_blocks: list[tuple[int, int, str, bool, int]] = []
    pending: tuple[int, str, bool] | None = None
    depth = 0
    in_block_comment = False

    for idx, raw in enumerate(lines, 1):
        clean, in_block_comment = _strip_comments_and_strings(
            raw,
            in_block_comment,
            single_quote_strings=single_quote_strings,
            hash_comments=hash_comments,
        )
        clean_stripped = clean.strip()
        m = decl_re.match(clean) if clean_stripped else None
        is_method_match = False
        if not m and class_method_re is not None and clean_stripped and open_blocks:
            # Match class methods only when directly inside an enclosing class body
            enclosing_class = next((b for b in reversed(open_blocks) if b[3]), None)
            if enclosing_class is not None and depth == enclosing_class[0]:
                mm = class_method_re.match(clean)
                if mm and mm.group(1) not in method_excluded_names:
                    m = mm
                    is_method_match = True

        if m:
            sig = " ".join(clean_stripped.split())
            sig = re.sub(r"\s*\{.*$", "", sig)[:95]
            is_impl = track_impl and (not is_method_match) and bool(m.group(1))
            if pending is None:
                impl_ctx = next((b[2] for b in reversed(open_blocks) if b[3]), "")
                label = f"[{impl_ctx}] {sig}" if (impl_ctx and not is_impl) else sig
                pending = (idx, label, is_impl)

        opens = clean.count("{")
        closes = clean.count("}")

        if pending is not None:
            if opens > 0:
                p_start, p_label, p_impl = pending
                res_idx = len(results)
                results.append((p_start, p_start, p_label))
                open_blocks.append((depth + 1, p_start, p_label, p_impl, res_idx))
                pending = None
            elif ";" in clean:
                p_start, p_label, _ = pending
                results.append((p_start, idx, p_label))
                pending = None

        depth = max(0, depth + opens - closes)

        while open_blocks and depth < open_blocks[-1][0]:
            _, b_start, b_label, _, r_idx = open_blocks.pop()
            results[r_idx] = (b_start, idx, b_label)

    total = len(lines)
    for _, b_start, b_label, _, r_idx in open_blocks:
        results[r_idx] = (b_start, total, b_label)

    return [f"L{s}-L{e}: {lbl}" for s, e, lbl in results]


def outline_sql(lines: list[str]) -> list[str]:
    entries: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        m = SQL_DECL_RE.match(line)
        if m:
            entries.append((idx, f"CREATE {m.group(1).upper()} {m.group(2)}"))
    out: list[str] = []
    total = len(lines)
    for i, (start, label) in enumerate(entries):
        end = (entries[i + 1][0] - 1) if i + 1 < len(entries) else total
        # Shrink end to the semicolon terminating the statement when possible
        for k in range(start - 1, end):
            if ";" in lines[k]:
                end = k + 1
                break
        out.append(f"L{start}-L{end}: {label}")
    return out


def outline_markdown(lines: list[str]) -> list[str]:
    headings: list[tuple[int, int, str]] = []
    fence_char = ""
    fence_len = 0
    fence_open_re = re.compile(r"^\s*(`{3,}|~{3,})")
    for idx, line in enumerate(lines, 1):
        if fence_char:
            if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line):
                fence_char = ""
                fence_len = 0
            continue
        fm = fence_open_re.match(line)
        if fm:
            marker = fm.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            continue
        m = re.match(r"^(#{1,3})\s+(.+)$", line)
        if m:
            headings.append((idx, len(m.group(1)), line.strip()[:100]))
    out: list[str] = []
    total = len(lines)
    for i, (start, lvl, text) in enumerate(headings):
        end = total
        for j in range(i + 1, len(headings)):
            if headings[j][1] <= lvl:
                end = headings[j][0] - 1
                break
        out.append(f"L{start}-L{end}: {text}")
    return out


def outline_json(lines: list[str]) -> list[str]:
    """Map top-level JSON keys with exact [start-end] lines and byte sizes (fast streaming scan)."""
    key_re = re.compile(r'^\s{1,4}"([^"]+)"\s*:\s*(.*)$')
    entries: list[tuple[int, str, str]] = []
    depth = 0
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if depth == 1:
            m = key_re.match(line)
            if m:
                val_head = m.group(2).strip()
                kind = "object" if val_head.startswith("{") else "array" if val_head.startswith("[") else "value"
                entries.append((idx, m.group(1), kind))
        in_str = False
        esc = False
        for ch in stripped:
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch in "{[":
                    depth += 1
                elif ch in "}]":
                    depth = max(0, depth - 1)

    if not entries:
        return [f"L1-L{len(lines)}: (root JSON, {sum(len(l) + 1 for l in lines) / 1024:.1f} KB)"]

    out: list[str] = []
    total = len(lines)
    for i, (start, key, kind) in enumerate(entries):
        end = (entries[i + 1][0] - 1) if i + 1 < len(entries) else total
        nbytes = sum(len(lines[k]) + 1 for k in range(start - 1, min(end, total)))
        size_str = f"{nbytes / 1024:.1f} KB" if nbytes >= 1024 else f"{nbytes} B"
        out.append(f'L{start}-L{end}: "{key}" ({kind}, {size_str})')
    return out


def outline_jsonl(lines: list[str]) -> list[str]:
    non_empty = [(i, l) for i, l in enumerate(lines, 1) if l.strip()]
    if not non_empty:
        return ["(empty JSONL)"]
    out: list[str] = []
    sample_indices = [0, len(non_empty) - 1] if len(non_empty) > 1 else [0]
    for si in sample_indices:
        lineno, raw = non_empty[si]
        tag = "first" if si == 0 else "last"
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                keys = list(obj.keys())[:10]
                out.append(f"L{lineno}: ({tag} record, {len(raw)} B) keys={keys}")
            else:
                out.append(f"L{lineno}: ({tag} record, {len(raw)} B) type={type(obj).__name__}")
        except Exception:
            out.append(f"L{lineno}: ({tag} line, {len(raw)} B) non-JSON")
    return out


def outline_yaml(lines: list[str]) -> list[str]:
    key_re = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(.*)$")
    entries: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        if line.startswith("#") or not line.strip():
            continue
        m = key_re.match(line)
        if m:
            entries.append((idx, m.group(1)))
    out: list[str] = []
    total = len(lines)
    for i, (start, key) in enumerate(entries):
        end = (entries[i + 1][0] - 1) if i + 1 < len(entries) else total
        out.append(f"L{start}-L{end}: {key}")
    return out


def outline_toml(lines: list[str]) -> list[str]:
    sec_re = re.compile(r"^\s*(\[\[?[^\]]+\]\]?)\s*$")
    entries: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        m = sec_re.match(line)
        if m:
            entries.append((idx, m.group(1)))
    out: list[str] = []
    total = len(lines)
    for i, (start, sec) in enumerate(entries):
        end = (entries[i + 1][0] - 1) if i + 1 < len(entries) else total
        out.append(f"L{start}-L{end}: {sec}")
    return out


def outline_diff(lines: list[str]) -> list[str]:
    """Map unified diff files with [Lstart-Lend] and +added/-removed line counts."""
    files: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        if line.startswith("diff --git "):
            files.append((idx, line[11:].strip()))
        elif line.startswith("+++ ") and (not files or idx - files[-1][0] > 4):
            files.append((idx, line[4:].strip()))
    out: list[str] = []
    total = len(lines)
    for i, (start, label) in enumerate(files):
        end = (files[i + 1][0] - 1) if i + 1 < len(files) else total
        adds = sum(1 for k in range(start - 1, end) if lines[k].startswith("+") and not lines[k].startswith("+++"))
        dels = sum(1 for k in range(start - 1, end) if lines[k].startswith("-") and not lines[k].startswith("---"))
        out.append(f"L{start}-L{end}: {label} (+{adds}/-{dels})")
    return out


LOG_ERR_RE = re.compile(r"(?i)\b(error(?:\[E\d+\])?:|panicked at|FAIL(?:ED)?|traceback|exception:|fatal:|warn(?:ing)?:)")


def outline_log(lines: list[str]) -> list[str]:
    out: list[str] = []
    for idx, line in enumerate(lines, 1):
        if LOG_ERR_RE.search(line):
            out.append(f"L{idx}: {line.strip()[:120]}")
    if not out and lines:
        out.append(f"L1-L{len(lines)}: (no error/warning/panic lines detected)")
    return out


def _build_outline_record(path: str, max_items: int = 120, filter_substr: str = "") -> dict | None:
    if not os.path.isfile(path):
        print(f"File not found: {path}", file=sys.stderr)
        return None
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    lines = src.splitlines()
    total_lines = len(lines)
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        size_bytes = len(src.encode("utf-8", errors="ignore"))
    size_kb = size_bytes / 1024.0
    ext = os.path.splitext(path)[1].lower()
    items: list[str] = []

    if size_bytes >= FAST_OUTLINE_MIN_BYTES and ext in FAST_OUTLINE_EXTS:
        fast_raw = _try_atg_fast_outline(path)
        if fast_raw:
            items = _parse_atg_fast_items(fast_raw)

    if items:
        pass
    elif ext == ".py":
        try:
            items = outline_python(src)
        except SyntaxError:
            pass
    elif ext == ".rs":
        items = _outline_brace_lang(lines, RUST_DECL_RE, track_impl=True)
    elif ext in (".ts", ".tsx", ".js", ".jsx"):
        items = _outline_brace_lang(
            lines,
            JS_TS_DECL_RE,
            track_impl=True,
            single_quote_strings=True,
            class_method_re=JS_TS_METHOD_RE,
            method_excluded_names=JS_TS_CONTROL_KEYWORDS,
        )
    elif ext == ".go":
        items = _outline_brace_lang(lines, GO_DECL_RE, track_impl=False)
    elif ext in (".c", ".h", ".cpp", ".hpp", ".cc", ".cs", ".java", ".kt"):
        items = _outline_brace_lang(lines, C_LIKE_DECL_RE, track_impl=False)
    elif ext in (".sh", ".bash", ".zsh", ".ps1", ".psm1"):
        items = _outline_brace_lang(
            lines, SHELL_DECL_RE, track_impl=False, single_quote_strings=True, hash_comments=True
        )
    elif ext == ".sql":
        items = outline_sql(lines)
    elif ext == ".md":
        items = outline_markdown(lines)
    elif ext == ".json":
        items = outline_json(lines)
    elif ext == ".jsonl":
        items = outline_jsonl(lines)
    elif ext in (".yml", ".yaml"):
        items = outline_yaml(lines)
    elif ext == ".toml":
        items = outline_toml(lines)
    elif ext in (".diff", ".patch"):
        items = outline_diff(lines)
    elif ext == ".log":
        items = outline_log(lines)

    if not items and ext not in NON_CODE_FALLBACK_SKIP_EXTS:
        pat = re.compile(r"^\s*(?:class|def|fn|func|function|interface|struct|export)\b.*")
        for idx, line in enumerate(lines, 1):
            if pat.match(line):
                items.append(f"L{idx}: {line.strip()[:100]}")

    total_symbols = len(items)
    if filter_substr:
        needle = filter_substr.lower()
        items = [it for it in items if needle in it.lower()]

    max_items = max(0, max_items)
    return {
        "path": path,
        "total_lines": total_lines,
        "size_kb": round(size_kb, 1),
        "total_symbols": total_symbols,
        "matched_symbols": len(items),
        "items": items[:max_items],
        "omitted": max(0, len(items) - max_items),
    }


def outline_file(path: str, max_items: int = 120, filter_substr: str = "", as_json: bool = False) -> int:
    rec = _build_outline_record(path, max_items=max_items, filter_substr=filter_substr)
    if rec is None:
        return 1
    if as_json:
        print(json.dumps(rec, indent=2))
        return 0
    filter_note = f", filter='{filter_substr}' -> {rec['matched_symbols']} matched" if filter_substr else ""
    print(f"{rec['path']} ({rec['total_lines']} lines, {rec['size_kb']:.1f} KB, {rec['total_symbols']} symbols{filter_note})")
    for item in rec["items"]:
        print(item)
    if rec["omitted"] > 0:
        print(f"... ({rec['omitted']} more symbols omitted; rerun with --filter <name>)")
    return 0


def _parse_symbol_spans(items: list[str]) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    pat = re.compile(r"^L(\d+)-L(\d+):\s*(.+)$")
    for it in items:
        m = pat.match(it)
        if m:
            spans.append((int(m.group(1)), int(m.group(2)), m.group(3).strip()))
    return spans


def outline_git_diff(rev: str = "", cached: bool = False, cwd: str = "", filter_substr: str = "", max_items: int = 120) -> dict:
    """Run git diff and map each changed hunk to its enclosing local symbol & exact lines."""
    work_dir = os.path.abspath(cwd) if cwd else os.getcwd()
    repo_root = work_dir
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=work_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
        if top.returncode == 0:
            resolved_root = top.stdout.decode("utf-8", errors="replace").strip()
            if resolved_root and os.path.isdir(resolved_root):
                repo_root = resolved_root
    except (OSError, subprocess.SubprocessError):
        pass

    cmd = ["git", "diff", "-U0"]
    if cached:
        cmd.append("--cached")
    if rev:
        cmd.append(rev)
    proc = subprocess.run(cmd, cwd=work_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(err or f"git diff exited with {proc.returncode}")

    diff_text = proc.stdout.decode("utf-8", errors="replace")
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    files_out: list[dict] = []
    cur_file = ""
    cur_hunks: list[tuple[int, int, bool]] = []
    cur_adds = 0
    cur_dels = 0
    cur_deleted = False

    def _flush() -> None:
        if not cur_file:
            return
        full_p = os.path.join(repo_root, cur_file)
        is_deleted = cur_deleted or not os.path.isfile(full_p)
        spans: list[tuple[int, int, str]] = []
        if not is_deleted:
            rec = _build_outline_record(full_p, max_items=500)
            if rec:
                spans = _parse_symbol_spans(rec["items"])
        syms: list[str] = []
        seen_s: set[str] = set()
        hunk_labels: list[str] = []
        if is_deleted:
            syms.append("(deleted file)")
            hunk_labels.append("(deleted)")
        else:
            for h_start, h_end, is_del_hunk in cur_hunks:
                hunk_labels.append(f"L{h_start} (del)" if is_del_hunk else f"L{h_start}-L{h_end}")
                probe_start = max(1, h_start)
                probe_end = max(probe_start, h_end)
                matched: list[str] = []
                for s_l, e_l, lbl in spans:
                    if s_l <= probe_end and e_l >= probe_start:
                        matched.append(f"L{s_l}-L{e_l}: {lbl}")
                if matched:
                    for entry in matched:
                        if entry not in seen_s:
                            seen_s.add(entry)
                            syms.append(entry)
                else:
                    fallback = f"L{probe_start} (deletion)" if is_del_hunk else f"L{h_start}-L{h_end}"
                    if fallback not in seen_s:
                        seen_s.add(fallback)
                        syms.append(fallback)
        files_out.append({
            "file": cur_file,
            "deleted": is_deleted,
            "adds": cur_adds,
            "dels": cur_dels,
            "hunks": hunk_labels,
            "symbols": syms,
        })

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _flush()
            cur_file = line.split(" b/", 1)[1].strip() if " b/" in line else ""
            cur_hunks = []
            cur_adds = 0
            cur_dels = 0
            cur_deleted = False
        elif line.startswith("deleted file mode ") or line.strip() == "+++ /dev/null":
            cur_deleted = True
        elif line.startswith("@@ "):
            hm = hunk_re.match(line)
            if hm:
                st = int(hm.group(1))
                cnt = int(hm.group(2)) if hm.group(2) is not None else 1
                if cnt == 0:
                    cur_hunks.append((st, st, True))
                else:
                    cur_hunks.append((st, st + cnt - 1, False))
        elif line.startswith("+") and not line.startswith("+++"):
            cur_adds += 1
        elif line.startswith("-") and not line.startswith("---"):
            cur_dels += 1
    _flush()
    if filter_substr:
        needle = filter_substr.lower()
        files_out = [f for f in files_out if needle in f["file"].lower() or any(needle in s.lower() for s in f["symbols"])]
    return {"mode": "git_diff", "cwd": work_dir, "repo_root": repo_root, "rev": rev, "cached": cached, "total_files": len(files_out), "files": files_out[:max_items], "omitted": max(0, len(files_out) - max_items)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Fast [start-end] symbol & structure outliner")
    parser.add_argument("file_paths", nargs="*", help="Path(s) to source, shell, SQL, markdown, JSON, YAML, TOML, diff, or log files")
    parser.add_argument("--git-diff", nargs="?", const="", default=None, metavar="REV", help="Outline live git diff hunks mapped to enclosing symbols")
    parser.add_argument("--cached", action="store_true", help="With --git-diff, inspect staged changes")
    parser.add_argument("--cwd", default="", help="With --git-diff, repository directory (default: cwd)")
    parser.add_argument("--filter", "-f", default="", help="Case-insensitive symbol substring filter")
    parser.add_argument("--max", "-m", type=int, default=120, help="Maximum symbols to print per file")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    args = parser.parse_args()

    if args.git_diff is not None:
        try:
            res = outline_git_diff(rev=args.git_diff, cached=args.cached, cwd=args.cwd, filter_substr=args.filter, max_items=max(1, args.max))
        except Exception as exc:
            print(f"git diff outline failed: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        if not res["files"]:
            print("(no git diff changes)")
            return 0
        for f in res["files"]:
            print(f"{f['file']} (+{f['adds']}/-{f['dels']})")
            for sym in f["symbols"][:12]:
                print(f"  {sym}")
        return 0

    if not args.file_paths:
        parser.print_usage(sys.stderr)
        return 2

    if len(args.file_paths) == 1:
        return outline_file(args.file_paths[0], max_items=args.max, filter_substr=args.filter, as_json=args.json)

    records = []
    rc = 0
    for fp in args.file_paths:
        rec = _build_outline_record(fp, max_items=args.max, filter_substr=args.filter)
        if rec is None:
            rc = 1
            continue
        records.append(rec)

    if args.json:
        print(json.dumps(records, indent=2))
        return rc

    for i, rec in enumerate(records):
        if i > 0:
            print()
        filter_note = f", filter='{args.filter}' -> {rec['matched_symbols']} matched" if args.filter else ""
        print(f"{rec['path']} ({rec['total_lines']} lines, {rec['size_kb']:.1f} KB, {rec['total_symbols']} symbols{filter_note})")
        for item in rec["items"]:
            print(item)
        if rec["omitted"] > 0:
            print(f"... ({rec['omitted']} more symbols omitted; rerun with --filter <name>)")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
