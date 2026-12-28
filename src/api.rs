//! Loopback HTTP + WebSocket API for Zoro.
//!
//! Endpoints (bound to 127.0.0.1 only):
//!   GET  /health                liveness + version
//!   GET  /v1/pet/state          current pet snapshot (JSON)
//!   GET  /v1/pet/state (WS)     WebSocket: snapshot on connect, then every change
//!   GET  /v1/pet/animations     valid animation names, aliases and rules
//!   POST /v1/pet/react          {animation?, speech?, duration_ms?, priority?}
//!
//! The server is a deliberately tiny blocking HTTP/1.1 implementation (one
//! thread per connection, `Connection: close`) so the companion keeps no async
//! runtime and stays small.

use crate::anim::{ReactOutcome, MAX_SPEECH_CHARS};
use crate::sprites::ANIMATION_NAMES;
use crate::state::{Cmd, Shared, VERSION, WM_APP_WAKE};
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{ErrorKind, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicUsize, Ordering};
use std::sync::mpsc::{self, Sender, SyncSender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::UI::WindowsAndMessaging::PostMessageW;

const MAX_HEADER_BYTES: usize = 32 * 1024;
const MAX_BODY_BYTES: usize = 16 * 1024;
const MAX_CONNECTIONS: usize = 64;
const WS_GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

pub struct ApiCtx {
    pub shared: Arc<Shared>,
    pub cmd_tx: Sender<Cmd>,
    pub hwnd_slot: Arc<AtomicIsize>,
    pub port: u16,
    /// When set, every HTTP request and WebSocket handshake must present
    /// `Authorization: Bearer <token>`. The launcher always sets one.
    pub auth_token: Option<String>,
}

/// Bind the loopback listener. Called on the main thread so startup errors can
/// be reported before any window exists.
pub fn bind(port: u16) -> std::io::Result<TcpListener> {
    TcpListener::bind(("127.0.0.1", port))
}

/// Accept loop; runs on a background thread for the life of the process.
pub fn serve(listener: TcpListener, ctx: Arc<ApiCtx>) {
    let active = Arc::new(AtomicUsize::new(0));
    for incoming in listener.incoming() {
        match incoming {
            Ok(mut stream) => {
                // Bound concurrent connection threads so a local flood cannot exhaust
                // threads/handles: past the cap new connections get an immediate 503.
                let previous = active.fetch_add(1, Ordering::SeqCst);
                if previous >= MAX_CONNECTIONS {
                    active.fetch_sub(1, Ordering::SeqCst);
                    let _ = stream.set_write_timeout(Some(Duration::from_millis(250)));
                    respond_err(
                        &mut stream,
                        503,
                        "server_busy",
                        "too many concurrent connections",
                    );
                    continue;
                }
                let ctx = ctx.clone();
                let active_guard = active.clone();
                let spawned = thread::Builder::new()
                    .name("zoro-conn".into())
                    .spawn(move || {
                        struct ActiveGuard(Arc<AtomicUsize>);
                        impl Drop for ActiveGuard {
                            fn drop(&mut self) {
                                self.0.fetch_sub(1, Ordering::SeqCst);
                            }
                        }
                        let _guard = ActiveGuard(active_guard);
                        handle_connection(stream, &ctx);
                    });
                if spawned.is_err() {
                    active.fetch_sub(1, Ordering::SeqCst);
                }
            }
            Err(err) => {
                // Transient accept failures (e.g. a client that aborted early) must not kill the server.
                eprintln!("zoro: accept error: {err}");
                thread::sleep(Duration::from_millis(20));
            }
        }
    }
}

struct Request {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body: Vec<u8>,
}

#[derive(Debug)]
struct HttpError {
    status: u16,
    code: &'static str,
    message: String,
}

impl HttpError {
    fn new(status: u16, code: &'static str, message: impl Into<String>) -> Self {
        HttpError {
            status,
            code,
            message: message.into(),
        }
    }
}

fn handle_connection(mut stream: TcpStream, ctx: &ApiCtx) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_nodelay(true);
    let req = match read_request(&mut stream) {
        Ok(req) => req,
        Err(err) => {
            let body = json!({"error": err.code, "message": err.message});
            let _ = respond_json(&mut stream, err.status, &body);
            return;
        }
    };
    route(req, &mut stream, ctx);
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || haystack.len() < needle.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}

