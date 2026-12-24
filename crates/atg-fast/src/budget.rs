use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

pub const DEFAULT_INLINE_BUDGET: usize = 8_800;
const MAX_SPILL_FILES: usize = 64;
static SPILL_COUNTER: AtomicU64 = AtomicU64::new(0);

/// Truncate a string cleanly on a UTF-8 character boundary to at most `max_bytes`.
pub fn truncate_utf8(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut end = max_bytes;
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// Truncate keeping head and tail when over `max_bytes`, preserving UTF-8 boundaries.
pub fn truncate_head_tail(s: &str, max_bytes: usize, marker: &str) -> String {
    if s.len() <= max_bytes {
        return s.to_string();
    }
    if max_bytes <= marker.len() + 4 {
        return truncate_utf8(s, max_bytes).to_string();
    }
    let avail = max_bytes - marker.len();
    let head_len = avail * 3 / 5;
    let tail_len = avail - head_len;

    let head = truncate_utf8(s, head_len);
    let mut tail_start = s.len().saturating_sub(tail_len);
    while tail_start < s.len() && !s.is_char_boundary(tail_start) {
        tail_start += 1;
    }
    let tail = &s[tail_start..];
    let mut out = String::with_capacity(head.len() + marker.len() + tail.len());
    out.push_str(head);
    out.push_str(marker);
    out.push_str(tail);
    out
}

/// Exact water-filling budget allocator.
/// Allocates up to `total_budget` bytes across `demands` so small items get their full demand
/// and remaining budget is split evenly among larger items, guaranteeing `sum(result) <= total_budget`.
pub fn allocate_water_fill(total_budget: usize, demands: &[usize]) -> Vec<usize> {
    let n = demands.len();
    if n == 0 || total_budget == 0 {
        return vec![0; n];
    }
    let total_demand: usize = demands.iter().copied().sum();
    if total_demand <= total_budget {
        return demands.to_vec();
    }

    let mut alloc = vec![0usize; n];
    let mut remaining_budget = total_budget;
    let mut active: Vec<usize> = (0..n).collect();

    while !active.is_empty() && remaining_budget > 0 {
        let share = remaining_budget / active.len();
        if share == 0 {
            for &idx in active.iter().take(remaining_budget) {
                if alloc[idx] < demands[idx] {
                    alloc[idx] += 1;
                }
            }
            break;
        }
        let mut satisfied = false;
        let mut next_active = Vec::with_capacity(active.len());
        for &idx in &active {
            let need = demands[idx] - alloc[idx];
            if need <= share {
                alloc[idx] += need;
                remaining_budget -= need;
                satisfied = true;
            } else {
                next_active.push(idx);
            }
        }
        if !satisfied {
            let count = next_active.len();
            let base = remaining_budget / count;
            let mut rem = remaining_budget % count;
            for &idx in &next_active {
                let extra = if rem > 0 {
                    rem -= 1;
                    1
                } else {
                    0
                };
                let give = (base + extra).min(demands[idx] - alloc[idx]);
                alloc[idx] += give;
            }
            break;
        }
        active = next_active;
    }

    alloc
}

/// Strip ANSI escape sequences (CSI and OSC) for clean, token-efficient output.
pub fn strip_ansi(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == 0x1b && i + 1 < bytes.len() {
            match bytes[i + 1] {
                b'[' => {
                    i += 2;
                    while i < bytes.len() && !(0x40..=0x7e).contains(&bytes[i]) {
                        i += 1;
                    }
                    if i < bytes.len() {
                        i += 1;
                    }
                    continue;
                }
                b']' => {
                    i += 2;
                    while i < bytes.len() && bytes[i] != 0x07 {
                        if bytes[i] == 0x1b && i + 1 < bytes.len() && bytes[i + 1] == b'\\' {
                            i += 1;
                            break;
                        }
                        i += 1;
                    }
                    if i < bytes.len() {
                        i += 1;
                    }
                    continue;
                }
                _ => {
                    i += 2;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Private FIFO spill directory under OS temp.
pub fn spill_dir() -> PathBuf {
    if let Ok(custom) = std::env::var("ATG_FAST_SPILL_DIR") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    std::env::temp_dir().join("atg_fast_spills")
}

fn ensure_private_dir(dir: &Path) -> io::Result<()> {
    fs::create_dir_all(dir)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
    }
    Ok(())
}

fn prune_fifo(dir: &Path, keep: usize) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut files: Vec<(SystemTime, PathBuf)> = entries
        .filter_map(|e| e.ok())
        .filter_map(|e| {
            let p = e.path();
            if !p.is_file() {
                return None;
            }
            let mtime = e
                .metadata()
                .ok()
                .and_then(|m| m.modified().ok())
                .unwrap_or(UNIX_EPOCH);
            Some((mtime, p))
        })
        .collect();
    if files.len() <= keep {
        return;
    }
    files.sort_by_key(|(t, _)| *t);
    let to_remove = files.len() - keep;
    for (_, path) in files.into_iter().take(to_remove) {
        let _ = fs::remove_file(path);
    }
}

/// Write full untruncated payload to a private FIFO spill file and return its path.
pub fn write_spill(prefix: &str, content: &str) -> io::Result<PathBuf> {
    let dir = spill_dir();
    ensure_private_dir(&dir)?;

    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let seq = SPILL_COUNTER.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let safe_prefix: String = prefix
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '_' || c == '-' { c } else { '_' })
        .take(24)
        .collect();
    let fname = format!("{safe_prefix}_{ts}_{pid}_{seq}.log");
    let path = dir.join(fname);
    fs::write(&path, content.as_bytes())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o600));
    }
    prune_fifo(&dir, MAX_SPILL_FILES);
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utf8_truncation_never_panics() {
        let s = "hello 🚀 world café";
        for cap in 0..=s.len() + 2 {
            let t = truncate_utf8(s, cap);
            assert!(t.len() <= cap);
            assert!(s.starts_with(t));
        }
    }

    #[test]
    fn water_fill_exact_and_fair() {
        let alloc = allocate_water_fill(100, &[10, 80, 90]);
        assert_eq!(alloc[0], 10);
        assert_eq!(alloc.iter().sum::<usize>(), 100);
        assert_eq!(alloc[1], 45);
        assert_eq!(alloc[2], 45);

        let under = allocate_water_fill(100, &[10, 20, 30]);
        assert_eq!(under, vec![10, 20, 30]);
    }

    #[test]
    fn ansi_strip_clean() {
        let raw = "\x1b[31merror\x1b[0m: failed\n";
        assert_eq!(strip_ansi(raw), "error: failed\n");
    }
}
