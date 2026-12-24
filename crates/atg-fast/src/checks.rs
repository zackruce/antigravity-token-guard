use std::io::Read;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

use serde::Deserialize;

use crate::budget::{
    allocate_water_fill, strip_ansi, truncate_head_tail, write_spill, DEFAULT_INLINE_BUDGET,
};
use crate::path_guard::resolve_confined_dir;

const MAX_CALL_BUDGET_SECS: u64 = 150;
const MAX_CAPTURE_BYTES_PER_CHECK: usize = 2 * 1024 * 1024;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ChecksRequest {
    pub commands: Vec<CheckCommandSpec>,
    #[serde(default)]
    pub fail_fast: Option<bool>,
    #[serde(default)]
    pub timeout_secs: Option<u64>,
    #[serde(default)]
    pub max_bytes: Option<usize>,
    #[serde(default)]
    pub cwd: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CheckCommandSpec {
    pub cmd: String,
    #[serde(default)]
    pub label: Option<String>,
    #[serde(default)]
    pub cwd: Option<String>,
}

struct CheckResult {
    label: String,
    exit_code: i32,
    duration_ms: u128,
    skipped: bool,
    diagnostic: Option<String>,
    cleaned_output: String,
}

fn diagnose_exit(exit_code: i32, timed_out: bool) -> Option<String> {
    if timed_out {
        return Some("TIMED_OUT (shared call budget exhausted)".into());
    }
    match exit_code {
        0 => None,
        137 => Some("SIGKILL / possible OOM (exit 137)".into()),
        139 => Some("SIGSEGV segmentation fault (exit 139)".into()),
        134 => Some("SIGABRT abort/panic (exit 134)".into()),
        124 => Some("timeout (exit 124)".into()),
        127 => Some("command not found (exit 127)".into()),
        -1073741819 => Some("Windows ACCESS_VIOLATION 0xC0000005".into()),
        -1073741510 => Some("Windows STATUS_CONTROL_C_EXIT 0xC000013A".into()),
        _ => None,
    }
}

/// Collapse consecutive duplicate lines into `[xN repeated]` to defeat progress/build spam.
pub fn collapse_spam(raw: &str) -> String {
    let stripped = strip_ansi(raw).replace('\r', "\n");
    let mut out = String::with_capacity(stripped.len().min(65_536));
    let mut prev: Option<&str> = None;
    let mut repeat_count = 0usize;

    for line in stripped.lines() {
        let trimmed = line.trim_end();
        if prev == Some(trimmed) {
            repeat_count += 1;
            continue;
        }
        if repeat_count > 0 {
            out.push_str(&format!("  [x{} repeated]\n", repeat_count + 1));
            repeat_count = 0;
        }
        if !trimmed.is_empty() || prev.is_some() {
            out.push_str(trimmed);
            out.push('\n');
        }
        prev = Some(trimmed);
    }
    if repeat_count > 0 {
        out.push_str(&format!("  [x{} repeated]\n", repeat_count + 1));
    }
    out
}

fn read_capped_and_drain<R: Read>(mut reader: R, cap: usize) -> String {
    let mut captured = Vec::new();
    let mut chunk = [0u8; 8192];
    let mut truncated = false;
    loop {
        match reader.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                if captured.len() < cap {
                    let remain = cap - captured.len();
                    let take = n.min(remain);
                    captured.extend_from_slice(&chunk[..take]);
                    if n > take {
                        truncated = true;
                    }
                } else {
                    truncated = true;
                }
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    let mut text = String::from_utf8_lossy(&captured).into_owned();
    if truncated {
        text.push_str("\n...[output truncated at 2 MiB capture limit; remaining bytes drained]\n");
    }
    text
}

fn kill_process_tree(child: &mut Child) {
    let pid = child.id();
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill")
            .args(["/T", "/F", "/PID", &pid.to_string()])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(unix)]
    {
        // Child was spawned as leader of its own process group (pgid == pid),
        // so killing `-pid` terminates the child and all descendant grandchildren.
        let _ = Command::new("kill")
            .args(["-KILL", "--", &format!("-{pid}")])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn spawn_shell_command(cmd_str: &str, cwd: &Path) -> std::io::Result<Child> {
    #[cfg(windows)]
    let mut cmd = {
        let mut c = Command::new("cmd");
        c.arg("/C").arg(cmd_str);
        c
    };
    #[cfg(not(windows))]
    let mut cmd = {
        use std::os::unix::process::CommandExt;
        let mut c = Command::new("sh");
        c.arg("-c").arg(cmd_str);
        c.process_group(0);
        c
    };

    cmd.current_dir(cwd)
        .env("CI", "1")
        .env("NO_COLOR", "1")
        .env("TERM", "dumb")
        .env("GIT_TERMINAL_PROMPT", "0")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
}

fn run_one_check(
    base_cwd: &Path,
    spec: &CheckCommandSpec,
    deadline: Instant,
    fail_fast: bool,
    failed_flag: &Arc<AtomicBool>,
) -> CheckResult {
    let label = spec
        .label
        .clone()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| spec.cmd.clone());

    if fail_fast && failed_flag.load(Ordering::Acquire) {
        return CheckResult {
            label,
            exit_code: -1,
            duration_ms: 0,
            skipped: true,
            diagnostic: Some("skipped due to failFast".into()),
            cleaned_output: String::new(),
        };
    }

    let work_dir = match resolve_confined_dir(base_cwd, spec.cwd.as_deref()) {
        Ok(d) => d,
        Err(e) => {
            if fail_fast {
                failed_flag.store(true, Ordering::Release);
            }
            return CheckResult {
                label,
                exit_code: 2,
                duration_ms: 0,
                skipped: false,
                diagnostic: Some(e),
                cleaned_output: String::new(),
            };
        }
    };

    let started = Instant::now();
    let mut child = match spawn_shell_command(&spec.cmd, &work_dir) {
        Ok(c) => c,
        Err(e) => {
            if fail_fast {
                failed_flag.store(true, Ordering::Release);
            }
            return CheckResult {
                label,
                exit_code: 127,
                duration_ms: started.elapsed().as_millis(),
                skipped: false,
                diagnostic: Some(format!("spawn failed: {e}")),
                cleaned_output: String::new(),
            };
        }
    };

    let out_pipe = child.stdout.take();
    let err_pipe = child.stderr.take();

    let (out_tx, out_rx) = mpsc::channel();
    let (err_tx, err_rx) = mpsc::channel();

    let out_reader = thread::spawn(move || {
        let text = out_pipe
            .map(|r| read_capped_and_drain(r, MAX_CAPTURE_BYTES_PER_CHECK))
            .unwrap_or_default();
        let _ = out_tx.send(text);
    });
    let err_reader = thread::spawn(move || {
        let text = err_pipe
            .map(|r| read_capped_and_drain(r, MAX_CAPTURE_BYTES_PER_CHECK))
            .unwrap_or_default();
        let _ = err_tx.send(text);
    });

    let mut timed_out = false;
    let mut aborted_by_fail_fast = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Some(st),
            Ok(None) => {
                if Instant::now() >= deadline {
                    timed_out = true;
                    kill_process_tree(&mut child);
                    break None;
                }
                if fail_fast && failed_flag.load(Ordering::Acquire) {
                    aborted_by_fail_fast = true;
                    kill_process_tree(&mut child);
                    break None;
                }
                thread::sleep(Duration::from_millis(15));
            }
            Err(_) => break None,
        }
    };

    let (stdout, stderr) = if timed_out || aborted_by_fail_fast {
        // Bounded drain so an orphaned grandchild holding pipe handles can never hang the call
        let s_out = out_rx
            .recv_timeout(Duration::from_millis(250))
            .unwrap_or_default();
        let s_err = err_rx
            .recv_timeout(Duration::from_millis(250))
            .unwrap_or_default();
        (s_out, s_err)
    } else {
        let _ = out_reader.join();
        let _ = err_reader.join();
        (
            out_rx.recv().unwrap_or_default(),
            err_rx.recv().unwrap_or_default(),
        )
    };
    let duration_ms = started.elapsed().as_millis();

    if aborted_by_fail_fast {
        return CheckResult {
            label,
            exit_code: -1,
            duration_ms,
            skipped: true,
            diagnostic: Some("aborted by failFast".into()),
            cleaned_output: String::new(),
        };
    }

    let exit_code = status
        .and_then(|s| s.code())
        .unwrap_or(if timed_out { 124 } else { 1 });

    if exit_code != 0 && fail_fast {
        failed_flag.store(true, Ordering::Release);
    }

    let mut combined = String::with_capacity(stdout.len() + stderr.len() + 16);
    if !stdout.is_empty() {
        combined.push_str(&stdout);
        if !combined.ends_with('\n') {
            combined.push('\n');
        }
    }
    if !stderr.is_empty() {
        combined.push_str(&stderr);
    }

    CheckResult {
        label,
        exit_code,
        duration_ms,
        skipped: false,
        diagnostic: diagnose_exit(exit_code, timed_out),
        cleaned_output: collapse_spam(&combined),
    }
}