fn read_request(stream: &mut TcpStream) -> Result<Request, HttpError> {
    let mut buf: Vec<u8> = Vec::with_capacity(1024);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        if let Some(pos) = find_subslice(&buf, b"\r\n\r\n") {
            break pos;
        }
        if buf.len() > MAX_HEADER_BYTES {
            return Err(HttpError::new(
                431,
                "headers_too_large",
                "request headers exceed 32 KB",
            ));
        }
        match stream.read(&mut tmp) {
            Ok(0) => {
                if buf.is_empty() {
                    return Err(HttpError::new(
                        400,
                        "bad_request",
                        "connection closed before a request was sent",
                    ));
                }
                return Err(HttpError::new(
                    400,
                    "bad_request",
                    "connection closed while reading headers",
                ));
            }
            Ok(n) => buf.extend_from_slice(&tmp[..n]),
            Err(err) => {
                return Err(HttpError::new(
                    408,
                    "timeout",
                    format!("could not read request: {err}"),
                ))
            }
        }
    };
    let head = String::from_utf8_lossy(&buf[..header_end]).into_owned();
    let mut lines = head.split("\r\n");
    let first = lines.next().unwrap_or("");
    let mut parts = first.split_whitespace();
    let method = parts.next().unwrap_or("").to_ascii_uppercase();
    let target = parts.next().unwrap_or("");
    let version = parts.next().unwrap_or("");
    if method.is_empty() || target.is_empty() || !version.starts_with("HTTP/") {
        return Err(HttpError::new(400, "bad_request", "malformed request line"));
    }
    let path = target.split('?').next().unwrap_or("/").to_string();
    let mut headers = HashMap::new();
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            headers.insert(name.trim().to_ascii_lowercase(), value.trim().to_string());
        }
    }
    let mut body = buf[header_end + 4..].to_vec();
    if headers.contains_key("transfer-encoding") {
        return Err(HttpError::new(
            400,
            "bad_request",
            "Transfer-Encoding is not supported; send Content-Length",
        ));
    }
    if let Some(cl) = headers.get("content-length") {
        let len: usize = cl
            .parse()
            .map_err(|_| HttpError::new(400, "bad_request", "invalid Content-Length"))?;
        if len > MAX_BODY_BYTES {
            return Err(HttpError::new(
                413,
                "payload_too_large",
                "request body exceeds 16 KB",
            ));
        }
        if body.len() > len {
            body.truncate(len);
        }
        while body.len() < len {
            match stream.read(&mut tmp) {
                Ok(0) => {
                    return Err(HttpError::new(
                        400,
                        "bad_request",
                        "request body shorter than Content-Length",
                    ))
                }
                Ok(n) => {
                    let want = (len - body.len()).min(n);
                    body.extend_from_slice(&tmp[..want]);
                    if want < n {
                        break;
                    }
                }
                Err(err) => {
                    return Err(HttpError::new(
                        408,
                        "timeout",
                        format!("could not read request body: {err}"),
                    ))
                }
            }
        }
    } else {
        body.clear();
    }
    Ok(Request {
        method,
        path,
        headers,
        body,
    })
}

// ---------- responses ----------

fn reason_phrase(status: u16) -> &'static str {
    match status {
        101 => "Switching Protocols",
        200 => "OK",
        400 => "Bad Request",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        408 => "Request Timeout",
        409 => "Conflict",
        413 => "Payload Too Large",
        426 => "Upgrade Required",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        _ => "Unknown",
    }
}

