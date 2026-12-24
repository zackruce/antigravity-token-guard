use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::checks::{run_checks, ChecksRequest};
use crate::outline::{run_batch_outline, OutlineRequest};
use crate::path_guard::resolve_confined_dir;
use crate::search::{run_batch_search, SearchRequest};

const MAX_MESSAGE_BYTES: usize = 1024 * 1024; // 1 MiB safety cap
const MAX_HEADER_LINE_BYTES: usize = 8 * 1024;
const MAX_HEADER_LINES: usize = 64;
#[cfg(test)]
pub const MAX_TOOL_SCHEMA_BYTES: usize = 1_280;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Framing {
    ContentLength,
    Ndjson,
}

fn tool_definitions() -> Vec<Value> {
    vec![
        json!({
            "name": "batch_search",
            "description": "Parallel multi-query code/path/git search (1-12 queries, <=8.8KB water-filled output with spill logs).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string"},
                                "mode": {"type": "string", "enum": ["text", "regex", "symbol", "glob", "fuzzy", "git"]},
                                "path": {"type": "string"},
                                "glob": {"type": "string"},
                                "outputMode": {"type": "string", "enum": ["content", "files_with_matches", "count"]},
                                "caseInsensitive": {"type": "boolean"},
                                "maxResults": {"type": "integer"}
                            },
                            "required": ["query"]
                        }
                    },
                    "cwd": {"type": "string"},
                    "maxBytes": {"type": "integer"}
                },
                "required": ["queries"]
            }
        }),
        json!({
            "name": "batch_outline",
            "description": "Multi-file symbol outline, skeleton, named symbol body extraction, or line ranges (1-12 files, cached).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "symbols": {"type": "array", "items": {"type": "string"}},
                                "lineRanges": {"type": "array", "items": {"type": "string"}},
                                "mode": {"type": "string", "enum": ["outline", "skeleton"]}
                            },
                            "required": ["path"]
                        }
                    },
                    "mode": {"type": "string", "enum": ["outline", "skeleton"]},
                    "cwd": {"type": "string"},
                    "maxBytes": {"type": "integer"}
                },
                "required": ["files"]
            }
        }),
        json!({
            "name": "run_checks",
            "description": "Run 1-12 build/test/lint checks concurrently with CI=1, shared 150s cap, failFast, spam collapse, and failure-first budgeting.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "commands": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "properties": {
                                "cmd": {"type": "string"},
                                "label": {"type": "string"},
                                "cwd": {"type": "string"}
                            },
                            "required": ["cmd"]
                        }
                    },
                    "failFast": {"type": "boolean"},
                    "timeoutSecs": {"type": "integer"},
                    "cwd": {"type": "string"},
                    "maxBytes": {"type": "integer"}
                },
                "required": ["commands"]
            }
        }),
    ]
}

fn read_bounded_line<R: BufRead>(
    reader: &mut R,
    buf: &mut String,
    max_bytes: usize,
) -> io::Result<usize> {
    buf.clear();
    let n = reader
        .by_ref()
        .take((max_bytes + 1) as u64)
        .read_line(buf)?;
    if n > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("frame line exceeded {max_bytes} byte cap"),
        ));
    }
    Ok(n)
}

fn read_frame<R: BufRead>(reader: &mut R) -> io::Result<Option<(Value, Framing)>> {
    loop {
        let mut line = String::new();
        let n = read_bounded_line(reader, &mut line, MAX_MESSAGE_BYTES)?;
        if n == 0 {
            return Ok(None);
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if trimmed.starts_with('{') || trimmed.starts_with('[') {
            let val: Value = serde_json::from_str(trimmed)
                .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
            return Ok(Some((val, Framing::Ndjson)));
        }

        // Content-Length header framing
        let mut content_len: Option<usize> = None;
        let mut header_line = line;
        let mut header_count = 0usize;
        loop {
            let h = header_line.trim();
            if h.is_empty() {
                break;
            }
            header_count += 1;
            if header_count > MAX_HEADER_LINES {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "too many Content-Length headers",
                ));
            }
            if let Some((k, v)) = h.split_once(':') {
                if k.trim().eq_ignore_ascii_case("content-length") {
                    content_len = v.trim().parse::<usize>().ok();
                }
            }
            let r = read_bounded_line(reader, &mut header_line, MAX_HEADER_LINE_BYTES)?;
            if r == 0 {
                return Ok(None);
            }
        }
        let len = content_len.ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidData, "missing Content-Length header")
        })?;
        if len > MAX_MESSAGE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("Content-Length exceeded {MAX_MESSAGE_BYTES} byte cap"),
            ));
        }
        let mut body = vec![0u8; len];
        reader.read_exact(&mut body)?;
        let val: Value = serde_json::from_slice(&body)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        return Ok(Some((val, Framing::ContentLength)));
    }
}

fn write_frame<W: Write>(writer: &mut W, payload: &Value, framing: Framing) -> io::Result<()> {
    let encoded = serde_json::to_string(payload).map_err(io::Error::other)?;
    match framing {
        Framing::ContentLength => {
            write!(
                writer,
                "Content-Length: {}\r\n\r\n{}",
                encoded.len(),
                encoded
            )?;
        }
        Framing::Ndjson => {
            writeln!(writer, "{encoded}")?;
        }
    }
    writer.flush()
}

