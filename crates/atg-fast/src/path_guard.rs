use std::fs;
use std::path::{Path, PathBuf};

/// Canonicalize a workspace root directory and verify it exists and is a directory.
pub fn canonicalize_root(root: &Path) -> Result<PathBuf, String> {
    let canon = fs::canonicalize(root)
        .map_err(|e| format!("invalid workspace root '{}': {e}", root.display()))?;
    if !canon.is_dir() {
        return Err(format!(
            "workspace root is not a directory: {}",
            canon.display()
        ));
    }
    Ok(canon)
}

/// Resolve `input` relative to `root`, canonicalizing both `root` and the target path,
/// and rejecting any path (including `..` traversal, absolute paths, or symlinks) that
/// escapes the canonical workspace root.
pub fn resolve_confined_path(root: &Path, input: &str) -> Result<PathBuf, String> {
    let canon_root = canonicalize_root(root)?;
    let trimmed = input.trim();
    if trimmed.is_empty() {
        return Ok(canon_root);
    }
    let raw = Path::new(trimmed);
    let candidate = if raw.is_absolute() {
        raw.to_path_buf()
    } else {
        canon_root.join(raw)
    };
    let canon_target = fs::canonicalize(&candidate)
        .map_err(|e| format!("path not accessible '{trimmed}': {e}"))?;
    if !canon_target.starts_with(&canon_root) {
        return Err(format!(
            "path escapes workspace root '{}': {trimmed}",
            canon_root.display()
        ));
    }
    Ok(canon_target)
}

/// Resolve an optional directory path relative to `root`, enforcing canonical workspace
/// root confinement and verifying that the resulting path is a directory.
pub fn resolve_confined_dir(root: &Path, requested: Option<&str>) -> Result<PathBuf, String> {
    let target = match requested.map(str::trim).filter(|s| !s.is_empty()) {
        Some(raw) => resolve_confined_path(root, raw)?,
        None => canonicalize_root(root)?,
    };
    if !target.is_dir() {
        return Err(format!(
            "invalid cwd (not a directory): {}",
            target.display()
        ));
    }
    Ok(target)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn confines_relative_and_rejects_traversal_and_outside_paths() {
        let base = std::env::temp_dir().join(format!("atg_fast_pg_{}", std::process::id()));
        let ws = base.join("workspace");
        let outside = base.join("outside");
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(ws.join("sub")).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(ws.join("sub/ok.txt"), "ok").unwrap();
        fs::write(outside.join("secret.txt"), "secret").unwrap();

        // Valid relative & nested paths succeed
        let ok_file = resolve_confined_path(&ws, "sub/ok.txt").unwrap();
        assert!(ok_file.ends_with("ok.txt"));
        let ok_dir = resolve_confined_dir(&ws, Some("sub")).unwrap();
        assert!(ok_dir.ends_with("sub"));
        let default_dir = resolve_confined_dir(&ws, None).unwrap();
        assert_eq!(default_dir, fs::canonicalize(&ws).unwrap());

        // Traversal via `..` is rejected
        let err_rel = resolve_confined_path(&ws, "../outside/secret.txt").unwrap_err();
        assert!(err_rel.contains("escapes workspace root"), "{err_rel}");

        // Absolute path outside workspace is rejected
        let abs_outside = outside.join("secret.txt");
        let err_abs = resolve_confined_path(&ws, abs_outside.to_str().unwrap()).unwrap_err();
        assert!(err_abs.contains("escapes workspace root"), "{err_abs}");

        // Symlink inside workspace pointing outside is rejected
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            let link = ws.join("escape_link.txt");
            symlink(outside.join("secret.txt"), &link).unwrap();
            let err_sym = resolve_confined_path(&ws, "escape_link.txt").unwrap_err();
            assert!(err_sym.contains("escapes workspace root"), "{err_sym}");
        }

        let _ = fs::remove_dir_all(&base);
    }
}
