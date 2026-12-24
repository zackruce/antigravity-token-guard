mod budget;
mod checks;
mod git_safe;
mod mcp;
mod outline;
mod path_guard;
mod search;
mod snapshot;

use std::env;
use std::io::{self, IsTerminal, Read};
use std::path::PathBuf;
use std::process::ExitCode;

use serde_json::Value;

use crate::checks::{run_checks, ChecksRequest};
use crate::outline::{run_batch_outline, OutlineRequest};
use crate::search::{run_batch_search, SearchRequest};
use crate::snapshot::{generate_snapshot, snapshot_hook_json};

fn print_help() {
    println!(
        "atg-fast v{} - Fast Rust acceleration engine for Antigravity Token Guard\n\n\
         Usage:\n\
         \x20 atg-fast mcp [--cwd DIR]             Start stdio JSON-RPC 2.0 MCP server\n\
         \x20 atg-fast snapshot [--cwd DIR] [--raw] Emit SessionStart hook JSON (or --raw text)\n\
         \x20 atg-fast search --json <JSON>        Run batch_search via CLI\n\
         \x20 atg-fast outline --json <JSON>       Run batch_outline via CLI\n\
         \x20 atg-fast checks --json <JSON>        Run run_checks via CLI\n\
         \x20 atg-fast version                     Print version\n",
        env!("CARGO_PKG_VERSION")
    );
}

fn default_cwd(explicit: Option<String>) -> PathBuf {
    if let Some(dir) = explicit.filter(|s| !s.trim().is_empty()) {
        return PathBuf::from(dir);
    }
    if let Ok(env_dir) = env::var("ATG_FAST_CWD") {
        if !env_dir.trim().is_empty() {
            return PathBuf::from(env_dir);
        }
    }
    env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn parse_flag_value(args: &[String], flag: &str) -> Option<String> {
    for i in 0..args.len() {
        if args[i] == flag {
            return args.get(i + 1).cloned();
        }
        if let Some(rest) = args[i].strip_prefix(&format!("{flag}=")) {
            return Some(rest.to_string());
        }
    }
    None
}

fn read_json_arg_or_stdin(args: &[String]) -> Result<String, String> {
    if let Some(inline) = parse_flag_value(args, "--json") {
        return Ok(inline);
    }
    if !io::stdin().is_terminal() {
        let mut buf = String::new();
        io::stdin()
            .read_to_string(&mut buf)
            .map_err(|e| format!("failed reading stdin: {e}"))?;
        if !buf.trim().is_empty() {
            return Ok(buf);
        }
    }
    Err("expected --json <payload> or JSON on stdin".into())
}

fn extract_hook_cwd_from_stdin() -> Option<String> {
    if io::stdin().is_terminal() {
        return None;
    }
    let mut buf = String::new();
    let _ = io::stdin().take(262_144).read_to_string(&mut buf);
    let trimmed = buf.trim();
    if trimmed.is_empty() {
        return None;
    }
    let val: Value = serde_json::from_str(trimmed).ok()?;
    for key in [
        "cwd",
        "workspacePath",
        "workspace_path",
        "projectRoot",
        "root",
    ] {
        if let Some(s) = val.get(key).and_then(|v| v.as_str()) {
            if !s.trim().is_empty() {
                return Some(s.to_string());
            }
        }
    }
    None
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    let Some(cmd) = args.first().map(|s| s.as_str()) else {
        print_help();
        return ExitCode::SUCCESS;
    };
    let rest = &args[1..];

    match cmd {
        "help" | "-h" | "--help" => {
            print_help();
            ExitCode::SUCCESS
        }
        "version" | "-v" | "--version" => {
            println!("atg-fast {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        "mcp" => {
            let cwd = default_cwd(parse_flag_value(rest, "--cwd"));
            if let Err(e) = mcp::serve_stdio(cwd) {
                eprintln!("atg-fast mcp error: {e}");
                return ExitCode::FAILURE;
            }
            ExitCode::SUCCESS
        }
        "snapshot" => {
            let raw_mode = rest.iter().any(|a| a == "--raw");
            let explicit = parse_flag_value(rest, "--cwd");
            let stdin_cwd = if explicit.is_none() && !raw_mode {
                extract_hook_cwd_from_stdin()
            } else {
                None
            };
            let cwd = default_cwd(explicit.or(stdin_cwd));
            if !cwd.is_dir() {
                if raw_mode {
                    eprintln!("invalid cwd: {}", cwd.display());
                    return ExitCode::FAILURE;
                }
                // Fail-open in hook mode
                println!("{{}}");
                return ExitCode::SUCCESS;
            }
            if raw_mode {
                println!("{}", generate_snapshot(&cwd));
            } else {
                println!("{}", snapshot_hook_json(&cwd));
            }
            ExitCode::SUCCESS
        }
        "search" => {
            let cwd = default_cwd(parse_flag_value(rest, "--cwd"));
            let raw = match read_json_arg_or_stdin(rest) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast search error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let req: SearchRequest = match serde_json::from_str(&raw) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast search invalid JSON: {e}");
                    return ExitCode::FAILURE;
                }
            };
            match run_batch_search(&cwd, req) {
                Ok(out) => {
                    print!("{out}");
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("atg-fast search error: {e}");
                    ExitCode::FAILURE
                }
            }
        }
        "outline" => {
            let cwd = default_cwd(parse_flag_value(rest, "--cwd"));
            let raw = match read_json_arg_or_stdin(rest) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast outline error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let req: OutlineRequest = match serde_json::from_str(&raw) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast outline invalid JSON: {e}");
                    return ExitCode::FAILURE;
                }
            };
            match run_batch_outline(&cwd, req) {
                Ok(out) => {
                    print!("{out}");
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("atg-fast outline error: {e}");
                    ExitCode::FAILURE
                }
            }
        }
        "checks" => {
            let cwd = default_cwd(parse_flag_value(rest, "--cwd"));
            let raw = match read_json_arg_or_stdin(rest) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast checks error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let req: ChecksRequest = match serde_json::from_str(&raw) {
                Ok(r) => r,
                Err(e) => {
                    eprintln!("atg-fast checks invalid JSON: {e}");
                    return ExitCode::FAILURE;
                }
            };
            match run_checks(&cwd, req) {
                Ok(out) => {
                    print!("{out}");
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("atg-fast checks error: {e}");
                    ExitCode::FAILURE
                }
            }
        }
        other => {
            eprintln!("Unknown command: {other}");
            print_help();
            ExitCode::from(2)
        }
    }
}
