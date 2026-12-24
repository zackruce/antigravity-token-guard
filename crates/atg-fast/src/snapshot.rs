use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use ignore::WalkBuilder;
use serde_json::{json, Value};

use crate::budget::truncate_utf8;
use crate::git_safe::run_git_readonly;

pub const SNAPSHOT_MAX_BYTES: usize = 1_500;
pub const RULE_TRUNCATION_CAP_BYTES: u64 = 24_000;
const WALK_BUDGET_MS: u64 = 200;

fn check_rule_files_over_cap(cwd: &Path) -> Vec<(String, u64)> {
    let mut candidates: Vec<PathBuf> = vec![
        cwd.join("GEMINI.md"),
        cwd.join("AGENTS.md"),
        cwd.join("CLAUDE.md"),
    ];

    for rel_dir in &[".gemini/rules", ".agents/rules", ".agent/rules"] {
        let dir = cwd.join(rel_dir);
        if let Ok(entries) = fs::read_dir(&dir) {
            for e in entries.flatten() {
                let p = e.path();
                if p.extension().and_then(|s| s.to_str()) == Some("md") {
                    candidates.push(p);
                }
            }
        }
    }

    if let Ok(home) = std::env::var("GEMINI_HOME")
        .or_else(|_| std::env::var("USERPROFILE").map(|h| format!("{h}/.gemini")))
        .or_else(|_| std::env::var("HOME").map(|h| format!("{h}/.gemini")))
    {
        let root = PathBuf::from(home);
        candidates.push(root.join("GEMINI.md"));
        if let Ok(entries) = fs::read_dir(root.join("rules")) {
            for e in entries.flatten() {
                let p = e.path();
                if p.extension().and_then(|s| s.to_str()) == Some("md") {
                    candidates.push(p);
                }
            }
        }
    }

    let mut oversized = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for path in candidates {
        let key = path.to_string_lossy().to_lowercase();
        if !seen.insert(key) {
            continue;
        }
        if let Ok(meta) = fs::metadata(&path) {
            if meta.is_file() && meta.len() > RULE_TRUNCATION_CAP_BYTES {
                let display = path
                    .strip_prefix(cwd)
                    .map(|p| p.to_string_lossy().replace('\\', "/"))
                    .unwrap_or_else(|_| {
                        path.file_name()
                            .unwrap_or_default()
                            .to_string_lossy()
                            .into_owned()
                    });
                oversized.push((display, meta.len()));
            }
        }
    }
    oversized
}

fn detect_project_scripts(cwd: &Path) -> Vec<String> {
    let mut out = Vec::new();

    // package.json scripts
    let pkg = cwd.join("package.json");
    if let Ok(raw) = fs::read_to_string(&pkg) {
        if let Ok(val) = serde_json::from_str::<Value>(&raw) {
            if let Some(scripts) = val.get("scripts").and_then(|v| v.as_object()) {
                let names: Vec<&str> = scripts.keys().take(8).map(|s| s.as_str()).collect();
                if !names.is_empty() {
                    out.push(format!("npm: {}", names.join(", ")));
                }
            }
        }
    }

    // Cargo.toml
    let cargo = cwd.join("Cargo.toml");
    if cargo.is_file() {
        out.push("cargo: build, test, check".into());
    }

    // pyproject.toml / pytest / install.py
    if cwd.join("pyproject.toml").is_file() || cwd.join("pytest.ini").is_file() {
        out.push("python: pytest".into());
    } else if cwd.join("install.py").is_file() {
        out.push("python: install.py".into());
    }

    // Makefile targets (quick scan of first 4 KB)
    let mk = cwd.join("Makefile");
    if let Ok(raw) = fs::read(&mk) {
        let slice = &raw[..raw.len().min(4096)];
        let text = String::from_utf8_lossy(slice);
        let mut targets = Vec::new();
        for line in text.lines() {
            if let Some(colon) = line.find(':') {
                let name = &line[..colon];
                if !name.is_empty()
                    && !name.starts_with('.')
                    && !name.starts_with('#')
                    && !name.contains(' ')
                    && !name.contains('\t')
                    && !name.contains('=')
                    && !line[colon..].starts_with(":=")
                {
                    targets.push(name.to_string());
                    if targets.len() >= 6 {
                        break;
                    }
                }
            }
        }
        if !targets.is_empty() {
            out.push(format!("make: {}", targets.join(", ")));
        }
    }

    out
}

fn build_shallow_tree(cwd: &Path, deadline: Instant) -> (String, bool) {
    let mut top_dirs: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut root_files: Vec<String> = Vec::new();
    let mut truncated = false;
    let mut visited = 0usize;

    let walker = WalkBuilder::new(cwd)
        .max_depth(Some(2))
        .hidden(false)
        .git_ignore(true)
        .git_global(true)
        .git_exclude(true)
        .filter_entry(|entry| {
            let name = entry.file_name().to_string_lossy();
            !matches!(
                name.as_ref(),
                ".git"
                    | "node_modules"
                    | "target"
                    | ".venv"
                    | "venv"
                    | "__pycache__"
                    | "dist"
                    | "build"
                    | ".next"
            )
        })
        .build();

    for entry in walker.flatten() {
        visited += 1;
        if visited.is_multiple_of(32) && Instant::now() >= deadline {
            truncated = true;
            break;
        }
        let depth = entry.depth();
        if depth == 0 {
            continue;
        }
        let Ok(rel) = entry.path().strip_prefix(cwd) else {
            continue;
        };
        let is_dir = entry.file_type().map(|ft| ft.is_dir()).unwrap_or(false);
        let parts: Vec<String> = rel
            .components()
            .map(|c| c.as_os_str().to_string_lossy().into_owned())
            .collect();
        if depth == 1 {
            if is_dir {
                top_dirs.entry(parts[0].clone()).or_default();
            } else {
                root_files.push(parts[0].clone());
            }
        } else if depth == 2 && parts.len() == 2 {
            let child = if is_dir {
                format!("{}/", parts[1])
            } else {
                parts[1].clone()
            };
            let list = top_dirs.entry(parts[0].clone()).or_default();
            if list.len() < 8 {
                list.push(child);
            }
        }
        if visited >= 240 {
            truncated = true;
            break;
        }
    }

    root_files.sort();
    let mut lines = Vec::new();
    if !root_files.is_empty() {
        let shown: Vec<&str> = root_files.iter().take(12).map(|s| s.as_str()).collect();
        let more = if root_files.len() > 12 {
            format!(" (+{})", root_files.len() - 12)
        } else {
            String::new()
        };
        lines.push(format!("files: {}{}", shown.join(", "), more));
    }
    for (dir, mut children) in top_dirs.into_iter().take(10) {
        children.sort();
        if children.is_empty() {
            lines.push(format!("{dir}/"));
        } else {
            lines.push(format!("{dir}/ [{}]", children.join(", ")));
        }
    }
    (lines.join("\n"), truncated)
}

