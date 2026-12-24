use std::fs;
use std::path::Path;
use std::thread;
use std::time::Duration;

use globset::{Glob, GlobSet, GlobSetBuilder};
use ignore::WalkBuilder;
use regex::RegexBuilder;
use serde::Deserialize;

use crate::budget::{allocate_water_fill, truncate_utf8, write_spill, DEFAULT_INLINE_BUDGET};
use crate::git_safe::run_git_readonly;
use crate::path_guard::{resolve_confined_dir, resolve_confined_path};

const NOISE_FILENAMES: &[&str] = &[
    "package-lock.json",
    "cargo.lock",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
];
const NOISE_SUFFIXES: &[&str] = &[".min.js", ".min.css", ".map", ".wasm", ".pyc"];
const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
];
const MAX_FILE_SCAN_BYTES: u64 = 1_500_000;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchRequest {
    pub queries: Vec<SearchQuery>,
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub cwd: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SearchQuery {
    pub query: String,
    #[serde(default)]
    pub mode: Option<String>, // text | regex | symbol | glob | fuzzy | git
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub glob: Option<String>,
    #[serde(default)]
    pub output_mode: Option<String>, // content | files_with_matches | count
    #[serde(default)]
    pub case_insensitive: Option<bool>,
    #[serde(default)]
    pub max_results: Option<usize>,
}

fn is_noise_file(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
        return false;
    };
    let lower = name.to_ascii_lowercase();
    if NOISE_FILENAMES.contains(&lower.as_str()) {
        return true;
    }
    NOISE_SUFFIXES.iter().any(|suf| lower.ends_with(suf))
}

fn build_glob_filter(pattern: Option<&str>) -> Result<Option<GlobSet>, String> {
    let Some(pat) = pattern.filter(|s| !s.trim().is_empty()) else {
        return Ok(None);
    };
    let mut builder = GlobSetBuilder::new();
    for piece in pat.split(',') {
        let p = piece.trim();
        if p.is_empty() {
            continue;
        }
        let g = Glob::new(p).map_err(|e| format!("invalid glob '{p}': {e}"))?;
        builder.add(g);
    }
    builder
        .build()
        .map(Some)
        .map_err(|e| format!("failed to compile globset: {e}"))
}

fn fuzzy_score(needle: &str, haystack: &str) -> Option<usize> {
    let n_lower = needle.to_ascii_lowercase();
    let h_lower = haystack.to_ascii_lowercase();
    if let Some(pos) = h_lower.find(&n_lower) {
        return Some(
            1000usize
                .saturating_sub(pos)
                .saturating_sub(h_lower.len() / 4),
        );
    }
    let mut score = 0usize;
    let mut h_chars = h_lower.char_indices().peekable();
    let mut last_idx = 0usize;
    for nc in n_lower.chars() {
        let mut found = false;
        for (idx, hc) in h_chars.by_ref() {
            if hc == nc {
                if idx == last_idx + 1 {
                    score += 8;
                } else {
                    score += 2;
                }
                last_idx = idx;
                found = true;
                break;
            }
        }
        if !found {
            return None;
        }
    }
    Some(score.saturating_sub(h_lower.len() / 8))
}

fn split_simple_args(input: &str) -> Vec<String> {
    let mut args = Vec::new();
    let mut current = String::new();
    let mut quote: Option<char> = None;
    for ch in input.chars() {
        match quote {
            Some(q) if ch == q => quote = None,
            Some(_) => current.push(ch),
            None if ch == '"' || ch == '\'' => quote = Some(ch),
            None if ch.is_whitespace() => {
                if !current.is_empty() {
                    args.push(std::mem::take(&mut current));
                }
            }
            None => current.push(ch),
        }
    }
    if !current.is_empty() {
        args.push(current);
    }
    args
}