fn file_uri_to_path(uri: &str) -> Option<PathBuf> {
    let stripped = uri.strip_prefix("file://")?;
    let decoded = stripped.replace("%20", " ");
    #[cfg(windows)]
    let cleaned = decoded
        .strip_prefix('/')
        .unwrap_or(&decoded)
        .replace('/', "\\");
    #[cfg(not(windows))]
    let cleaned = decoded;
    let p = PathBuf::from(cleaned);
    if p.is_dir() {
        Some(p)
    } else {
        None
    }
}

fn resolve_safe_cwd(base: &Path, requested: Option<&str>) -> Result<PathBuf, String> {
    resolve_confined_dir(base, requested)
}

fn dispatch_tool(base_cwd: &Path, name: &str, mut args: Value) -> (String, bool) {
    let req_cwd = args
        .get("cwd")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let resolved_cwd = match resolve_safe_cwd(base_cwd, req_cwd.as_deref()) {
        Ok(p) => p,
        Err(e) => return (format!("ERROR: {e}"), true),
    };
    if let Some(obj) = args.as_object_mut() {
        obj.remove("cwd");
    }

    let res = match name {
        "batch_search" => serde_json::from_value::<SearchRequest>(args)
            .map_err(|e| format!("invalid batch_search args: {e}"))
            .and_then(|req| run_batch_search(&resolved_cwd, req)),
        "batch_outline" => serde_json::from_value::<OutlineRequest>(args)
            .map_err(|e| format!("invalid batch_outline args: {e}"))
            .and_then(|req| run_batch_outline(&resolved_cwd, req)),
        "run_checks" => serde_json::from_value::<ChecksRequest>(args)
            .map_err(|e| format!("invalid run_checks args: {e}"))
            .and_then(|req| run_checks(&resolved_cwd, req)),
        other => Err(format!("unknown tool: {other}")),
    };

    match res {
        Ok(text) => (text, false),
        Err(err) => (format!("ERROR: {err}"), true),
    }
}

pub fn serve_stdio(initial_cwd: PathBuf) -> io::Result<()> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = BufReader::new(stdin.lock());
    let mut writer = stdout.lock();
    serve_io(&mut reader, &mut writer, initial_cwd)
}

