use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::UNIX_EPOCH;

use regex::Regex;
use serde::Deserialize;

use crate::budget::{allocate_water_fill, truncate_utf8, write_spill, DEFAULT_INLINE_BUDGET};
use crate::path_guard::{resolve_confined_dir, resolve_confined_path};

pub const MAX_OUTLINE_BYTES: u64 = 2 * 1024 * 1024;
const MAX_SIGNATURE_LINES: usize = 25;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OutlineRequest {
    pub files: Vec<OutlineFileSpec>,
    #[serde(default)]
    pub mode: Option<String>, // "outline" (default) | "skeleton"
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub cwd: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OutlineFileSpec {
    pub path: String,
    #[serde(default)]
    pub symbols: Option<Vec<String>>,
    #[serde(default)]
    pub line_ranges: Option<Vec<String>>, // e.g. ["1-40", "100-140"]
    #[serde(default)]
    pub mode: Option<String>,
}

#[derive(Clone, Debug)]
struct SymbolEntry {
    name: String,
    kind: &'static str,
    signature: String,
    start_line: usize, // 1-based
    end_line: usize,   // 1-based inclusive
}

#[derive(Clone)]
struct CachedOutline {
    mtime_nanos: u128,
    size: u64,
    total_lines: usize,
    symbols: Vec<SymbolEntry>,
}

fn outline_cache() -> &'static Mutex<HashMap<PathBuf, CachedOutline>> {
    static CACHE: OnceLock<Mutex<HashMap<PathBuf, CachedOutline>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

struct LangPatterns {
    py: Regex,
    rust: Regex,
    js: Regex,
    go: Regex,
    clike: Regex,
    sh: Regex,
    md: Regex,
    sql: Regex,
}

fn patterns() -> &'static LangPatterns {
    static PATS: OnceLock<LangPatterns> = OnceLock::new();
    PATS.get_or_init(|| LangPatterns {
        py: Regex::new(r"^(\s*)(async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)").unwrap(),
        rust: Regex::new(
            r"^(\s*)(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+|extern\s+)*(fn|struct|enum|trait|impl|mod|type|macro_rules!)\s+([A-Za-z_][A-Za-z0-9_<>:]*)",
        )
        .unwrap(),
        js: Regex::new(
            r"^(\s*)(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?(function|class|interface|type|enum|const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
        )
        .unwrap(),
        go: Regex::new(r"^(\s*)(func|type|const|var)\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)").unwrap(),
        clike: Regex::new(
            r"^(\s*)(?:public|private|protected|internal|static|final|abstract|override|virtual|async|inline|extern|suspend|\s)*\b(class|struct|interface|enum|record|namespace|fun|void|int|bool|string|auto)\s+([A-Za-z_][A-Za-z0-9_]*)",
        )
        .unwrap(),
        sh: Regex::new(r"^(\s*)(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\s*\)\s*\{").unwrap(),
        md: Regex::new(r"^(#{1,6})\s+(.+)$").unwrap(),
        sql: Regex::new(r#"(?i)^\s*create\s+(?:or\s+replace\s+)?(table|view|function|procedure|index|trigger)\s+(?:if\s+not\s+exists\s+)?([A-Za-z0-9_."`]+)"#).unwrap(),
    })
}

fn find_brace_end(lines: &[&str], start_idx: usize) -> usize {
    let mut depth: i32 = 0;
    let mut saw_open = false;
    for (offset, line) in lines[start_idx..].iter().enumerate() {
        for ch in line.chars() {
            if ch == '{' {
                depth += 1;
                saw_open = true;
            } else if ch == '}' {
                depth -= 1;
                if saw_open && depth <= 0 {
                    return start_idx + offset + 1;
                }
            }
        }
        if !saw_open {
            let trimmed = line.trim();
            if trimmed.ends_with(';') {
                return start_idx + offset + 1;
            }
            if offset > 0 && trimmed.is_empty() {
                return start_idx + 1;
            }
            if offset >= MAX_SIGNATURE_LINES {
                return start_idx + 1;
            }
        }
    }
    lines.len()
}

fn find_indent_end(lines: &[&str], start_idx: usize, base_indent: usize) -> usize {
    let mut last_non_empty = start_idx + 1;
    for (offset, line) in lines[start_idx + 1..].iter().enumerate() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let indent = line.len() - line.trim_start_matches([' ', '\t']).len();
        if indent <= base_indent {
            return last_non_empty;
        }
        last_non_empty = start_idx + 1 + offset + 1;
    }
    last_non_empty
}