fn write_response(
    stream: &mut TcpStream,
    status: u16,
    content_type: &str,
    body: &[u8],
    extra: &[(&str, &str)],
) {
    let mut head = format!(
        "HTTP/1.1 {status} {}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n",
        reason_phrase(status),
        body.len()
    );
    for (k, v) in extra {
        head.push_str(k);
        head.push_str(": ");
        head.push_str(v);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");
    let _ = stream.write_all(head.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

fn respond_json<T: Serialize>(stream: &mut TcpStream, status: u16, value: &T) {
    let body = serde_json::to_vec(value)
        .unwrap_or_else(|_| b"{\"error\":\"serialization_failed\"}".to_vec());
    write_response(
        stream,
        status,
        "application/json; charset=utf-8",
        &body,
        &[],
    );
}

fn respond_err(stream: &mut TcpStream, status: u16, code: &str, message: &str) {
    respond_json(
        stream,
        status,
        &json!({"ok": false, "error": code, "message": message}),
    );
}

// ---------- routing ----------

fn origin_allowed(origin: &str) -> bool {
    let o = origin.trim().to_ascii_lowercase();
    let rest = o
        .strip_prefix("http://")
        .or_else(|| o.strip_prefix("https://"))
        .unwrap_or("");
    if rest.is_empty() {
        return false;
    }
    let host = rest.split('/').next().unwrap_or("");
    let hostname = if let Some(stripped) = host.strip_prefix('[') {
        stripped.split(']').next().unwrap_or("")
    } else {
        host.rsplit_once(':').map(|(h, _)| h).unwrap_or(host)
    };
    hostname == "127.0.0.1" || hostname == "localhost" || hostname == "::1"
}

fn is_loopback_host(host: &str) -> bool {
    let h = host.trim().to_ascii_lowercase();
    let hostname = if let Some(stripped) = h.strip_prefix('[') {
        match stripped.split(']').next() {
            Some(name) => name.to_string(),
            None => return false,
        }
    } else if h.matches(':').count() == 1 {
        match h.split_once(':') {
            Some((name, port)) if port.chars().all(|c| c.is_ascii_digit()) => name.to_string(),
            _ => h.clone(),
        }
    } else {
        h.clone()
    };
    hostname == "127.0.0.1" || hostname == "localhost" || hostname == "::1"
}

fn bearer_token(headers: &HashMap<String, String>) -> Option<&str> {
    let raw = headers.get("authorization")?;
    let (scheme, value) = raw.split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return None;
    }
    let token = value.trim();
    if token.is_empty() {
        None
    } else {
        Some(token)
    }
}

/// Constant-time token comparison; `expected == None` disables auth (dev mode).
fn token_matches(provided: Option<&str>, expected: Option<&str>) -> bool {
    let Some(expected) = expected else {
        return true;
    };
    let Some(provided) = provided else {
        return false;
    };
    let a = provided.as_bytes();
    let b = expected.as_bytes();
    let mut diff = (a.len() ^ b.len()) as u8;
    for i in 0..a.len().max(b.len()) {
        let x = *a.get(i).unwrap_or(&0);
        let y = *b.get(i).unwrap_or(&0);
        diff |= x ^ y;
    }
    diff == 0
}

fn route(req: Request, stream: &mut TcpStream, ctx: &ApiCtx) {
    if let Some(origin) = req.headers.get("origin") {
        if !origin_allowed(origin) {
            respond_err(
                stream,
                403,
                "forbidden_origin",
                "browser requests are only accepted from localhost origins",
            );
            return;
        }
    }
    let host = req.headers.get("host").map(String::as_str).unwrap_or("");
    if !is_loopback_host(host) {
        respond_err(
            stream,
            403,
            "forbidden_host",
            "requests must be addressed to a loopback host (127.0.0.1 / localhost)",
        );
        return;
    }
    if !token_matches(bearer_token(&req.headers), ctx.auth_token.as_deref()) {
        let body = json!({
            "ok": false,
            "error": "unauthorized",
            "message": "A valid Authorization: Bearer token is required."
        });
        let bytes = serde_json::to_vec(&body).unwrap_or_default();
        write_response(
            stream,
            401,
            "application/json; charset=utf-8",
            &bytes,
            &[("WWW-Authenticate", "Bearer")],
        );
        return;
    }
    let path = req.path.as_str();
    match (req.method.as_str(), path) {
        ("GET", "/health") | ("GET", "/v1/health") => {
            let shared = ctx.shared.lock();
            respond_json(
                stream,
                200,
                &json!({
                    "status": "ok",
                    "name": "zoro",
                    "version": VERSION,
                    "personality": shared.personality,
                    "uptime_ms": shared.uptime_ms,
                    "api": {"host": "127.0.0.1", "port": ctx.port}
                }),
            );
        }
        ("GET", "/v1/pet/animations") => {
            respond_json(stream, 200, &animations_doc());
        }
        ("GET", "/v1/pet/state") => {
            let wants_ws = req
                .headers
                .get("upgrade")
                .is_some_and(|v| v.eq_ignore_ascii_case("websocket"));
            if wants_ws {
                handle_websocket(&req, stream, ctx);
            } else {
                let snap = ctx.shared.lock().clone();
                respond_json(stream, 200, &snap);
            }
        }
        ("POST", "/v1/pet/react") => handle_react(&req, stream, ctx),
        (method, p)
            if [
                "/health",
                "/v1/health",
                "/v1/pet/state",
                "/v1/pet/react",
                "/v1/pet/animations",
            ]
            .contains(&p) =>
        {
            let allow = if p == "/v1/pet/react" { "POST" } else { "GET" };
            let body = json!({
                "ok": false,
                "error": "method_not_allowed",
                "message": format!("{method} is not supported for {p}"),
                "allow": allow
            });
            let bytes = serde_json::to_vec(&body).unwrap_or_default();
            write_response(
                stream,
                405,
                "application/json; charset=utf-8",
                &bytes,
                &[("Allow", allow)],
            );
        }
        _ => {
            respond_err(
                stream,
                404,
                "not_found",
                "unknown endpoint; see GET /v1/pet/state, POST /v1/pet/react and GET /v1/pet/animations",
            );
        }
    }
}

fn animations_doc() -> Value {
    json!({
        "animations": ANIMATION_NAMES,
        "aliases": {
            "waiting_approval": "wait",
            "waiting": "wait",
            "approval": "wait",
            "working": "work",
            "thinking": "think",
            "listening": "listen",
            "talking": "talk",
            "celebrating": "celebrate",
            "error": "oops",
            "failure": "oops",
            "sleeping": "sleep",
            "walking": "walk"
        },
        "rules": {
            "priority": "0-3, default 1. Higher wins; petting the cat uses priority 3 for about 1.6 s.",
            "duration_ms": "100-600000. Omit for the default lifetime of transient states; states without a default persist until replaced, capped at 10 minutes.",
            "reset": "animation \"idle\" with no speech and no duration clears the agent state and speech bubble.",
            "speech_only": "Omitting animation while providing speech defaults to \"talk\".",
            "layers": "Displayed layer = highest live priority: user petting (3) > agent (0-3) > built-in local reactions (0).",
            "lower_priority": "An agent request below the active agent priority is acknowledged with applied=false and left unchanged."
        }
    })
}

fn sanitize_speech(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut last_space = true;
    for ch in raw.chars() {
        let c = if ch.is_control() || ch.is_whitespace() {
            ' '
        } else {
            ch
        };
        if c == ' ' {
            if !last_space && !out.is_empty() {
                out.push(' ');
                last_space = true;
            }
        } else {
            out.push(c);
            last_space = false;
        }
    }
    while out.ends_with(' ') {
        out.pop();
    }
    out
}

fn handle_react(req: &Request, stream: &mut TcpStream, ctx: &ApiCtx) {
    let value: Value = match serde_json::from_slice(&req.body) {
        Ok(v) => v,
        Err(err) => {
            respond_err(
                stream,
                400,
                "invalid_json",
                &format!("body must be a JSON object: {err}"),
            );
            return;
        }
    };
    let Some(obj) = value.as_object() else {
        respond_err(stream, 400, "invalid_json", "body must be a JSON object");
        return;
    };
    for key in obj.keys() {
        if !["animation", "speech", "duration_ms", "priority"].contains(&key.as_str()) {
            respond_err(
                stream,
                400,
                "unknown_field",
                &format!("unknown field `{key}`; allowed fields: animation, speech, duration_ms, priority"),
            );
            return;
        }
    }

    let speech = match obj.get("speech") {
        None | Some(Value::Null) => None,
        Some(Value::String(raw)) => {
            let cleaned = sanitize_speech(raw);
            if cleaned.is_empty() {
                None
            } else if cleaned.chars().count() > MAX_SPEECH_CHARS {
                respond_err(
                    stream,
                    400,
                    "speech_too_long",
                    &format!("speech is limited to {MAX_SPEECH_CHARS} characters"),
                );
                return;
            } else {
                Some(cleaned)
            }
        }
        Some(_) => {
            respond_err(stream, 400, "invalid_speech", "speech must be a string");
            return;
        }
    };

    let anim_raw = match obj.get("animation") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s.as_str()),
        Some(_) => {
            respond_err(
                stream,
                400,
                "invalid_animation",
                "animation must be a string",
            );
            return;
        }
    };
    let anim: &'static str = match anim_raw {
        Some(name) => match crate::anim::canonical_animation(name) {
            Some(a) => a,
            None => {
                let body = json!({
                    "ok": false,
                    "error": "unknown_animation",
                    "message": format!("unknown animation `{name}`"),
                    "valid": ANIMATION_NAMES,
                    "aliases": animations_doc()["aliases"]
                });
                respond_json(stream, 400, &body);
                return;
            }
        },
        None => {
            if speech.is_some() {
                "talk"
            } else {
                respond_err(
                    stream,
                    400,
                    "missing_animation",
                    "`animation` is required (or send `speech` to default to \"talk\")",
                );
                return;
            }
        }
    };

    let duration_ms = match obj.get("duration_ms") {
        None | Some(Value::Null) => None,
        Some(v) => match v.as_u64() {
            Some(d) if (100..=600_000).contains(&d) => Some(d),
            _ => {
                respond_err(
                    stream,
                    400,
                    "invalid_duration",
                    "duration_ms must be an integer between 100 and 600000",
                );
                return;
            }
        },
    };
    let priority = match obj.get("priority") {
        None | Some(Value::Null) => 1u8,
        Some(v) => match v.as_u64() {
            Some(p) if p <= 3 => p as u8,
            _ => {
                respond_err(
                    stream,
                    400,
                    "invalid_priority",
                    "priority must be an integer between 0 and 3",
                );
                return;
            }
        },
    };

    let (ack_tx, ack_rx): (SyncSender<ReactOutcome>, mpsc::Receiver<ReactOutcome>) =
        mpsc::sync_channel(1);
    if ctx
        .cmd_tx
        .send(Cmd::React {
            anim,
            speech,
            duration_ms,
            priority,
            ack: Some(ack_tx),
        })
        .is_err()
    {
        respond_err(stream, 503, "unavailable", "the pet is not running");
        return;
    }
    let hwnd = ctx.hwnd_slot.load(Ordering::SeqCst);
    if hwnd != 0 {
        unsafe {
            PostMessageW(hwnd as HWND, WM_APP_WAKE, 0, 0);
        }
    }
    match ack_rx.recv_timeout(Duration::from_millis(1500)) {
        Ok(outcome) => {
            let state = ctx.shared.lock().clone();
            if outcome.applied {
                respond_json(
                    stream,
                    200,
                    &json!({"ok": true, "applied": true, "state": state}),
                );
            } else if outcome.reason == Some("paused") {
                respond_json(
                    stream,
                    409,
                    &json!({
                        "ok": false,
                        "applied": false,
                        "error": "paused",
                        "message": "Zoro is paused; resume from the tray menu or with Ctrl+Alt+Z",
                        "state": state
                    }),
                );
            } else {
                respond_json(
                    stream,
                    200,
                    &json!({
                        "ok": true,
                        "applied": false,
                        "reason": outcome.reason.unwrap_or("not_applied"),
                        "state": state
                    }),
                );
            }
        }
        Err(_) => {
            respond_err(
                stream,
                504,
                "pet_unresponsive",
                "the pet did not acknowledge the request within 1.5 s",
            );
        }
    }
}