fn serve_io<R: BufRead, W: Write>(
    reader: &mut R,
    writer: &mut W,
    initial_cwd: PathBuf,
) -> io::Result<()> {
    let mut active_cwd = initial_cwd;
    let mut client_supports_roots = false;
    let mut roots_seq: u64 = 0;

    while let Some((msg, framing)) = read_frame(reader)? {
        // Handle non-blocking response to our server-initiated `roots/list` request
        if msg.get("method").is_none()
            && msg
                .get("id")
                .and_then(|v| v.as_str())
                .map(|s| s.starts_with("atg-roots-"))
                .unwrap_or(false)
        {
            if let Some(roots) = msg
                .get("result")
                .and_then(|r| r.get("roots"))
                .and_then(|r| r.as_array())
            {
                for root in roots {
                    if let Some(uri) = root.get("uri").and_then(|u| u.as_str()) {
                        if let Some(p) = file_uri_to_path(uri) {
                            active_cwd = p;
                            break;
                        }
                    }
                }
            }
            continue;
        }

        let Some(method) = msg.get("method").and_then(|m| m.as_str()) else {
            continue;
        };
        let id = msg.get("id").cloned();

        match method {
            "initialize" => {
                client_supports_roots = msg
                    .get("params")
                    .and_then(|p| p.get("capabilities"))
                    .and_then(|c| c.get("roots"))
                    .is_some();
                if let Some(req_id) = id {
                    let resp = json!({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": { "tools": {} },
                            "serverInfo": {
                                "name": "atg-fast",
                                "version": env!("CARGO_PKG_VERSION")
                            }
                        }
                    });
                    write_frame(writer, &resp, framing)?;
                }
            }
            "notifications/initialized" | "notifications/roots/list_changed" => {
                if client_supports_roots {
                    roots_seq += 1;
                    let roots_req = json!({
                        "jsonrpc": "2.0",
                        "id": format!("atg-roots-{roots_seq}"),
                        "method": "roots/list",
                        "params": {}
                    });
                    write_frame(writer, &roots_req, framing)?;
                }
            }
            "notifications/cancelled" => {}
            "ping" => {
                if let Some(req_id) = id {
                    write_frame(
                        writer,
                        &json!({"jsonrpc": "2.0", "id": req_id, "result": {}}),
                        framing,
                    )?;
                }
            }
            "tools/list" => {
                if let Some(req_id) = id {
                    let resp = json!({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": { "tools": tool_definitions() }
                    });
                    write_frame(writer, &resp, framing)?;
                }
            }
            "tools/call" => {
                let Some(req_id) = id else { continue };
                let params = msg.get("params").cloned().unwrap_or_else(|| json!({}));
                let tool_name = params
                    .get("name")
                    .and_then(|n| n.as_str())
                    .unwrap_or("")
                    .to_string();
                let tool_args = params
                    .get("arguments")
                    .cloned()
                    .unwrap_or_else(|| json!({}));

                let (text, is_error) = dispatch_tool(&active_cwd, &tool_name, tool_args);
                let resp = json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "isError": is_error
                    }
                });
                write_frame(writer, &resp, framing)?;
            }
            _ => {
                if let Some(req_id) = id {
                    let resp = json!({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": format!("Method not found: {method}")
                        }
                    });
                    write_frame(writer, &resp, framing)?;
                }
            }
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tool_schemas_stay_under_1280_bytes_each() {
        for tool in tool_definitions() {
            let name = tool["name"].as_str().unwrap();
            let serialized = serde_json::to_string(&tool).unwrap();
            assert!(
                serialized.len() <= MAX_TOOL_SCHEMA_BYTES,
                "tool {name} schema is {}B (> {}B)",
                serialized.len(),
                MAX_TOOL_SCHEMA_BYTES
            );
        }
    }

    #[test]
    fn reads_both_content_length_and_ndjson_frames() {
        let body = r#"{"jsonrpc":"2.0","id":1,"method":"ping"}"#;
        let cl = format!("Content-Length: {}\r\n\r\n{}", body.len(), body);
        let mut r1 = BufReader::new(cl.as_bytes());
        let (v1, f1) = read_frame(&mut r1).unwrap().unwrap();
        assert_eq!(v1["method"], "ping");
        assert!(f1 == Framing::ContentLength);

        let nd = format!("{body}\n");
        let mut r2 = BufReader::new(nd.as_bytes());
        let (v2, f2) = read_frame(&mut r2).unwrap().unwrap();
        assert_eq!(v2["method"], "ping");
        assert!(f2 == Framing::Ndjson);
    }

    #[test]
    fn tools_call_never_deadlocks_if_client_ignores_roots_list() {
        let input = concat!(
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"capabilities":{"roots":{}}}}"#,
            "\n",
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            "\n",
            r#"{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"run_checks","arguments":{"commands":[{"cmd":"echo mcp-ok","label":"smoke"}]}}}"#,
            "\n"
        );
        let mut reader = BufReader::new(input.as_bytes());
        let mut out = Vec::new();
        serve_io(&mut reader, &mut out, std::env::temp_dir()).unwrap();
        let text = String::from_utf8(out).unwrap();
        let frames: Vec<Value> = text
            .lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert!(frames
            .iter()
            .any(|f| f.get("method").and_then(|v| v.as_str()) == Some("roots/list")));
        let call_resp = frames
            .iter()
            .find(|f| f.get("id") == Some(&json!(2)))
            .expect("expected immediate tools/call response even without roots/list reply");
        assert_eq!(call_resp["result"]["isError"], json!(false));
        assert!(call_resp["result"]["content"][0]["text"]
            .as_str()
            .unwrap()
            .contains("[PASS] smoke"));
    }

    #[test]
    fn rejects_oversized_frames_before_unbounded_allocation() {
        // >1 MiB NDJSON line without newline
        let huge_ndjson = format!("{{\"a\":\"{}\"}}\n", "x".repeat(MAX_MESSAGE_BYTES + 64));
        let mut r1 = BufReader::new(huge_ndjson.as_bytes());
        let err1 = read_frame(&mut r1).unwrap_err();
        assert_eq!(err1.kind(), io::ErrorKind::InvalidData);

        // >1 MiB Content-Length header
        let huge_cl = format!("Content-Length: {}\r\n\r\n{{}}", MAX_MESSAGE_BYTES + 1);
        let mut r2 = BufReader::new(huge_cl.as_bytes());
        let err2 = read_frame(&mut r2).unwrap_err();
        assert_eq!(err2.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn dispatch_tool_preserves_relative_cwd_and_blocks_escape() {
        let base = std::env::temp_dir().join(format!("atg_fast_mcp_cwd_{}", std::process::id()));
        let ws = base.join("ws");
        let outside = base.join("outside");
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(ws.join("sub")).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        std::fs::write(ws.join("sub/hello.rs"), "pub fn greet() {}\n").unwrap();

        // Relative cwd "sub" must resolve against base_cwd (ws), not process cwd
        let (out, is_err) = dispatch_tool(
            &ws,
            "batch_outline",
            json!({
                "cwd": "sub",
                "files": [{"path": "hello.rs"}]
            }),
        );
        assert!(!is_err, "unexpected error: {out}");
        assert!(out.contains("greet"), "{out}");

        // Traversal outside workspace must be rejected
        let (esc_out, esc_err) = dispatch_tool(
            &ws,
            "batch_search",
            json!({
                "cwd": "../outside",
                "queries": [{"query": "x"}]
            }),
        );
        assert!(esc_err, "expected escape error, got: {esc_out}");
        assert!(esc_out.contains("escapes workspace root"), "{esc_out}");

        let _ = std::fs::remove_dir_all(&base);
    }
}
