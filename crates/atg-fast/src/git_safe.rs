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

const BLOCKED_LONG_FLAGS: &[&str] = &[
    "--exec",
    "--upload-pack",
    "--receive-pack",
    "--ext-diff",
    "--textconv",
    "--output",
    "--no-index",
    "--config",
    "--git-dir",
    "--work-tree",
    "--paginate",
    "--delete",
    "--force",
    "--move",
    "--copy",
    "--set-upstream-to",
    "--unset-upstream",
    "--edit-description",
];

const BLOCKED_SHORT_FLAGS: &[&str] = &["-o", "-p", "-D", "-d", "-f", "-m", "-M", "-c", "-C"];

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
    for arg in args {
        if arg.contains('\0') || arg.contains('\n') || arg.contains('\r') {
            return Err("invalid control character in git argument".into());
        }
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
        // Special-case safe -p / --patch only for `log` / `show` / `diff`, and disallow -u on `branch`/`tag`
        if (arg == "-p" || arg == "--patch") && matches!(sub, "log" | "show" | "diff") {
            continue;
        }
        if matches!(sub, "branch" | "tag") && arg.starts_with("-u") {
            return Err(format!("blocked mutating flag '{arg}' on git {sub}"));
        }
        if arg.starts_with("--") {
            let flag_name = arg.split_once('=').map(|(k, _)| k).unwrap_or(arg);
            for blocked in BLOCKED_LONG_FLAGS {
                if flag_name == *blocked
                    || flag_name.starts_with(blocked)
                    || (flag_name.len() >= 3 && blocked.starts_with(flag_name))
                {
                    return Err(format!("blocked git flag '{arg}' in read-only sandbox"));
                }
            }
        } else if arg.starts_with('-') {
            for blocked in BLOCKED_SHORT_FLAGS {
                if arg.starts_with(blocked) {
                    return Err(format!("blocked git flag '{arg}' in read-only sandbox"));
                }
            }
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
            && !args.iter().any(|a| {
                a == "--list"
                    || a == "-l"
                    || a == "--contains"
                    || a == "--merged"
                    || a == "--no-merged"
            })
        {
            return Err("git branch requires read-only listing flags (no branch creation)".into());
        }
    }
    if sub == "tag" {
        let has_positional = args[1..].iter().any(|a| !a.starts_with('-'));
        let has_list = args[1..]
            .iter()
            .any(|a| a == "-l" || a == "--list" || a == "--contains");
        if has_positional && !has_list {
            return Err("git tag is restricted to read-only listing (-l/--list)".into());
        }
    }

    Ok(())
}

/// Run a hardened, read-only git command with fsmonitor disabled, no terminal prompts, and a hard timeout.
pub fn run_git_readonly(
    cwd: &Path,
    args: &[String],
    timeout: Duration,
) -> Result<GitOutput, String> {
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
        .arg("-c")
        .arg("core.sshCommand=false")
        .arg("-c")
        .arg("core.askPass=false")
        .arg("-c")
        .arg("credential.helper=")
        .arg(&args[0]);

    if matches!(args[0].as_str(), "diff" | "show" | "log") {
        cmd.arg("--no-ext-diff").arg("--no-textconv");
    }

    cmd.args(&args[1..])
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
    let exit_code = status
        .and_then(|s| s.code())
        .unwrap_or(if timed_out { 124 } else { 1 });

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
        assert!(
            validate_read_only_args(&["log".into(), "-c".into(), "core.pager=sh".into()]).is_err()
        );
        assert!(validate_read_only_args(&["branch".into(), "new-branch".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-D".into(), "main".into()]).is_err());
        assert!(
            validate_read_only_args(&["branch".into(), "-u".into(), "origin/main".into()]).is_err()
        );
        assert!(
            validate_read_only_args(&["tag".into(), "-u".into(), "KEYID".into(), "v1".into()])
                .is_err()
        );
        assert!(validate_read_only_args(&["status".into(), "-u".into()]).is_ok());
        assert!(
            validate_read_only_args(&["status".into(), "--short".into(), "--branch".into()])
                .is_ok()
        );
        assert!(validate_read_only_args(&[
            "log".into(),
            "-n".into(),
            "5".into(),
            "--oneline".into()
        ])
        .is_ok());
        assert!(validate_read_only_args(&["log".into(), "--format=%H".into()]).is_ok());
        assert!(validate_read_only_args(&["diff".into(), "-p".into(), "--stat".into()]).is_ok());

        // Attached short flags
        assert!(validate_read_only_args(&["diff".into(), "-o/tmp/pwn".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-Dmain".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-dfoo".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-fmain".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-mold".into()]).is_err());
        assert!(validate_read_only_args(&["branch".into(), "-Mold".into()]).is_err());
        assert!(validate_read_only_args(&["log".into(), "-C/etc".into()]).is_err());
        assert!(validate_read_only_args(&["log".into(), "-ccore.pager=sh".into()]).is_err());

        // --no-index and abbreviated long flags
        assert!(validate_read_only_args(&[
            "diff".into(),
            "--no-index".into(),
            "/etc/passwd".into(),
            "/dev/null".into()
        ])
        .is_err());
        assert!(validate_read_only_args(&["diff".into(), "--no-ind".into()]).is_err());
        assert!(validate_read_only_args(&["diff".into(), "--out=/tmp/pwn".into()]).is_err());
        assert!(validate_read_only_args(&["diff".into(), "--out=".into()]).is_err());
        assert!(validate_read_only_args(&["diff".into(), "--ext".into()]).is_err());
        assert!(validate_read_only_args(&["diff".into(), "--text".into()]).is_err());
        assert!(
            validate_read_only_args(&["branch".into(), "--del".into(), "main".into()]).is_err()
        );
        assert!(validate_read_only_args(&["branch".into(), "--for".into()]).is_err());
        assert!(validate_read_only_args(&["log".into(), "--exec-path=/tmp".into()]).is_err());
    }
}