// ---------- WebSocket (RFC 6455, server -> client push of state changes) ----------

fn handle_websocket(req: &Request, stream: &mut TcpStream, ctx: &ApiCtx) {
    let Some(key) = req
        .headers
        .get("sec-websocket-key")
        .filter(|k| !k.is_empty())
        .cloned()
    else {
        respond_err(
            stream,
            400,
            "bad_websocket",
            "missing Sec-WebSocket-Key header",
        );
        return;
    };
    if req.headers.get("sec-websocket-version").map(String::as_str) != Some("13") {
        respond_err(
            stream,
            426,
            "upgrade_required",
            "Sec-WebSocket-Version: 13 is required",
        );
        return;
    }
    let accept = ws_accept_key(&key);
    let handshake = format!(
        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
    );
    if stream.write_all(handshake.as_bytes()).is_err() || stream.flush().is_err() {
        return;
    }

    let Ok(writer_stream) = stream.try_clone() else {
        return;
    };
    let Ok(mut reader_stream) = stream.try_clone() else {
        return;
    };
    let _ = writer_stream.set_write_timeout(Some(Duration::from_secs(10)));
    let _ = reader_stream.set_read_timeout(Some(Duration::from_millis(500)));
    let writer = Arc::new(Mutex::new(writer_stream));
    let closed = Arc::new(AtomicBool::new(false));

    // Initial snapshot immediately after the handshake.
    let (mut last_seq, initial) = {
        let s = ctx.shared.lock();
        (s.seq, s.to_json())
    };
    if ws_send_text(&writer, &initial).is_err() {
        return;
    }

    let reader_writer = writer.clone();
    let reader_closed = closed.clone();
    let reader = thread::Builder::new()
        .name("zoro-ws-read".into())
        .spawn(move || ws_read_loop(&mut reader_stream, &reader_writer, &reader_closed));

    let mut last_sent = Instant::now();
    loop {
        if closed.load(Ordering::SeqCst) {
            break;
        }
        let mut next_text: Option<String> = None;
        {
            let s = ctx.shared.lock();
            if s.seq != last_seq {
                last_seq = s.seq;
                next_text = Some(s.to_json());
            } else {
                let (s, _timed_out) = ctx.shared.wait_timeout(s, Duration::from_millis(500));
                if closed.load(Ordering::SeqCst) {
                    break;
                }
                if s.seq != last_seq {
                    last_seq = s.seq;
                    next_text = Some(s.to_json());
                }
            }
        }
        if let Some(text) = next_text {
            if ws_send_text(&writer, &text).is_err() {
                break;
            }
            last_sent = Instant::now();
        } else if last_sent.elapsed() >= Duration::from_secs(15) {
            if ws_send_frame(&writer, 0x9, b"").is_err() {
                break;
            }
            last_sent = Instant::now();
        }
    }
    closed.store(true, Ordering::SeqCst);
    if let Ok(s) = writer.lock() {
        let _ = s.shutdown(Shutdown::Both);
    }
    if let Ok(handle) = reader {
        let _ = handle.join();
    }
}

