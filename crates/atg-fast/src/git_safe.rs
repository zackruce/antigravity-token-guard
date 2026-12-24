use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

const ALLOWED_SUBCOMMANDS: &[&str] = &[
    "status",
    "log",
    "diff",
    "show",
    "branch",
    "rev-parse",
    "ls-files",
    "blame",
    "tag",
];

const BLOCKED_FLAG_PREFIXES: &[&str] = &[
    "--exec",
    "--upload-pack",
    "--receive-pack",
    "--ext-diff",
    "--textconv",
    "--output",
    "-o",
    "--config",
    "--git-dir",
    "--work-tree",
    "--paginate",
    "-p",
    "--delete",
    "-D",
    "-d",
    "-f",
    "--force",
    "-m",
    "-M",
    "--move",
    "-c",
    "-C",
    "--copy",
    "--set-upstream-to",
    "--unset-upstream",
    "--edit-description",
];

#[derive(Debug)]
pub struct GitOutput {
    pub stdout: String,
    pub stderr: String,
    pub exit_code: i32,
    pub timed_out: bool,
}

/// Validate that a requested git invocation is strictly read-only and free of RCE/config-injection flags.
pub fn validate_read_only_args(args: &[String]) -> Result<(), String> {
    if args.is_empty() {
        return Err("empty git arguments".into());
    }
    let sub = args[0].as_str();
    if !ALLOWED_SUBCOMMANDS.contains(&sub) {
        return Err(format!(
            "git subcommand '{sub}' is not allowed (read-only allowlist: {})",
            ALLOWED_SUBCOMMANDS.join(", ")
        ));
    }

    for arg in &args[1..] {
        if arg == "--" {
            break;
        }
        // Special-case safe -p / --patch only for `log` / `show` / `diff`, and disallow -d/-D/-f/-m/-u on `branch`/`tag`
        if (arg == "-p" || arg == "--patch") && matches!(sub, "log" | "show" | "diff") {
            continue;
        }
        if matches!(sub, "branch" | "tag") && (arg == "-u" || arg.starts_with("-u")) {
            return Err(format!("blocked mutating flag '{arg}' on git {sub}"));
        }
        if (arg == "-f" || arg == "--force") && sub == "status" {
            return Err("blocked flag on git status".into());
        }
        for blocked in BLOCKED_FLAG_PREFIXES {
            if arg == blocked || (blocked.starts_with("--") && arg.starts_with(&format!("{blocked}="))) {
                return Err(format!("blocked git flag '{arg}' in read-only sandbox"));
            }
        }
        if arg.starts_with("-c") && arg.len() > 2 {
            return Err(format!("blocked inline git config flag '{arg}'"));
        }
        if arg.contains('\0') || arg.contains('\n') || arg.contains('\r') {
            return Err("invalid control character in git argument".into());
        }
    }

    // For `branch` and `tag`, disallow positional arguments that create new branches/tags unless listing
    if sub == "branch" {
        let mut saw_list_only = true;
        for arg in &args[1..] {
            if arg == "--" {
                break;
            }
            if !arg.starts_with('-') {
                saw_list_only = false;
            }
        }
        if !saw_list_only
            && !args
                .iter()
                .any(|a| a == "--list" || a == "-l" || a == "--contains" || a == "--merged" || a == "--no-merged")
        {
            return Err("git branch requires read-only listing flags (no branch creation)".into());
        }
    }
    if sub == "tag" {
        let has_positional = args[1..].iter().any(|a| !a.starts_with('-'));
        let has_list = args[1..].iter().any(|a| a == "-l" || a == "--list" || a == "--contains");
        if has_positional && !has_list {
            return Err("git tag is restricted to read-only listing (-l/--list)".into());
        }
    }

    Ok(())
}

/// Run a hardened, read-only git command with fsmonitor disabled, no terminal prompts, and a hard timeout.
pub fn run_git_readonly(cwd: &Path, args: &[String], timeout: Duration) -> Result<GitOutput, String> {
    validate_read_only_args(args)?;

    let mut cmd = Command::new("git");
    cmd.current_dir(cwd)
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("LC_ALL", "C")
        .arg("-c")
        .arg("core.fsmonitor=false")
        .arg("-c")
        .arg("core.pager=cat")
        .arg("-c")
        .arg("gc.auto=0")
        .arg("-c")
        .arg("diff.external=")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("failed to spawn git: {e}"))?;

    let mut stdout_pipe = child.stdout.take();
    let mut stderr_pipe = child.stderr.take();

    let out_handle = thread::spawn(move || {
        use std::io::Read;
        let mut buf = Vec::new();
        if let Some(ref mut r) = stdout_pipe {
            let _ = r.take(1_048_576).read_to_end(&mut buf);
        }
        String::from_utf8_lossy(&buf).into_owned()
    });
    let err_handle = thread::spawn(move || {
        use std::io::Read;
        let mut buf = Vec::new();
        if let Some(ref mut r) = stderr_pipe {
            let _ = r.take(262_144).read_to_end(&mut buf);
        }
        String::from_utf8_lossy(&buf).into_owned()
    });

    let start = Instant::now();
    let mut timed_out = false;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Some(st),
            Ok(None) => {
                if start.elapsed() >= timeout {
                    timed_out = true;
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                thread::sleep(Duration::from_millis(5));
            }
            Err(_) => break None,
        }
    };

    let stdout = out_handle.join().unwrap_or_default();
    let stderr = err_handle.join().unwrap_or_default();
    let exit_code = status.and_then(|s| s.code()).unwrap_or(if timed_out { 124 } else { 1 });

    Ok(GitOutput {
        stdout,
        stderr,
        exit_code,
        timed_out,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_mutating_and_rce_git_args() {
        assert!(validate_read_only_args(&["push".into()]).is_err());
        assert!(validate_read_only_args(&["diff".into(), "--ext-diff".into()]).is_err());
        assert!(validate_read_only_args(&["log".into(), "-c".into(), "core.pager=sh".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "new-branch".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-D".into(), "main".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-u".into(), "origin/main".into()]).is_err());
        assert!(validate_read_only_args(&["tag".into(), "-u".into(), "KEYID".into(), "v1".into()]).is_err());
        assert!(validate_read_only_args(&["status".into(), "-u".into()]).is_ok());
        assert!(validate_read_only_args(&["status".into(), "--short".into(), "--branch".into()]).is_ok());
        assert!(validate_read_only_args(&["log".into(), "-n".into(), "5".into(), "--oneline".into()]).is_ok());
    }
}