fn execute_one_query(base_cwd: &Path, q: &SearchQuery) -> String {
    let mode = q.mode.as_deref().unwrap_or("text");
    let output_mode = q.output_mode.as_deref().unwrap_or("content");
    let limit = q.max_results.unwrap_or(50).clamp(1, 200);
    let header = format!("### [{}] {}\n", mode, q.query);

    let root = if mode == "git" {
        match resolve_confined_dir(base_cwd, q.path.as_deref()) {
            Ok(p) => p,
            Err(e) => return format!("{header}ERROR: {e}\n"),
        }
    } else {
        match q.path.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            Some(p) => match resolve_confined_path(base_cwd, p) {
                Ok(resolved) => resolved,
                Err(e) => return format!("{header}ERROR: {e}\n"),
            },
            None => base_cwd.to_path_buf(),
        }
    };

    if mode == "git" {
        let args = split_simple_args(&q.query);
        return match run_git_readonly(&root, &args, Duration::from_secs(10)) {
            Ok(res) => {
                let mut out = header;
                if res.timed_out {
                    out.push_str("(git timed out)\n");
                }
                if !res.stdout.is_empty() {
                    out.push_str(&res.stdout);
                    if !out.ends_with('\n') {
                        out.push('\n');
                    }
                }
                if res.exit_code != 0 && !res.stderr.is_empty() {
                    out.push_str(&format!(
                        "stderr (exit {}): {}\n",
                        res.exit_code,
                        res.stderr.trim()
                    ));
                }
                if out.len() == format!("### [{}] {}\n", mode, q.query).len() {
                    out.push_str("(no output)\n");
                }
                out
            }
            Err(e) => format!("{header}ERROR: {e}\n"),
        };
    }

    let glob_filter = match build_glob_filter(q.glob.as_deref()) {
        Ok(g) => g,
        Err(e) => return format!("{header}ERROR: {e}\n"),
    };

    let walker = WalkBuilder::new(&root)
        .follow_links(false)
        .hidden(false)
        .git_ignore(true)
        .git_global(true)
        .git_exclude(true)
        .filter_entry(|entry| {
            let name = entry.file_name().to_string_lossy();
            !SKIP_DIRS.contains(&name.as_ref())
        })
        .build();

    if mode == "glob" {
        let target_glob = match build_glob_filter(Some(&q.query)) {
            Ok(Some(g)) => g,
            Ok(None) => return format!("{header}ERROR: empty glob pattern\n"),
            Err(e) => return format!("{header}ERROR: {e}\n"),
        };
        let mut hits = Vec::new();
        for entry in walker.flatten() {
            if !entry.file_type().map(|ft| ft.is_file()).unwrap_or(false) {
                continue;
            }
            let rel = entry
                .path()
                .strip_prefix(&root)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .replace('\\', "/");
            let file_name = entry.file_name().to_string_lossy();
            if target_glob.is_match(&rel) || target_glob.is_match(file_name.as_ref()) {
                hits.push(rel);
                if hits.len() >= limit {
                    break;
                }
            }
        }
        hits.sort();
        if output_mode == "count" {
            return format!("{header}matches: {}\n", hits.len());
        }
        if hits.is_empty() {
            return format!("{header}(no files matched)\n");
        }
        return format!("{header}{}\n", hits.join("\n"));
    }

    if mode == "fuzzy" {
        let mut scored: Vec<(usize, String)> = Vec::new();
        for entry in walker.flatten() {
            if !entry.file_type().map(|ft| ft.is_file()).unwrap_or(false) {
                continue;
            }
            if is_noise_file(entry.path()) {
                continue;
            }
            let rel = entry
                .path()
                .strip_prefix(&root)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .replace('\\', "/");
            if let Some(ref gf) = glob_filter {
                let fname = entry.file_name().to_string_lossy();
                if !gf.is_match(&rel) && !gf.is_match(fname.as_ref()) {
                    continue;
                }
            }
            if let Some(sc) = fuzzy_score(&q.query, &rel) {
                scored.push((sc, rel));
            }
        }
        scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
        scored.truncate(limit);
        if output_mode == "count" {
            return format!("{header}matches: {}\n", scored.len());
        }
        if scored.is_empty() {
            return format!("{header}(no fuzzy path matches)\n");
        }
        let body: Vec<String> = scored.into_iter().map(|(_, p)| p).collect();
        return format!("{header}{}\n", body.join("\n"));
    }

    // Content modes: text | regex | symbol
    let regex_pattern = match mode {
        "regex" => q.query.clone(),
        "symbol" => {
            let escaped = regex::escape(&q.query);
            format!(
                r"\b(?:def|async\s+def|fn|func|function|class|struct|enum|trait|interface|type|impl|mod|const|let|var)\s+{escaped}\b"
            )
        }
        _ => regex::escape(&q.query),
    };

    let re = match RegexBuilder::new(&regex_pattern)
        .case_insensitive(q.case_insensitive.unwrap_or(false))
        .size_limit(4 * 1024 * 1024)
        .build()
    {
        Ok(r) => r,
        Err(e) => return format!("{header}ERROR: invalid regex: {e}\n"),
    };

    let mut matched_lines: Vec<String> = Vec::new();
    let mut matched_files: Vec<(String, usize)> = Vec::new();
    let mut total_matches = 0usize;

    for entry in walker.flatten() {
        if !entry.file_type().map(|ft| ft.is_file()).unwrap_or(false) {
            continue;
        }
        let path = entry.path();
        if is_noise_file(path) {
            continue;
        }
        let rel = path
            .strip_prefix(&root)
            .unwrap_or(path)
            .to_string_lossy()
            .replace('\\', "/");
        if let Some(ref gf) = glob_filter {
            let fname = entry.file_name().to_string_lossy();
            if !gf.is_match(&rel) && !gf.is_match(fname.as_ref()) {
                continue;
            }
        }
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if meta.len() > MAX_FILE_SCAN_BYTES {
            continue;
        }
        let Ok(bytes) = fs::read(path) else {
            continue;
        };
        // Skip binary files containing NUL in first 4KB
        let probe = &bytes[..bytes.len().min(4096)];
        if probe.contains(&0) {
            continue;
        }
        let text = String::from_utf8_lossy(&bytes);
        let mut file_hits = 0usize;
        for (idx, line) in text.lines().enumerate() {
            if re.is_match(line) {
                file_hits += 1;
                total_matches += 1;
                if output_mode == "content" && matched_lines.len() < limit {
                    let snippet = truncate_utf8(line.trim(), 180);
                    matched_lines.push(format!("{rel}:{}: {snippet}", idx + 1));
                }
            }
        }
        if file_hits > 0 {
            matched_files.push((rel, file_hits));
            if output_mode == "files_with_matches" && matched_files.len() >= limit {
                break;
            }
            if output_mode == "content" && matched_lines.len() >= limit {
                break;
            }
        }
    }

    match output_mode {
        "count" => format!(
            "{header}matches: {total_matches} across {} files\n",
            matched_files.len()
        ),
        "files_with_matches" => {
            if matched_files.is_empty() {
                format!("{header}(no matches)\n")
            } else {
                let list: Vec<String> = matched_files
                    .into_iter()
                    .map(|(f, c)| format!("{f} ({c})"))
                    .collect();
                format!("{header}{}\n", list.join("\n"))
            }
        }
        _ => {
            if matched_lines.is_empty() {
                format!("{header}(no matches)\n")
            } else {
                format!("{header}{}\n", matched_lines.join("\n"))
            }
        }
    }
}