fn compact_git_summary(cwd: &Path) -> Option<String> {
    if !cwd.join(".git").exists() {
        // Check quick parent via rev-parse only if needed
        let rev = run_git_readonly(
            cwd,
            &["rev-parse".into(), "--is-inside-work-tree".into()],
            Duration::from_millis(80),
        )
        .ok()?;
        if rev.exit_code != 0 || rev.stdout.trim() != "true" {
            return None;
        }
    }

    let st = run_git_readonly(
        cwd,
        &["status".into(), "--short".into(), "--branch".into()],
        Duration::from_millis(120),
    )
    .ok()?;
    if st.exit_code != 0 || st.timed_out {
        return None;
    }

    let mut lines = st.stdout.lines();
    let branch_line = lines.next().unwrap_or("").trim_start_matches("## ").trim();
    let dirty: Vec<&str> = lines.map(|l| l.trim()).filter(|l| !l.is_empty()).collect();
    let dirty_summary = if dirty.is_empty() {
        "clean".to_string()
    } else {
        let preview: Vec<&str> = dirty.iter().take(4).copied().collect();
        if dirty.len() > 4 {
            format!(
                "{} dirty ({}, +{})",
                dirty.len(),
                preview.join("; "),
                dirty.len() - 4
            )
        } else {
            format!("{} dirty ({})", dirty.len(), preview.join("; "))
        }
    };
    Some(format!("{branch_line} | {dirty_summary}"))
}

/// Generate a compact, deterministic workspace snapshot capped at <= 1,500 bytes.
pub fn generate_snapshot(cwd: &Path) -> String {
    let start = Instant::now();
    let deadline = start + Duration::from_millis(WALK_BUDGET_MS);

    let name = cwd
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| cwd.to_string_lossy().into_owned());

    let mut out = String::with_capacity(SNAPSHOT_MAX_BYTES);
    out.push_str(&format!("[atg-fast snapshot: {name}]\n"));

    if let Some(git) = compact_git_summary(cwd) {
        out.push_str(&format!("git: {git}\n"));
    }

    let scripts = detect_project_scripts(cwd);
    if !scripts.is_empty() {
        out.push_str(&format!("scripts: {}\n", scripts.join(" | ")));
    }

    let oversized = check_rule_files_over_cap(cwd);
    if !oversized.is_empty() {
        let items: Vec<String> = oversized
            .into_iter()
            .map(|(p, sz)| format!("{p} ({sz}B > 24KB cap)"))
            .collect();
        out.push_str(&format!("WARN rule cap: {}\n", items.join(", ")));
    }

    let (tree, truncated) = build_shallow_tree(cwd, deadline);
    if !tree.is_empty() {
        out.push_str(&tree);
        if truncated {
            out.push_str("\n(tree partial: 200ms/entry cap)");
        }
    }

    if out.len() <= SNAPSHOT_MAX_BYTES {
        out
    } else {
        let suffix = "\n...(capped 1500B)";
        let cut = truncate_utf8(&out, SNAPSHOT_MAX_BYTES.saturating_sub(suffix.len()));
        format!("{cut}{suffix}")
    }
}

/// Format the snapshot as an Antigravity SessionStart hook JSON payload.
pub fn snapshot_hook_json(cwd: &Path) -> Value {
    let snap = generate_snapshot(cwd);
    json!({
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": snap
                }
            }
        ]
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_respects_1500b_cap_and_rule_warning() {
        let tmp = std::env::temp_dir().join(format!("atg_fast_snap_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(tmp.join("src")).unwrap();
        fs::write(tmp.join("src/lib.rs"), "pub fn hi() {}\n").unwrap();
        fs::write(tmp.join("Cargo.toml"), "[package]\nname=\"demo\"\n").unwrap();
        fs::write(tmp.join("AGENTS.md"), "x".repeat(25_000)).unwrap();

        let snap = generate_snapshot(&tmp);
        assert!(snap.len() <= SNAPSHOT_MAX_BYTES, "len={}", snap.len());
        assert!(snap.contains("WARN rule cap:"), "snap={snap}");
        assert!(snap.contains("AGENTS.md"), "snap={snap}");
        assert!(snap.contains("cargo:"), "snap={snap}");

        let hook = snapshot_hook_json(&tmp);
        assert!(hook["injectSteps"][0]["systemMessage"]["systemMessage"]
            .as_str()
            .unwrap()
            .contains("[atg-fast snapshot:"));

        let _ = fs::remove_dir_all(&tmp);
    }
}