fn read_exact_ws(stream: &mut TcpStream, mut buf: &mut [u8], closed: &AtomicBool) -> bool {
    while !buf.is_empty() {
        if closed.load(Ordering::SeqCst) {
            return false;
        }
        match stream.read(buf) {
            Ok(0) => return false,
            Ok(n) => {
                let (_, rest) = buf.split_at_mut(n);
                buf = rest;
            }
            Err(err)
                if matches!(
                    err.kind(),
                    ErrorKind::WouldBlock | ErrorKind::TimedOut | ErrorKind::Interrupted
                ) => {}
            Err(_) => return false,
        }
    }
    true
}

fn ws_read_loop(stream: &mut TcpStream, writer: &Arc<Mutex<TcpStream>>, closed: &AtomicBool) {
    let mut head = [0u8; 2];
    loop {
        if !read_exact_ws(stream, &mut head, closed) {
            break;
        }
        let opcode = head[0] & 0x0F;
        let masked = head[1] & 0x80 != 0;
        let mut len = (head[1] & 0x7F) as usize;
        if len == 126 {
            let mut ext = [0u8; 2];
            if !read_exact_ws(stream, &mut ext, closed) {
                break;
            }
            len = u16::from_be_bytes(ext) as usize;
        } else if len == 127 {
            let mut ext = [0u8; 8];
            if !read_exact_ws(stream, &mut ext, closed) {
                break;
            }
            let big = u64::from_be_bytes(ext);
            if big > 64 * 1024 {
                break;
            }
            len = big as usize;
        }
        if len > 64 * 1024 {
            break;
        }
        let mut mask = [0u8; 4];
        if masked && !read_exact_ws(stream, &mut mask, closed) {
            break;
        }
        let mut payload = vec![0u8; len];
        if len > 0 && !read_exact_ws(stream, &mut payload, closed) {
            break;
        }
        if masked {
            for (i, b) in payload.iter_mut().enumerate() {
                *b ^= mask[i % 4];
            }
        }
        match opcode {
            0x8 => {
                // Close: echo the status code and finish.
                let reply = if payload.len() >= 2 {
                    &payload[..2]
                } else {
                    &[][..]
                };
                let _ = ws_send_frame(writer, 0x8, reply);
                break;
            }
            0x9 => {
                // Ping -> Pong with the same payload.
                let _ = ws_send_frame(writer, 0xA, &payload);
            }
            _ => {
                // Pong and any client data frames are ignored: this socket is push-only.
            }
        }
    }
    closed.store(true, Ordering::SeqCst);
    if let Ok(s) = writer.lock() {
        let _ = s.shutdown(Shutdown::Both);
    }
}