fn extract_symbols(ext: &str, text: &str) -> Vec<SymbolEntry> {
    let p = patterns();
    let lines: Vec<&str> = text.lines().collect();
    let mut symbols = Vec::new();

    match ext {
        "py" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.py.captures(line) {
                    let indent = cap[1].len();
                    let kind = if cap[2].contains("class") {
                        "class"
                    } else {
                        "def"
                    };
                    let name = cap[3].to_string();
                    let end_line = find_indent_end(&lines, i, indent);
                    symbols.push(SymbolEntry {
                        name,
                        kind,
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "rs" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.rust.captures(line) {
                    let kind_str = &cap[2];
                    let kind = match kind_str {
                        "fn" => "fn",
                        "struct" => "struct",
                        "enum" => "enum",
                        "trait" => "trait",
                        "impl" => "impl",
                        "mod" => "mod",
                        "type" => "type",
                        _ => "macro",
                    };
                    let name = cap[3].to_string();
                    let end_line = if line.trim_end().ends_with(';') {
                        i + 1
                    } else {
                        find_brace_end(&lines, i)
                    };
                    symbols.push(SymbolEntry {
                        name,
                        kind,
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "js" | "jsx" | "ts" | "tsx" | "mjs" | "cjs" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.js.captures(line) {
                    let kw = &cap[2];
                    // Skip plain local const/let unless it looks like a function or exported symbol
                    if matches!(kw, "const" | "let" | "var")
                        && !line.trim_start().starts_with("export")
                        && !line.contains("=>")
                        && !line.contains("function")
                    {
                        continue;
                    }
                    let name = cap[3].to_string();
                    let can_have_block = matches!(kw, "function" | "class" | "interface" | "enum")
                        || line.contains('{')
                        || line.contains('(')
                        || line.contains("=>");
                    let end_line = if can_have_block && !line.trim_end().ends_with(';') {
                        find_brace_end(&lines, i)
                    } else {
                        i + 1
                    };
                    let kind = match kw {
                        "class" => "class",
                        "interface" => "interface",
                        "type" => "type",
                        "enum" => "enum",
                        "function" => "fn",
                        _ => "const",
                    };
                    symbols.push(SymbolEntry {
                        name,
                        kind,
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "go" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.go.captures(line) {
                    let kw = &cap[2];
                    let name = cap[3].to_string();
                    let end_line = if matches!(kw, "func" | "type") || line.contains('{') {
                        find_brace_end(&lines, i)
                    } else {
                        i + 1
                    };
                    let kind = match kw {
                        "func" => "fn",
                        "type" => "type",
                        _ => "decl",
                    };
                    symbols.push(SymbolEntry {
                        name,
                        kind,
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "c" | "h" | "cc" | "cpp" | "hpp" | "cs" | "java" | "kt" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.clike.captures(line) {
                    let kw = &cap[2];
                    let name = cap[3].to_string();
                    if matches!(name.as_str(), "if" | "for" | "while" | "switch" | "return") {
                        continue;
                    }
                    let end_line = if !line.trim_end().ends_with(';') {
                        find_brace_end(&lines, i)
                    } else {
                        i + 1
                    };
                    let kind = if kw == "class" { "class" } else { "sym" };
                    symbols.push(SymbolEntry {
                        name,
                        kind,
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "sh" | "bash" | "zsh" | "ps1" | "psm1" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.sh.captures(line) {
                    let name = cap[2].to_string();
                    let end_line = find_brace_end(&lines, i);
                    symbols.push(SymbolEntry {
                        name,
                        kind: "fn",
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line,
                    });
                }
            }
        }
        "md" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.md.captures(line) {
                    symbols.push(SymbolEntry {
                        name: cap[2].trim().to_string(),
                        kind: "h",
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line: i + 1,
                    });
                }
            }
        }
        "sql" => {
            for (i, line) in lines.iter().enumerate() {
                if let Some(cap) = p.sql.captures(line) {
                    symbols.push(SymbolEntry {
                        name: cap[2].to_string(),
                        kind: "sql",
                        signature: line.trim().to_string(),
                        start_line: i + 1,
                        end_line: i + 1,
                    });
                }
            }
        }
        "json" => {
            for (i, line) in lines.iter().enumerate() {
                if line.starts_with("  \"") && line.contains("\":") {
                    if let Some(end_q) = line[3..].find('"') {
                        let key = &line[3..3 + end_q];
                        symbols.push(SymbolEntry {
                            name: key.to_string(),
                            kind: "key",
                            signature: line.trim().to_string(),
                            start_line: i + 1,
                            end_line: i + 1,
                        });
                    }
                }
            }
        }
        "yml" | "yaml" | "toml" => {
            for (i, line) in lines.iter().enumerate() {
                let trimmed = line.trim();
                if trimmed.is_empty() || trimmed.starts_with('#') {
                    continue;
                }
                if !line.starts_with(' ') && !line.starts_with('\t') {
                    if trimmed.starts_with('[') && trimmed.ends_with(']') {
                        symbols.push(SymbolEntry {
                            name: trimmed.trim_matches(['[', ']']).to_string(),
                            kind: "sec",
                            signature: trimmed.to_string(),
                            start_line: i + 1,
                            end_line: i + 1,
                        });
                    } else if let Some(colon) = trimmed.find(':') {
                        let key = trimmed[..colon].trim();
                        if !key.is_empty() {
                            symbols.push(SymbolEntry {
                                name: key.to_string(),
                                kind: "key",
                                signature: trimmed.to_string(),
                                start_line: i + 1,
                                end_line: i + 1,
                            });
                        }
                    }
                }
            }
        }
        _ => {}
    }

    symbols
}

fn load_cached_symbols(path: &Path, text: &str) -> CachedOutline {
    let meta = fs::metadata(path).ok();
    let mtime_nanos = meta
        .as_ref()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let size = meta.as_ref().map(|m| m.len()).unwrap_or(text.len() as u64);

    if let Ok(cache) = outline_cache().lock() {
        if let Some(hit) = cache.get(path) {
            if hit.mtime_nanos == mtime_nanos && hit.size == size {
                return hit.clone();
            }
        }
    }

    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let total_lines = text.lines().count();
    let symbols = extract_symbols(&ext, text);
    let entry = CachedOutline {
        mtime_nanos,
        size,
        total_lines,
        symbols,
    };

    if let Ok(mut cache) = outline_cache().lock() {
        if cache.len() > 512 {
            cache.clear();
        }
        cache.insert(path.to_path_buf(), entry.clone());
    }
    entry
}

fn parse_range(raw: &str) -> Option<(usize, usize)> {
    let cleaned = raw.trim().trim_start_matches('L');
    if let Some((a, b)) = cleaned.split_once('-') {
        let start = a.trim().trim_start_matches('L').parse::<usize>().ok()?;
        let end = b.trim().trim_start_matches('L').parse::<usize>().ok()?;
        if start >= 1 && end >= start {
            return Some((start, end));
        }
    } else if let Ok(single) = cleaned.parse::<usize>() {
        if single >= 1 {
            return Some((single, single));
        }
    }
    None
}

fn format_one_file(cwd: &Path, spec: &OutlineFileSpec, default_mode: &str) -> String {
    let path = match resolve_confined_path(cwd, &spec.path) {
        Ok(p) => p,
        Err(e) => return format!("## {} [ERROR: {e}]\n", spec.path),
    };
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return format!("## {} [ERROR: {e}]\n", spec.path),
    };
    if !meta.is_file() {
        return format!("## {} [ERROR: not a regular file]\n", spec.path);
    }
    if meta.len() > MAX_OUTLINE_BYTES {
        return format!(
            "## {} [ERROR: file exceeds 2 MiB outline cap ({} bytes > {} bytes)]\n",
            spec.path,
            meta.len(),
            MAX_OUTLINE_BYTES
        );
    }
    let text = match fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) => return format!("## {} [ERROR: {e}]\n", spec.path),
    };
    let lines: Vec<&str> = text.lines().collect();
    let cached = load_cached_symbols(&path, &text);
    let mode = spec.mode.as_deref().unwrap_or(default_mode);

    let mut out = format!("## {} ({} lines)\n", spec.path, cached.total_lines);

    // 1. Explicit line ranges
    if let Some(ranges) = &spec.line_ranges {
        for r in ranges {
            if let Some((start, end)) = parse_range(r) {
                if lines.is_empty() {
                    out.push_str(&format!("--- L{start}-L{end} (file is empty) ---\n"));
                    continue;
                }
                if start > lines.len() {
                    out.push_str(&format!(
                        "--- L{start}-L{end} (out of range; file has {} lines) ---\n",
                        lines.len()
                    ));
                    continue;
                }
                let s = start.clamp(1, lines.len());
                let e = end.clamp(s, lines.len());
                out.push_str(&format!("--- L{s}-L{e} ---\n"));
                for idx in s..=e {
                    if let Some(line) = lines.get(idx - 1) {
                        out.push_str(&format!("{idx:4}| {line}\n"));
                    }
                }
            }
        }
    }

    // 2. Named symbol body extraction
    if let Some(want_syms) = &spec.symbols {
        for target in want_syms {
            let matched: Vec<&SymbolEntry> = cached
                .symbols
                .iter()
                .filter(|s| s.name == *target || s.name.ends_with(&format!("::{target}")))
                .collect();
            if matched.is_empty() {
                out.push_str(&format!("! symbol '{target}' not found\n"));
            } else {
                for sym in matched {
                    out.push_str(&format!(
                        "--- {} {} [L{}-L{}] ---\n",
                        sym.kind, sym.name, sym.start_line, sym.end_line
                    ));
                    for idx in sym.start_line..=sym.end_line.min(lines.len()) {
                        out.push_str(&format!("{idx:4}| {}\n", lines[idx - 1]));
                    }
                }
            }
        }
        return out;
    }

    if spec.line_ranges.is_some() {
        return out;
    }

    // 3. Outline or Skeleton mode
    if cached.symbols.is_empty() {
        out.push_str("(no structural symbols detected)\n");
        for (idx, line) in lines.iter().take(20).enumerate() {
            out.push_str(&format!("{:4}| {}\n", idx + 1, line));
        }
        return out;
    }

    if mode == "skeleton" {
        for sym in &cached.symbols {
            let span = sym.end_line.saturating_sub(sym.start_line);
            if span > 1 {
                out.push_str(&format!(
                    "L{}-L{}: {}  /* ... {} lines ... */\n",
                    sym.start_line, sym.end_line, sym.signature, span
                ));
            } else {
                out.push_str(&format!("L{}: {}\n", sym.start_line, sym.signature));
            }
        }
    } else {
        for sym in &cached.symbols {
            if sym.end_line > sym.start_line {
                out.push_str(&format!(
                    "[L{}-L{}] {:6} {}\n",
                    sym.start_line, sym.end_line, sym.kind, sym.signature
                ));
            } else {
                out.push_str(&format!(
                    "[L{}] {:6} {}\n",
                    sym.start_line, sym.kind, sym.signature
                ));
            }
        }
    }

    out
}

pub fn run_batch_outline(base_cwd: &Path, req: OutlineRequest) -> Result<String, String> {
    if req.files.is_empty() || req.files.len() > 12 {
        return Err("batch_outline requires between 1 and 12 files".into());
    }
    let cwd = resolve_confined_dir(base_cwd, req.cwd.as_deref())?;

    let default_mode = req.mode.as_deref().unwrap_or("outline");
    let max_bytes = req
        .max_bytes
        .unwrap_or(DEFAULT_INLINE_BUDGET)
        .clamp(512, DEFAULT_INLINE_BUDGET);

    let sections: Vec<String> = req
        .files
        .iter()
        .map(|spec| format_one_file(&cwd, spec, default_mode))
        .collect();

    let total_raw: usize = sections.iter().map(|s| s.len()).sum();
    if total_raw <= max_bytes {
        return Ok(sections.join("\n"));
    }

    let spill_note = match write_spill("outline", &sections.join("\n")) {
        Ok(p) => format!(
            "\n[truncated to {max_bytes}B; full outline: {}]",
            p.display()
        ),
        Err(_) => format!("\n[truncated to {max_bytes}B]"),
    };

    let avail = max_bytes.saturating_sub(spill_note.len() + sections.len() * 2);
    let demands: Vec<usize> = sections.iter().map(|s| s.len()).collect();
    let allocs = allocate_water_fill(avail, &demands);

    let mut out = String::with_capacity(max_bytes);
    for (sec, cap) in sections.iter().zip(allocs) {
        if sec.len() <= cap {
            out.push_str(sec);
        } else {
            out.push_str(truncate_utf8(sec, cap.saturating_sub(14)));
            out.push_str("\n...(capped)\n");
        }
        out.push('\n');
    }
    out.push_str(&spill_note);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_rust_and_python_symbols_and_slices() {
        let tmp = std::env::temp_dir().join(format!("atg_fast_outline_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        fs::write(
            tmp.join("demo.py"),
            "class Alpha:\n    def run(self):\n        return 1\n\ndef standalone(x):\n    return x + 1\n",
        )
        .unwrap();

        let out = run_batch_outline(
            &tmp,
            OutlineRequest {
                files: vec![OutlineFileSpec {
                    path: "demo.py".into(),
                    symbols: None,
                    line_ranges: None,
                    mode: None,
                }],
                mode: Some("outline".into()),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(out.contains("class Alpha"), "{out}");
        assert!(out.contains("def standalone"), "{out}");

        let body = run_batch_outline(
            &tmp,
            OutlineRequest {
                files: vec![OutlineFileSpec {
                    path: "demo.py".into(),
                    symbols: Some(vec!["standalone".into()]),
                    line_ranges: None,
                    mode: None,
                }],
                mode: None,
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(body.contains("return x + 1"), "{body}");

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn outlines_multiline_signatures_and_clamps_line_ranges() {
        let tmp = std::env::temp_dir().join(format!("atg_fast_outline_ml_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let rs_src = concat!(
            "pub fn long_signature(\n",
            "    a: usize,\n",
            "    b: usize,\n",
            "    c: usize,\n",
            "    d: usize,\n",
            "    e: usize,\n",
            ") -> usize\n",
            "where\n",
            "    usize: Copy,\n",
            "{\n",
            "    a + b + c + d + e\n",
            "}\n",
        );
        fs::write(tmp.join("multi.rs"), rs_src).unwrap();
        fs::write(tmp.join("empty.rs"), "").unwrap();

        let body = run_batch_outline(
            &tmp,
            OutlineRequest {
                files: vec![OutlineFileSpec {
                    path: "multi.rs".into(),
                    symbols: Some(vec!["long_signature".into()]),
                    line_ranges: None,
                    mode: None,
                }],
                mode: None,
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(body.contains("[L1-L12]"), "{body}");
        assert!(body.contains("a + b + c + d + e"), "{body}");

        // Clamped and out-of-range lineRanges
        let ranged = run_batch_outline(
            &tmp,
            OutlineRequest {
                files: vec![
                    OutlineFileSpec {
                        path: "multi.rs".into(),
                        symbols: None,
                        line_ranges: Some(vec!["10-999".into(), "50-100".into()]),
                        mode: None,
                    },
                    OutlineFileSpec {
                        path: "empty.rs".into(),
                        symbols: None,
                        line_ranges: Some(vec!["1-10".into()]),
                        mode: None,
                    },
                ],
                mode: None,
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(ranged.contains("--- L10-L12 ---"), "{ranged}");
        assert!(ranged.contains("out of range"), "{ranged}");
        assert!(ranged.contains("file is empty"), "{ranged}");
        assert!(!ranged.contains("L1-L0"), "{ranged}");

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn enforces_2mib_cap_and_workspace_confinement() {
        let base =
            std::env::temp_dir().join(format!("atg_fast_outline_sec_{}", std::process::id()));
        let ws = base.join("ws");
        let outside = base.join("outside");
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&ws).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(outside.join("secret.txt"), "top-secret").unwrap();
        fs::write(
            ws.join("huge.txt"),
            vec![b'a'; (MAX_OUTLINE_BYTES as usize) + 128],
        )
        .unwrap();

        let res = run_batch_outline(
            &ws,
            OutlineRequest {
                files: vec![
                    OutlineFileSpec {
                        path: "huge.txt".into(),
                        symbols: None,
                        line_ranges: None,
                        mode: None,
                    },
                    OutlineFileSpec {
                        path: "../outside/secret.txt".into(),
                        symbols: None,
                        line_ranges: None,
                        mode: None,
                    },
                ],
                mode: None,
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(res.contains("exceeds 2 MiB outline cap"), "{res}");
        assert!(res.contains("escapes workspace root"), "{res}");
        assert!(!res.contains("top-secret"), "{res}");

        let _ = fs::remove_dir_all(&base);
    }
}
