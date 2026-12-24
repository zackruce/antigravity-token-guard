# Antigravity Token Guard — Fast Rust Layer (`atg-fast`)

When `atg-fast` MCP tools are available, prefer them to collapse multi-turn exploration into single low-token calls:

1. **Explore in 1 turn:** Use `batch_search` (up to 12 queries across `text`, `regex`, `symbol`, `glob`, `fuzzy`, read-only `git`) instead of sequential search/glob calls.
2. **Outline before reading:** Use `batch_outline` (`outline`, `skeleton`, named `symbols`, or `lineRanges`) on 1–12 files before opening large files.
3. **Verify concurrently:** Use `run_checks` (up to 12 build/test/lint commands with `CI=1`, `failFast`, spam collapse, and failure-first budgeting) instead of sequential shell commands.
4. **Spill logs:** When output is capped at `8,800 B`, inspect the printed spill log path only if exact full lines are needed.