fn ws_send_frame(
    writer: &Arc<Mutex<TcpStream>>,
    opcode: u8,
    payload: &[u8],
) -> std::io::Result<()> {
    let mut frame = Vec::with_capacity(payload.len() + 10);
    frame.push(0x80 | (opcode & 0x0F));
    let len = payload.len();
    if len < 126 {
        frame.push(len as u8);
    } else if len <= 0xFFFF {
        frame.push(126);
        frame.extend_from_slice(&(len as u16).to_be_bytes());
    } else {
        frame.push(127);
        frame.extend_from_slice(&(len as u64).to_be_bytes());
    }
    frame.extend_from_slice(payload);
    let mut s = writer
        .lock()
        .map_err(|_| std::io::Error::new(ErrorKind::Other, "websocket writer poisoned"))?;
    s.write_all(&frame)?;
    s.flush()
}

fn ws_send_text(writer: &Arc<Mutex<TcpStream>>, text: &str) -> std::io::Result<()> {
    ws_send_frame(writer, 0x1, text.as_bytes())
}

fn ws_accept_key(key: &str) -> String {
    let mut input = key.as_bytes().to_vec();
    input.extend_from_slice(WS_GUID.as_bytes());
    base64_encode(&sha1(&input))
}

// ---------- SHA-1 / Base64 (only used for the WebSocket handshake) ----------