pub fn run_checks(base_cwd: &Path, req: ChecksRequest) -> Result<String, String> {
    if req.commands.is_empty() || req.commands.len() > 12 {
        return Err("run_checks requires between 1 and 12 commands".into());
    }
    let cwd = resolve_confined_dir(base_cwd, req.cwd.as_deref())?;

    let budget_secs = req
        .timeout_secs
        .unwrap_or(MAX_CALL_BUDGET_SECS)
        .clamp(1, MAX_CALL_BUDGET_SECS);
    let deadline = Instant::now() + Duration::from_secs(budget_secs);
    let fail_fast = req.fail_fast.unwrap_or(false);
    let max_bytes = req
        .max_bytes
        .unwrap_or(DEFAULT_INLINE_BUDGET)
        .clamp(512, DEFAULT_INLINE_BUDGET);

    let failed_flag = Arc::new(AtomicBool::new(false));

    let results: Vec<CheckResult> = if req.commands.len() == 1 {
        vec![run_one_check(
            &cwd,
            &req.commands[0],
            deadline,
            fail_fast,
            &failed_flag,
        )]
    } else {
        let cwd_ref = cwd.as_path();
        thread::scope(|s| {
            let handles: Vec<_> = req
                .commands
                .iter()
                .map(|c| {
                    let ff = Arc::clone(&failed_flag);
                    s.spawn(move || run_one_check(cwd_ref, c, deadline, fail_fast, &ff))
                })
                .collect();
            handles
                .into_iter()
                .map(|h| {
                    h.join().unwrap_or_else(|_| CheckResult {
                        label: "worker".into(),
                        exit_code: 1,
                        duration_ms: 0,
                        skipped: false,
                        diagnostic: Some("worker panicked".into()),
                        cleaned_output: String::new(),
                    })
                })
                .collect()
        })
    };

    // Build full raw dump for potential spill
    let mut full_dump = String::new();
    let mut summary_lines = Vec::new();
    let mut failed_indices = Vec::new();

    for (idx, r) in results.iter().enumerate() {
        let status_tag = if r.skipped {
            "SKIP"
        } else if r.exit_code == 0 {
            "PASS"
        } else {
            failed_indices.push(idx);
            "FAIL"
        };
        let diag = r
            .diagnostic
            .as_deref()
            .map(|d| format!(" [{d}]"))
            .unwrap_or_default();
        let line = format!(
            "[{}] {} (exit {}, {}ms){}",
            status_tag, r.label, r.exit_code, r.duration_ms, diag
        );
        summary_lines.push(line.clone());
        full_dump.push_str(&line);
        full_dump.push('\n');
        if !r.cleaned_output.is_empty() {
            full_dump.push_str(&r.cleaned_output);
            full_dump.push('\n');
        }
    }

    let mut out = summary_lines.join("\n");
    out.push('\n');

    if failed_indices.is_empty() {
        // All passed: keep concise summary + tiny tail if a single command produced short output
        if results.len() == 1
            && results[0].cleaned_output.len() <= 1_200
            && !results[0].cleaned_output.is_empty()
        {
            out.push_str("\n--- output ---\n");
            out.push_str(&results[0].cleaned_output);
        }
        return Ok(out);
    }

    // Failure-first water-filling: give almost all remaining inline budget to failed commands
    let mut spilled = false;
    let spill_reserve = 140usize;
    let avail = max_bytes.saturating_sub(out.len() + spill_reserve + failed_indices.len() * 48);
    let demands: Vec<usize> = failed_indices
        .iter()
        .map(|&i| results[i].cleaned_output.len())
        .collect();
    let allocs = allocate_water_fill(avail, &demands);

    for (&idx, cap) in failed_indices.iter().zip(allocs) {
        let r = &results[idx];
        out.push_str(&format!("\n--- FAIL: {} ---\n", r.label));
        if r.cleaned_output.is_empty() {
            out.push_str("(no output)\n");
        } else if r.cleaned_output.len() <= cap {
            out.push_str(&r.cleaned_output);
        } else {
            spilled = true;
            out.push_str(&truncate_head_tail(
                &r.cleaned_output,
                cap,
                "\n... [middle omitted] ...\n",
            ));
            if !out.ends_with('\n') {
                out.push('\n');
            }
        }
    }

    if spilled {
        if let Ok(path) = write_spill("checks", &full_dump) {
            out.push_str(&format!("\n[full log: {}]", path.display()));
        }
    }

    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn collapses_repeated_spam_lines() {
        let input = "Compiling a\nCompiling a\nCompiling a\nerror: boom\n";
        let collapsed = collapse_spam(input);
        assert!(collapsed.contains("[x3 repeated]"), "{collapsed}");
        assert!(collapsed.contains("error: boom"), "{collapsed}");
    }

    #[test]
    fn runs_concurrent_checks_and_prioritizes_failures() {
        let cwd = std::env::temp_dir();
        let res = run_checks(
            &cwd,
            ChecksRequest {
                commands: vec![
                    CheckCommandSpec {
                        cmd: "echo ok-pass".into(),
                        label: Some("pass-check".into()),
                        cwd: None,
                    },
                    CheckCommandSpec {
                        cmd: "echo fail-reason && exit 1".into(),
                        label: Some("fail-check".into()),
                        cwd: None,
                    },
                ],
                fail_fast: Some(false),
                timeout_secs: Some(15),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();

        assert!(res.contains("[PASS] pass-check"), "{res}");
        assert!(res.contains("[FAIL] fail-check"), "{res}");
        assert!(res.contains("fail-reason"), "{res}");
    }

    #[test]
    fn timeout_kills_process_tree_without_hanging() {
        let cwd = std::env::temp_dir();
        #[cfg(windows)]
        let slow_cmd = "ping -n 15 127.0.0.1 >nul";
        #[cfg(not(windows))]
        let slow_cmd = "sleep 15";

        let started = Instant::now();
        let res = run_checks(
            &cwd,
            ChecksRequest {
                commands: vec![CheckCommandSpec {
                    cmd: slow_cmd.into(),
                    label: Some("slow-check".into()),
                    cwd: None,
                }],
                fail_fast: Some(false),
                timeout_secs: Some(1),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        let elapsed = started.elapsed();

        assert!(
            elapsed < Duration::from_secs(6),
            "hung on timeout: {elapsed:?}"
        );
        assert!(res.contains("[FAIL] slow-check"), "{res}");
        assert!(res.contains("TIMED_OUT"), "{res}");
    }

    #[cfg(unix)]
    #[test]
    fn drains_output_past_2mib_without_sigpipe_failure() {
        let cwd = std::env::temp_dir();
        // Emit ~3 MiB to stdout and verify exit 0 (no SIGPIPE 141)
        let res = run_checks(
            &cwd,
            ChecksRequest {
                commands: vec![CheckCommandSpec {
                    cmd: "dd if=/dev/zero bs=65536 count=48 2>/dev/null | tr '\\0' 'x'".into(),
                    label: Some("noisy-pass".into()),
                    cwd: None,
                }],
                fail_fast: Some(false),
                timeout_secs: Some(15),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(res.contains("[PASS] noisy-pass (exit 0,"), "{res}");
    }

    #[cfg(unix)]
    #[test]
    fn timeout_kills_grandchild_in_process_group() {
        let base = std::env::temp_dir().join(format!("atg_fast_pgkill_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let pid_file = base.join("grandchild.pid");
        let cmd = format!(
            "sh -c 'sleep 30 & echo $! > \"{}\"; wait'",
            pid_file.display()
        );
        let res = run_checks(
            &base,
            ChecksRequest {
                commands: vec![CheckCommandSpec {
                    cmd,
                    label: Some("grandchild-timeout".into()),
                    cwd: None,
                }],
                fail_fast: Some(false),
                timeout_secs: Some(1),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(res.contains("TIMED_OUT"), "{res}");

        if let Ok(raw_pid) = std::fs::read_to_string(&pid_file) {
            let gp = raw_pid.trim();
            if !gp.is_empty() {
                thread::sleep(Duration::from_millis(100));
                let alive = Command::new("kill")
                    .args(["-0", gp])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status()
                    .map(|s| s.success())
                    .unwrap_or(false);
                assert!(!alive, "grandchild pid {gp} survived timeout");
            }
        }
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn rejects_check_cwd_escaping_workspace() {
        let base = std::env::temp_dir().join(format!("atg_fast_chk_sec_{}", std::process::id()));
        let ws = base.join("ws");
        let outside = base.join("outside");
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&ws).unwrap();
        std::fs::create_dir_all(&outside).unwrap();

        let err = run_checks(
            &ws,
            ChecksRequest {
                commands: vec![CheckCommandSpec {
                    cmd: "echo hi".into(),
                    label: None,
                    cwd: None,
                }],
                fail_fast: None,
                timeout_secs: Some(5),
                max_bytes: None,
                cwd: Some("../outside".into()),
            },
        )
        .unwrap_err();
        assert!(err.contains("escapes workspace root"), "{err}");

        let per_cmd = run_checks(
            &ws,
            ChecksRequest {
                commands: vec![CheckCommandSpec {
                    cmd: "echo hi".into(),
                    label: Some("escape-cmd".into()),
                    cwd: Some("../outside".into()),
                }],
                fail_fast: None,
                timeout_secs: Some(5),
                max_bytes: None,
                cwd: None,
            },
        )
        .unwrap();
        assert!(per_cmd.contains("escapes workspace root"), "{per_cmd}");

        let _ = std::fs::remove_dir_all(&base);
    }
}
