# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :---: |
| `1.4.x` (stable) | Yes |
| `1.5.0-exp` (opt-in Rust `atg-fast`) | Experimental |
| `< 1.4.0` | No (upgrade to latest `1.4.x`) |

## Security Architecture Summary

Antigravity Token Guard's core Python pipeline is designed to run 100% locally with zero third-party Python dependencies and zero network calls:
- **Zero telemetry / zero AFK pings:** Scripts never contact external endpoints or send background LLM requests.
- **Strict command-wrapping allowlist (`bin/token_guard.py`):** `_is_safe_simple_command()` rejects pipes, redirects, subshells, `$`/`%`/backtick expansions, newlines, NUL bytes, empty `""`, and trailing `\"`, and verifies the target binary resolves before wrapping in `run_bounded.py -- <cmd>` (`shell=False`).
- **Fail-open isolation:** Hooks always exit `0` on malformed JSON or lock contention so Antigravity is never deadlocked, while atomic temp-file writes prevent state corruption.
- **Non-destructive install & clean uninstall:** Existing `GEMINI.md` and custom entries in `config/hooks.json` are backed up / preserved.
- **Opt-in Experimental Rust Engine (`crates/atg-fast/`, `install.py --experimental`):** Disabled by default and never installed unless explicitly requested. Contains zero `unsafe` blocks and zero network crates. `batch_search` enforces a strict read-only git allowlist (`git_safe.rs`) blocking config/RCE/mutating flags, and oversized spill logs are written to a private (`0700`/`0600` on Unix) FIFO directory. Note that the `run_checks` MCP tool is intentionally a local developer check runner that executes user/agent-supplied build/test/lint commands via the system shell (`cmd /C` / `sh -c`) with process-tree timeout cleanup and bounded capture—only enable the `atg-fast` MCP server in trusted local workspaces.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, submit a private report via the repository's **Security -> Advisories -> Report a vulnerability** tab on GitHub (`zackruce/antigravity-token-guard`) with:
1. Affected version, OS, and Python version.
2. Minimal reproduction payload or command.
3. Expected vs. actual security behavior.