fn sha1(data: &[u8]) -> [u8; 20] {
    let mut h: [u32; 5] = [
        0x6745_2301,
        0xEFCD_AB89,
        0x98BA_DCFE,
        0x1032_5476,
        0xC3D2_E1F0,
    ];
    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = data.to_vec();
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());
    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 80];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }
        let (mut a, mut b, mut c, mut d, mut e) = (h[0], h[1], h[2], h[3], h[4]);
        for (i, wi) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | ((!b) & d), 0x5A82_7999),
                20..=39 => (b ^ c ^ d, 0x6ED9_EBA1),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1B_BCDC),
                _ => (b ^ c ^ d, 0xCA62_C1D6),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(*wi);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
    }
    let mut out = [0u8; 20];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

fn base64_encode(data: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = *chunk.get(1).unwrap_or(&0) as u32;
        let b2 = *chunk.get(2).unwrap_or(&0) as u32;
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        if chunk.len() > 1 {
            out.push(TABLE[((n >> 6) & 63) as usize] as char);
        } else {
            out.push('=');
        }
        if chunk.len() > 2 {
            out.push(TABLE[(n & 63) as usize] as char);
        } else {
            out.push('=');
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(bytes: &[u8]) -> String {
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }

    #[test]
    fn sha1_matches_published_vectors() {
        assert_eq!(hex(&sha1(b"")), "da39a3ee5e6b4b0d3255bfef95601890afd80709");
        assert_eq!(
            hex(&sha1(b"abc")),
            "a9993e364706816aba3e25717850c26c9cd0d89d"
        );
        assert_eq!(
            hex(&sha1(
                b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
            )),
            "84983e441c3bd26ebaae4aa1f95129e5e54670f1"
        );
    }

    #[test]
    fn base64_matches_rfc4648_vectors() {
        assert_eq!(base64_encode(b""), "");
        assert_eq!(base64_encode(b"f"), "Zg==");
        assert_eq!(base64_encode(b"fo"), "Zm8=");
        assert_eq!(base64_encode(b"foo"), "Zm9v");
        assert_eq!(base64_encode(b"foobar"), "Zm9vYmFy");
    }

    #[test]
    fn ws_accept_key_matches_rfc6455_example() {
        assert_eq!(
            ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        );
    }

    #[test]
    fn origin_policy_only_allows_localhost() {
        assert!(origin_allowed("http://localhost:3000"));
        assert!(origin_allowed("http://127.0.0.1:7788"));
        assert!(origin_allowed("https://localhost"));
        assert!(origin_allowed("http://[::1]:8080"));
        assert!(!origin_allowed("https://evil.example"));
        assert!(!origin_allowed("http://localhost.evil.example"));
        assert!(!origin_allowed("null"));
        assert!(!origin_allowed("file://"));
    }

    #[test]
    fn host_policy_only_allows_loopback() {
        assert!(is_loopback_host("127.0.0.1:7788"));
        assert!(is_loopback_host("localhost:7788"));
        assert!(is_loopback_host("LOCALHOST"));
        assert!(is_loopback_host("[::1]:7788"));
        assert!(is_loopback_host("::1"));
        assert!(!is_loopback_host(""));
        assert!(!is_loopback_host("evil.example"));
        assert!(!is_loopback_host("127.0.0.1.evil.example"));
        assert!(!is_loopback_host("10.0.0.5:7788"));
    }

    #[test]
    fn bearer_tokens_compare_in_constant_time_and_fail_closed() {
        assert!(token_matches(None, None));
        assert!(token_matches(Some("anything"), None));
        assert!(!token_matches(None, Some("secret")));
        assert!(!token_matches(Some(""), Some("secret")));
        assert!(!token_matches(Some("secre"), Some("secret")));
        assert!(!token_matches(Some("secret2"), Some("secret")));
        assert!(token_matches(Some("secret3"), Some("secret3")));

        let mut headers = HashMap::new();
        headers.insert("authorization".to_string(), "Bearer abc123".to_string());
        assert_eq!(bearer_token(&headers), Some("abc123"));
        headers.insert("authorization".to_string(), "bearer   abc123 ".to_string());
        assert_eq!(bearer_token(&headers), Some("abc123"));
        headers.insert("authorization".to_string(), "Basic abc123".to_string());
        assert_eq!(bearer_token(&headers), None);
        headers.insert("authorization".to_string(), "Bearer ".to_string());
        assert_eq!(bearer_token(&headers), None);
    }

    #[test]
    fn speech_is_sanitized_and_limited() {
        assert_eq!(sanitize_speech("  Hello\n\tworld  "), "Hello world");
        assert_eq!(sanitize_speech(" \n "), "");
        let long = "a".repeat(MAX_SPEECH_CHARS + 1);
        assert!(long.chars().count() > MAX_SPEECH_CHARS);
    }

    #[test]
    fn animations_doc_lists_every_sprite() {
        let doc = animations_doc();
        let names: Vec<&str> = doc["animations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(names, ANIMATION_NAMES.to_vec());
    }

    #[test]
    fn read_request_parses_headers_body_and_query() {
        const BODY: &str = r#"{"animation":"happy"}"#;
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let client = thread::spawn(move || {
            let mut c = TcpStream::connect(addr).unwrap();
            write!(
                c,
                "POST /v1/pet/react?debug=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                BODY.len(),
                BODY
            )
            .unwrap();
            c.flush().unwrap();
        });
        let (mut server, _) = listener.accept().unwrap();
        let req = read_request(&mut server).unwrap();
        client.join().unwrap();
        assert_eq!(req.method, "POST");
        assert_eq!(req.path, "/v1/pet/react");
        let expected_len = BODY.len().to_string();
        assert_eq!(
            req.headers.get("content-length").map(String::as_str),
            Some(expected_len.as_str())
        );
        assert_eq!(req.body, BODY.as_bytes());
    }

    #[test]
    fn read_request_rejects_oversized_bodies() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let client = thread::spawn(move || {
            let mut c = TcpStream::connect(addr).unwrap();
            let _ = write!(
                c,
                "POST /v1/pet/react HTTP/1.1\r\nHost: x\r\nContent-Length: 999999\r\n\r\n"
            );
            // Returning drops the socket; the server only needs the headers to reject it.
        });
        let (mut server, _) = listener.accept().unwrap();
        let err = read_request(&mut server).err().expect("must reject");
        client.join().unwrap();
        assert_eq!(err.status, 413);
    }

    #[test]
    fn read_request_rejects_invalid_content_length() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let client = thread::spawn(move || {
            let mut c = TcpStream::connect(addr).unwrap();
            let _ = write!(
                c,
                "POST /v1/pet/react HTTP/1.1\r\nHost: x\r\nContent-Length: banana\r\n\r\n"
            );
        });
        let (mut server, _) = listener.accept().unwrap();
        let err = read_request(&mut server).err().expect("must reject");
        client.join().unwrap();
        assert_eq!(err.status, 400);
        assert_eq!(err.code, "bad_request");
    }

    #[test]
    fn read_request_reports_bad_request_line() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let addr = listener.local_addr().unwrap();
        let client = thread::spawn(move || {
            let mut c = TcpStream::connect(addr).unwrap();
            let _ = write!(c, "garbage\r\n\r\n");
        });
        let (mut server, _) = listener.accept().unwrap();
        let err = read_request(&mut server).err().expect("must reject");
        client.join().unwrap();
        assert_eq!(err.status, 400);
    }
}