pub fn run_batch_search(base_cwd: &Path, req: SearchRequest) -> Result<String, String> {
    if req.queries.is_empty() || req.queries.len() > 12 {
        return Err("batch_search requires between 1 and 12 queries".into());
    }
    let cwd = resolve_confined_dir(base_cwd, req.cwd.as_deref())?;

    let max_bytes = req
        .max_bytes
        .unwrap_or(DEFAULT_INLINE_BUDGET)
        .clamp(512, DEFAULT_INLINE_BUDGET);

    let sections: Vec<String> = if req.queries.len() == 1 {
        vec![execute_one_query(&cwd, &req.queries[0])]
    } else {
        thread::scope(|s| {
            let handles: Vec<_> = req
                .queries
                .iter()
                .map(|q| s.spawn(|| execute_one_query(&cwd, q)))
                .collect();
            handles
                .into_iter()
                .map(|h| {
                    h.join()
                        .unwrap_or_else(|_| "ERROR: search worker panicked\n".into())
                })
                .collect()
        })
    };

    let joined = sections.join("\n");
    if joined.len() <= max_bytes {
        return Ok(joined);
    }

    let spill_note = match write_spill("search", &joined) {
        Ok(p) => format!(
            "\n[truncated to {max_bytes}B; full search: {}]",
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
    fn supports_parallel_multi_mode_search_and_noise_filter() {
        let tmp = std::env::temp_dir().join(format!("atg_fast_search_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(tmp.join("src")).unwrap();
        fs::write(
            tmp.join("src/engine.rs"),
            "pub fn compute_hash() -> u64 { 42 }\n",
        )
        .unwrap();
        fs::write(
            tmp.join("package-lock.json"),
            "compute_hash should be skipped\n",
        )
        .unwrap();

        let res = run_batch_search(
            &tmp,
            SearchRequest {
                queries: vec![
                    SearchQuery {
                        query: "compute_hash".into(),
                        mode: Some("symbol".into()),
                        path: None,
                        glob: None,
                        output_mode: Some("content".into()),
                        case_insensitive: None,
                        max_results: None,
                    },
                    SearchQuery {
                        query: "eng".into(),
                        mode: Some("fuzzy".into()),
                        path: None,
                        glob: None,
                        output_mode: None,
                        case_insensitive: None,
                        max_results: None,
                    },
                ],
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();

        assert!(res.contains("src/engine.rs:1:"), "{res}");
        assert!(
            !res.contains("package-lock.json"),
            "noise file leaked: {res}"
        );
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn rejects_search_paths_escaping_workspace_and_preserves_relative_cwd() {
        let base = std::env::temp_dir().join(format!("atg_fast_search_sec_{}", std::process::id()));
        let ws = base.join("ws");
        let outside = base.join("outside");
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(ws.join("sub")).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(ws.join("sub/ok.txt"), "needle_inside\n").unwrap();
        fs::write(
            outside.join("secret.txt"),
            "needle_outside_secret_payload\n",
        )
        .unwrap();

        let res = run_batch_search(
            &ws,
            SearchRequest {
                queries: vec![
                    SearchQuery {
                        query: "needle_inside".into(),
                        mode: Some("text".into()),
                        path: None,
                        glob: None,
                        output_mode: None,
                        case_insensitive: None,
                        max_results: None,
                    },
                    SearchQuery {
                        query: "needle_outside".into(),
                        mode: Some("text".into()),
                        path: Some("../../outside".into()),
                        glob: None,
                        output_mode: None,
                        case_insensitive: None,
                        max_results: None,
                    },
                ],
                max_bytes: None,
                cwd: Some("sub".into()),
            },
        )
        .unwrap();
        assert!(res.contains("needle_inside"), "{res}");
        assert!(res.contains("escapes workspace root"), "{res}");
        assert!(!res.contains("needle_outside_secret_payload"), "{res}");

        let _ = fs::remove_dir_all(&base);
    }
}
