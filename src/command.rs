//! The "Ask Zoro" command bar: a small always-on-top window for typing a goal, approving or
//! denying safety requests, reading the result card/proof, and undoing a finished task.
//!
//! The bar talks to the Zoro brain over `ZORO_BRAIN_URL` (default `http://127.0.0.1:7790`)
//! and authenticates with `ZORO_BRAIN_TOKEN`, then `ZORO_AUTH_TOKEN`, then a `token.txt`
//! written next to the brain's data. Polling and HTTP run on a worker thread; the window
//! only reads shared state, so the pet never freezes while a task is running.

use crate::net;
use serde_json::{json, Value};
use std::ffi::c_void;
use std::path::PathBuf;
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicIsize, Ordering};
use std::sync::{LazyLock, Mutex, MutexGuard};
use std::thread;
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows_sys::Win32::Graphics::Gdi::{
    CreateFontW, CreatePen, CreateSolidBrush, DeleteObject, DrawTextW, FillRect, GetStockObject,
    RoundRect, SelectObject, SetBkColor, SetBkMode, SetTextColor, UpdateWindow, CLEARTYPE_QUALITY,
    CLIP_DEFAULT_PRECIS, DEFAULT_CHARSET, DT_CENTER, DT_END_ELLIPSIS, DT_NOPREFIX, DT_SINGLELINE,
    DT_VCENTER, FF_SWISS, FW_NORMAL, FW_SEMIBOLD, HBRUSH, HDC, HFONT, HGDIOBJ, HOLLOW_BRUSH,
    OUT_DEFAULT_PRECIS, PS_SOLID, TRANSPARENT,
};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::System::SystemServices::{SS_LEFT, SS_NOPREFIX};
use windows_sys::Win32::UI::Controls::{
    DRAWITEMSTRUCT, EM_SETCUEBANNER, EM_SETMARGINS, ODS_DISABLED, ODS_FOCUS, ODS_SELECTED,
    ODT_BUTTON,
};
use windows_sys::Win32::UI::HiDpi::{AdjustWindowRectExForDpi, GetDpiForSystem};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    EnableWindow, GetFocus, RegisterHotKey, SetFocus, UnregisterHotKey, MOD_ALT, MOD_CONTROL,
    MOD_NOREPEAT, VK_ESCAPE, VK_RETURN, VK_SPACE,
};
use windows_sys::Win32::UI::Shell::ShellExecuteW;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, GetClientRect, GetSystemMetrics, GetWindowRect,
    GetWindowTextLengthW, GetWindowTextW, IsChild, IsDialogMessageW, IsWindowVisible, LoadCursorW,
    LoadIconW, PostMessageW, RegisterClassExW, RegisterWindowMessageW, SendMessageW,
    SetForegroundWindow, SetWindowPos, SetWindowTextW, ShowWindow, BS_OWNERDRAW, EC_LEFTMARGIN,
    EC_RIGHTMARGIN, ES_AUTOHSCROLL, ES_AUTOVSCROLL, ES_LEFT, ES_MULTILINE, ES_READONLY,
    HWND_TOPMOST, IDC_ARROW, IDI_APPLICATION, MSG, SM_CXSCREEN, SM_CYSCREEN, SWP_NOACTIVATE,
    SWP_SHOWWINDOW, SW_HIDE, SW_SHOW, SW_SHOWNORMAL, WM_APP, WM_CLOSE, WM_COMMAND, WM_CTLCOLOREDIT,
    WM_CTLCOLORSTATIC, WM_DESTROY, WM_DRAWITEM, WM_ERASEBKGND, WM_HOTKEY, WM_SETFONT, WNDCLASSEXW,
    WS_BORDER, WS_CAPTION, WS_CHILD, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP, WS_SYSMENU,
    WS_TABSTOP, WS_VISIBLE, WS_VSCROLL,
};

const HOTKEY_COMMAND: i32 = 2;
const WM_APP_BAR: u32 = WM_APP + 3;

const IDOK: usize = 1;
const IDCANCEL: usize = 2;
const IDC_INPUT: usize = 101;
const IDC_ASK: usize = 102;
const IDC_STATUS: usize = 103;
const IDC_APPROVE: usize = 104;
const IDC_DENY: usize = 105;
const IDC_UNDO: usize = 106;
const IDC_SETUP: usize = 107;
const IDC_HIDE: usize = 108;

const EM_SETSEL: u32 = 0x00B1;
const INITIAL_STATUS: &str = "Ready.\nType a goal above and press Enter. Zoro previews what it will do and asks before anything risky.\nEsc hides this window.";

// ---- Palette (kept in sync with the web UI: slate text on a soft blue-grey canvas) ----
const fn rgb(r: u8, g: u8, b: u8) -> COLORREF {
    (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
}
const COLOR_BG: COLORREF = rgb(246, 248, 252);
const COLOR_SURFACE: COLORREF = rgb(255, 255, 255);
const COLOR_STATUS_BG: COLORREF = rgb(248, 250, 252);
const COLOR_TEXT: COLORREF = rgb(15, 23, 42);
const COLOR_MUTED: COLORREF = rgb(90, 103, 125);
const COLOR_ACCENT: COLORREF = rgb(37, 99, 235);
const COLOR_ACCENT_PRESSED: COLORREF = rgb(29, 78, 216);
const COLOR_ACCENT_SOFT: COLORREF = rgb(239, 246, 255);
const COLOR_ACCENT_SOFT_PRESSED: COLORREF = rgb(219, 234, 254);
const COLOR_OK: COLORREF = rgb(21, 128, 61);
const COLOR_OK_PRESSED: COLORREF = rgb(22, 101, 52);
const COLOR_BAD: COLORREF = rgb(185, 28, 28);
const COLOR_BAD_SOFT_PRESSED: COLORREF = rgb(254, 226, 226);
const COLOR_BORDER: COLORREF = rgb(203, 213, 225);
const COLOR_BORDER_SOFT: COLORREF = rgb(226, 232, 240);
const COLOR_NEUTRAL_PRESSED: COLORREF = rgb(226, 232, 240);
const COLOR_DISABLED_BG: COLORREF = rgb(241, 245, 249);
const COLOR_DISABLED_TEXT: COLORREF = rgb(148, 163, 184);
const COLOR_WHITE: COLORREF = rgb(255, 255, 255);

const CUE_TEXT: &str = "e.g. Create notes.txt with the word hello";
const HEADING_TEXT: &str = "What should Zoro do?";
const SUBHINT_TEXT: &str =
    "Type a goal in plain English. Zoro plans, asks before risky steps, and shows proof.";
const FOOTER_TEXT: &str = "Enter to send  ·  Esc to hide  ·  Ctrl+Alt+Space toggles this window";

// ---- Layout (logical pixels at 96 DPI; scaled by the system DPI at creation) ----
const BAR_W: i32 = 640;
const BAR_H: i32 = 300;
const MARGIN: i32 = 20;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct LayoutRect {
    x: i32,
    y: i32,
    w: i32,
    h: i32,
}

const RECT_HEADING: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 14,
    w: 460,
    h: 22,
};
const RECT_SUBHINT: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 38,
    w: BAR_W - 2 * MARGIN,
    h: 18,
};
const RECT_INPUT: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 62,
    w: 492,
    h: 32,
};
const RECT_ASK: LayoutRect = LayoutRect {
    x: MARGIN + 500,
    y: 62,
    w: 100,
    h: 32,
};
const RECT_STATUS: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 104,
    w: BAR_W - 2 * MARGIN,
    h: 108,
};
const RECT_APPROVE: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 224,
    w: 100,
    h: 34,
};
const RECT_DENY: LayoutRect = LayoutRect {
    x: MARGIN + 108,
    y: 224,
    w: 84,
    h: 34,
};
const RECT_UNDO: LayoutRect = LayoutRect {
    x: MARGIN + 200,
    y: 224,
    w: 84,
    h: 34,
};
const RECT_SETUP: LayoutRect = LayoutRect {
    x: MARGIN + 440,
    y: 224,
    w: 84,
    h: 34,
};
const RECT_HIDE: LayoutRect = LayoutRect {
    x: MARGIN + 532,
    y: 224,
    w: 68,
    h: 34,
};
const RECT_FOOTER: LayoutRect = LayoutRect {
    x: MARGIN,
    y: 272,
    w: BAR_W - 2 * MARGIN,
    h: 16,
};

static BAR_HWND: AtomicIsize = AtomicIsize::new(0);
static CONTROLS: LazyLock<Mutex<Option<Controls>>> = LazyLock::new(|| Mutex::new(None));
static STATE: LazyLock<Mutex<BarState>> = LazyLock::new(|| Mutex::new(BarState::default()));
static SHOWN_STATUS: LazyLock<Mutex<String>> =
    LazyLock::new(|| Mutex::new(String::from(INITIAL_STATUS)));

#[derive(Clone, Copy)]
struct Controls {
    input: isize,
    #[allow(dead_code)]
    ask: isize,
    status: isize,
    approve: isize,
    deny: isize,
    undo: isize,
    setup: isize,
    hide: isize,
    heading: isize,
    font: isize,
    font_bold: isize,
    font_small: isize,
    bg_brush: isize,
    edit_brush: isize,
    status_brush: isize,
}

#[derive(Default)]
struct PendingApproval {
    id: String,
    session_id: String,
    nonce: Option<String>,
    fingerprint: Option<String>,
}

struct Decision {
    session_id: String,
    approval_id: String,
    approve: bool,
    nonce: Option<String>,
    fingerprint: Option<String>,
}

struct BarState {
    /// Bumped for every new goal so stale workers stop updating the bar.
    generation: u64,
    status: String,
    can_approve: bool,
    can_undo: bool,
    pending: Option<PendingApproval>,
    decision: Option<Decision>,
    task_id: Option<String>,
    /// True while the status area shows the connection hint instead of a task update.
    hint_active: bool,
    /// True from the moment a goal is submitted until its worker stops polling.
    busy: bool,
}

impl Default for BarState {
    fn default() -> Self {
        Self {
            generation: 0,
            status: INITIAL_STATUS.to_string(),
            can_approve: false,
            can_undo: false,
            pending: None,
            decision: None,
            task_id: None,
            hint_active: false,
            busy: false,
        }
    }
}

fn state() -> MutexGuard<'static, BarState> {
    STATE
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

// ---------------------------------------------------------------------------------------
// Brain configuration
// ---------------------------------------------------------------------------------------

pub fn brain_url() -> String {
    std::env::var("ZORO_BRAIN_URL")
        .ok()
        .map(|value| value.trim().trim_end_matches('/').to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| "http://127.0.0.1:7790".to_string())
}

pub fn brain_token() -> Option<String> {
    for key in ["ZORO_BRAIN_TOKEN", "ZORO_AUTH_TOKEN"] {
        if let Ok(value) = std::env::var(key) {
            let value = value.trim().to_string();
            if !value.is_empty() {
                return Some(value);
            }
        }
    }
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(dir) = std::env::var("ZORO_DATA_DIR") {
        if !dir.trim().is_empty() {
            candidates.push(PathBuf::from(dir.trim()).join("token.txt"));
        }
    }
    if let Ok(appdata) = std::env::var("APPDATA") {
        if !appdata.trim().is_empty() {
            candidates.push(PathBuf::from(appdata.trim()).join("Zoro").join("token.txt"));
        }
    }
    for path in candidates {
        if let Ok(text) = std::fs::read_to_string(&path) {
            let token = text.trim().to_string();
            if !token.is_empty() {
                return Some(token);
            }
        }
    }
    None
}

fn percent_encode(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

fn api(method: &str, path: &str, body: Option<&str>) -> Result<(u16, Value), String> {
    let url = format!("{}{}", brain_url(), path);
    let token = brain_token();
    let response = net::request(method, &url, token.as_deref(), body, 30_000)?;
    let value = serde_json::from_str::<Value>(&response.body).unwrap_or(Value::Null);
    Ok((response.status, value))
}

fn error_from(status: u16, body: &Value) -> String {
    let code = body
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("request_failed");
    let message = body
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("The brain refused the request.");
    format!("{code}: {message} ({status})")
}

/// Turn a brain error into a short, actionable message for the command bar.
/// Technical codes stay out of the status box unless there is nothing friendlier to say.
fn friendly_error(status: u16, body: &Value) -> String {
    let code = body
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("request_failed");
    let message = body
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("The brain refused the request.");
    match code {
        "planner_unavailable" => planner_unavailable_text(None),
        "api_key_required" | "connection_unavailable" | "connection_store_error"
        | "vault_unavailable" => format!(
            "The active model connection needs attention.\n{message}\nClick Setup… to check or replace the API key."
        ),
        "rate_limited" | "daily_limit_reached" | "queue_full" => {
            format!("Zoro is busy right now.\n{message}")
        }
        "invalid_goal" | "validation_error" => message.to_string(),
        _ if status == 401 || status == 403 => {
            "The brain rejected this window's access token.\nRestart Zoro from the tray so the app and brain share the same token."
                .to_string()
        }
        _ if status == 503 => {
            format!("Zoro isn't ready yet: {message}\nClick Setup… to check your model connection.")
        }
        _ => format!("Zoro could not start that: {code}: {message} ({status})"),
    }
}

/// Explain why no planner is available, tailored to the active connection.
fn planner_unavailable_text(health: Option<&Value>) -> String {
    let demo = health
        .and_then(|h| h.get("connection_kind"))
        .and_then(Value::as_str)
        == Some("demo");
    if demo {
        "The Demo brain is active, and it only runs scripted simulation tasks.\nClick Setup… and add a real model provider (OpenAI, Gemini, Anthropic, OpenRouter or local Ollama), then ask again."
            .to_string()
    } else {
        "No model connection is ready.\nClick Setup… to add a provider key (OpenAI, Gemini, Anthropic, OpenRouter or local Ollama), then press Ask again."
            .to_string()
    }
}

/// Human-readable provider label for the status line.
fn connection_kind_label(kind: &str) -> &str {
    match kind {
        "openai" => "OpenAI",
        "openai_compatible" => "OpenAI-compatible",
        "demo" => "Demo",
        other => other,
    }
}

/// Friendly idle status derived from `/health`, so the bar explains setup gaps before a task fails.
/// `active_name` is the friendly name of the active connection (the health payload only has its id).
fn connection_hint(health: Option<&Value>, brain_url: &str, active_name: Option<&str>) -> String {
    let Some(health) = health else {
        return format!(
            "Can't reach the Zoro brain at {brain_url}.\nStart Zoro from the tray menu, or check Setup… once the brain is running."
        );
    };
    let ready = health
        .get("planner_available")
        .and_then(|p| p.get("openai"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let kind = health.get("connection_kind").and_then(Value::as_str);
    let active = health.get("active_connection").and_then(Value::as_str);
    if ready {
        return match active {
            Some(id) => format!(
                "Connected: {} ({}).\nType a goal above and press Enter. Zoro asks before anything risky.",
                active_name.filter(|name| !name.trim().is_empty()).unwrap_or(id),
                connection_kind_label(kind.unwrap_or("model"))
            ),
            None => "Connected using environment credentials.\nType a goal above and press Enter. Zoro asks before anything risky."
                .to_string(),
        };
    }
    if kind == Some("demo") {
        "The Demo brain is active. It only runs scripted simulation tasks.\nClick Setup… to add a model provider (OpenAI, Gemini, Anthropic, OpenRouter or local Ollama)."
            .to_string()
    } else {
        "No model connection is set up yet.\nClick Setup… to add a provider key (OpenAI, Gemini, Anthropic, OpenRouter or local Ollama), or choose Demo brain for scripted tests."
            .to_string()
    }
}

/// Resolve the active connection's display name from `/v1/connections` (best effort).
fn active_connection_name(health: &Value) -> Option<String> {
    let active_id = health.get("active_connection").and_then(Value::as_str)?;
    let (code, body) = api("GET", "/v1/connections", None).ok()?;
    if code >= 400 {
        return None;
    }
    body.get("connections")?
        .as_array()?
        .iter()
        .find(|conn| conn.get("id").and_then(Value::as_str) == Some(active_id))
        .and_then(|conn| conn.get("name").and_then(Value::as_str))
        .map(str::to_string)
}

/// While the bar is idle between goals, refresh the connection hint from `/health`.
fn refresh_connection_hint() {
    let (generation, can_refresh) = {
        let st = state();
        let idle = !st.busy && (st.hint_active || st.task_id.is_none());
        (st.generation, idle)
    };
    if !can_refresh {
        return;
    }
    let url = brain_url();
    let _ = thread::Builder::new()
        .name("zoro-health".into())
        .spawn(move || {
            let health = match api("GET", "/health", None) {
                Ok((code, body)) if code < 400 => Some(body),
                _ => None,
            };
            let active_name = health
                .as_ref()
                .filter(|h| {
                    h.get("planner_available")
                        .and_then(|p| p.get("openai"))
                        .and_then(Value::as_bool)
                        .unwrap_or(false)
                })
                .and_then(active_connection_name);
            let hint = connection_hint(health.as_ref(), &url, active_name.as_deref());
            let mut st = state();
            let still_idle =
                st.generation == generation && !st.busy && (st.hint_active || st.task_id.is_none());
            if still_idle {
                st.status = hint;
                st.hint_active = true;
                drop(st);
                notify_ui();
            }
        });
}

// ---------------------------------------------------------------------------------------
// Worker side
// ---------------------------------------------------------------------------------------

fn notify_ui() {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if !hwnd.is_null() {
        unsafe {
            PostMessageW(hwnd, WM_APP_BAR, 0, 0);
        }
    }
}

fn set_status(
    generation: u64,
    status: String,
    can_approve: bool,
    can_undo: bool,
    pending: Option<PendingApproval>,
) {
    {
        let mut st = state();
        if st.generation != generation {
            return;
        }
        st.status = status;
        st.can_approve = can_approve;
        st.can_undo = can_undo;
        st.pending = pending;
        st.hint_active = false;
    }
    notify_ui();
}

fn start_task(goal: String) {
    let generation = {
        let mut st = state();
        st.generation = st.generation.wrapping_add(1);
        st.status = format!("Asking Zoro: {goal}");
        st.can_approve = false;
        st.can_undo = false;
        st.pending = None;
        st.decision = None;
        st.task_id = None;
        st.hint_active = false;
        st.busy = true;
        st.generation
    };
    notify_ui();
    let _ = thread::Builder::new()
        .name("zoro-ask".into())
        .spawn(move || {
            run_task(goal, generation);
            // The worker returns once the goal is settled (finished, failed or refused).
            let mut st = state();
            if st.generation == generation {
                st.busy = false;
            }
        });
}

fn run_task(goal: String, generation: u64) {
    let payload = json!({ "goal": goal, "auto_criteria": true }).to_string();
    let (status, body) = match api("POST", "/v1/tasks", Some(&payload)) {
        Ok(pair) => pair,
        Err(err) => {
            set_status(
                generation,
                format!(
                    "Could not reach the Zoro brain at {}.\n{err}\nStart the brain, or open Setup to check connections.",
                    brain_url()
                ),
                false,
                false,
                None,
            );
            return;
        }
    };
    if status >= 400 {
        let code = body.get("error").and_then(Value::as_str).unwrap_or("");
        let text = if code == "planner_unavailable" {
            let health = match api("GET", "/health", None) {
                Ok((code, value)) if code < 400 => Some(value),
                _ => None,
            };
            planner_unavailable_text(health.as_ref())
        } else {
            friendly_error(status, &body)
        };
        set_status(generation, text, false, false, None);
        return;
    }
    let Some(task_id) = body
        .get("task")
        .and_then(|task| task.get("id"))
        .and_then(Value::as_str)
        .map(str::to_string)
    else {
        set_status(
            generation,
            "The brain returned an unexpected response.".to_string(),
            false,
            false,
            None,
        );
        return;
    };
    {
        let mut st = state();
        if st.generation != generation {
            return;
        }
        st.task_id = Some(task_id.clone());
    }

    let deadline = Instant::now() + Duration::from_secs(30 * 60);
    loop {
        if Instant::now() > deadline {
            set_status(
                generation,
                "Stopped waiting after 30 minutes. The task may still be running; check the activity journal.".to_string(),
                false,
                false,
                None,
            );
            return;
        }

        let decision = {
            let mut st = state();
            if st.generation != generation {
                return;
            }
            st.decision.take()
        };
        if let Some(decision) = decision {
            let mut payload = json!({
                "approval_id": decision.approval_id,
                "decision": if decision.approve { "approve" } else { "deny" },
            });
            if decision.approve {
                if let Some(nonce) = &decision.nonce {
                    payload["nonce"] = json!(nonce);
                }
                if let Some(fingerprint) = &decision.fingerprint {
                    payload["fingerprint"] = json!(fingerprint);
                }
            }
            let path = format!("/v1/sessions/{}/approve", decision.session_id);
            match api("POST", &path, Some(&payload.to_string())) {
                Ok((code, response)) if code >= 400 => set_status(
                    generation,
                    format!(
                        "The decision was not accepted: {}",
                        error_from(code, &response)
                    ),
                    false,
                    false,
                    None,
                ),
                Ok(_) => set_status(
                    generation,
                    if decision.approve {
                        "Approved. Continuing…".to_string()
                    } else {
                        "Denied. Wrapping up…".to_string()
                    },
                    false,
                    false,
                    None,
                ),
                Err(err) => set_status(
                    generation,
                    format!("Could not send the decision: {err}"),
                    false,
                    false,
                    None,
                ),
            }
        }

        let (code, task) = match api("GET", &format!("/v1/tasks/{task_id}"), None) {
            Ok(pair) => pair,
            Err(err) => {
                set_status(
                    generation,
                    format!("Lost contact with the Zoro brain: {err}"),
                    false,
                    false,
                    None,
                );
                return;
            }
        };
        if code >= 400 {
            set_status(
                generation,
                format!("Could not read the task: {}", error_from(code, &task)),
                false,
                false,
                None,
            );
            return;
        }
        let status_name = task.get("status").and_then(Value::as_str).unwrap_or("");
        let text = describe_task(&task);
        match status_name {
            "completed" | "failed" | "cancelled" | "unverified" => {
                let can_undo = task
                    .get("undo_available")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                set_status(generation, text, false, can_undo, None);
                return;
            }
            "awaiting_approval" => {
                if let Some(pending) = task.get("pending_approval").filter(|p| p.is_object()) {
                    let info = PendingApproval {
                        id: pending
                            .get("id")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string(),
                        session_id: task
                            .get("session_id")
                            .and_then(Value::as_str)
                            .unwrap_or(&task_id)
                            .to_string(),
                        nonce: pending
                            .get("nonce")
                            .and_then(Value::as_str)
                            .map(str::to_string),
                        fingerprint: pending
                            .get("fingerprint")
                            .and_then(Value::as_str)
                            .map(str::to_string),
                    };
                    set_status(generation, text, !info.id.is_empty(), false, Some(info));
                } else {
                    set_status(generation, text, false, false, None);
                }
            }
            _ => set_status(generation, text, false, false, None),
        }
        thread::sleep(Duration::from_millis(350));
    }
}

/// Turn a task view into the multi-line text shown in the command bar.
fn describe_task(task: &Value) -> String {
    let status = task
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("unknown");
    let mut lines: Vec<String> = Vec::new();
    match status {
        "completed" | "failed" | "cancelled" | "unverified" => {
            if let Some(card) = task.get("result_card").filter(|c| c.is_object()) {
                let verified = card
                    .get("verified")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                let verdict = match (status, verified) {
                    ("completed", true) => "Completed — independently verified",
                    ("completed", false) => "Completed (not independently verified)",
                    ("unverified", _) => "Not verified — Zoro could not prove this was done",
                    ("failed", _) => "Failed",
                    ("cancelled", _) => "Cancelled",
                    _ => "Finished",
                };
                lines.push(verdict.to_string());
                if let Some(headline) = card.get("headline").and_then(Value::as_str) {
                    if !headline.is_empty() {
                        lines.push(headline.to_string());
                    }
                }
                if let Some(proof) = card.get("proof").and_then(Value::as_array) {
                    for item in proof.iter().take(4) {
                        let passed = item.get("passed").and_then(Value::as_bool).unwrap_or(false);
                        lines.push(format!(
                            "[{}] {} — {}",
                            if passed { "PASS" } else { "FAIL" },
                            item.get("description")
                                .and_then(Value::as_str)
                                .unwrap_or(""),
                            item.get("detail").and_then(Value::as_str).unwrap_or("")
                        ));
                    }
                }
                if let Some(next) = card.get("next_action").and_then(Value::as_str) {
                    if !next.is_empty() {
                        lines.push(next.to_string());
                    }
                }
            } else {
                let summary = task.get("summary").and_then(Value::as_str);
                lines.push(match summary {
                    Some(text) if !text.is_empty() => format!("Task {status}: {text}"),
                    _ => format!("Task {status}."),
                });
            }
        }
        "awaiting_approval" => {
            if let Some(pending) = task.get("pending_approval").filter(|p| p.is_object()) {
                lines.push("Approval needed".to_string());
                if let Some(summary) = pending.get("summary").and_then(Value::as_str) {
                    lines.push(summary.to_string());
                }
                if let Some(reasons) = pending.get("reasons").and_then(Value::as_array) {
                    for reason in reasons.iter().filter_map(Value::as_str).take(3) {
                        lines.push(format!("! {reason}"));
                    }
                }
                if let Some(checks) = pending.get("checks").and_then(Value::as_array) {
                    for check in checks.iter().take(2) {
                        let label = check
                            .get("message")
                            .and_then(Value::as_str)
                            .or_else(|| check.get("code").and_then(Value::as_str));
                        if let Some(label) = label {
                            lines.push(format!("safety check: {label}"));
                        }
                    }
                }
                lines.push("Choose Approve or Deny below.".to_string());
            } else {
                lines.push("Approval needed…".to_string());
            }
        }
        _ => {
            let heading = match status {
                "queued" => "Queued…",
                "planning" => "Planning…",
                _ => "Working…",
            };
            let progress = task
                .get("steps")
                .and_then(Value::as_array)
                .and_then(|steps| {
                    steps.iter().rev().find_map(|step| {
                        step.get("say")
                            .and_then(Value::as_str)
                            .filter(|say| !say.is_empty())
                    })
                });
            match progress {
                Some(say) => lines.push(format!("{heading} {say}")),
                None => lines.push(heading.to_string()),
            }
        }
    }
    lines.join("\n")
}

fn request_undo() {
    let (generation, task_id) = {
        let mut st = state();
        if !st.can_undo {
            return;
        }
        let Some(task_id) = st.task_id.clone() else {
            return;
        };
        st.can_undo = false;
        st.status = "Undoing…".to_string();
        (st.generation, task_id)
    };
    notify_ui();
    let _ = thread::Builder::new()
        .name("zoro-undo".into())
        .spawn(move || {
            let result = api("POST", &format!("/v1/tasks/{task_id}/undo"), None);
            let text = match result {
                Ok((code, body)) if code < 400 => {
                    let headline = body
                        .get("task")
                        .and_then(|task| task.get("result_card"))
                        .and_then(|card| card.get("headline"))
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    if headline.starts_with("Undone.") {
                        headline.to_string()
                    } else if !headline.is_empty() {
                        format!("Undone. {headline}")
                    } else {
                        "Undone. The workspace was restored.".to_string()
                    }
                }
                Ok((code, body)) => format!("Could not undo: {}", error_from(code, &body)),
                Err(err) => format!("Could not reach the Zoro brain: {err}"),
            };
            {
                let mut st = state();
                if st.generation == generation {
                    st.status = text;
                    st.can_undo = false;
                    st.can_approve = false;
                }
            }
            notify_ui();
        });
}

// ---------------------------------------------------------------------------------------
// UI side
// ---------------------------------------------------------------------------------------

fn controls() -> Option<Controls> {
    *CONTROLS
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// Multiline edit controls need CRLF line endings.
fn crlf(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\n', "\r\n")
}

fn refresh_ui() {
    let Some(c) = controls() else {
        return;
    };
    let (status, can_approve, can_undo) = {
        let st = state();
        (st.status.clone(), st.can_approve, st.can_undo)
    };
    {
        let mut shown = SHOWN_STATUS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if *shown != status {
            unsafe {
                SetWindowTextW(c.status as HWND, wide(&crlf(&status)).as_ptr());
            }
            *shown = status;
        }
    }
    unsafe {
        EnableWindow(c.approve as HWND, i32::from(can_approve));
        EnableWindow(c.deny as HWND, i32::from(can_approve));
        EnableWindow(c.undo as HWND, i32::from(can_undo));
    }
}

fn submit() {
    let Some(c) = controls() else {
        return;
    };
    let input = c.input as HWND;
    let length = unsafe { GetWindowTextLengthW(input) };
    if length <= 0 {
        return;
    }
    let mut buffer = vec![0u16; (length + 1) as usize];
    let copied = unsafe { GetWindowTextW(input, buffer.as_mut_ptr(), length + 1) };
    if copied <= 0 {
        return;
    }
    let goal = String::from_utf16_lossy(&buffer[..copied as usize])
        .trim()
        .to_string();
    if goal.is_empty() {
        return;
    }
    unsafe {
        SetWindowTextW(input, wide("").as_ptr());
    }
    start_task(goal);
}

fn decide(approve: bool) {
    {
        let mut st = state();
        if !st.can_approve {
            return;
        }
        let Some(pending) = st.pending.take() else {
            return;
        };
        st.can_approve = false;
        st.status = if approve {
            "Approving…".to_string()
        } else {
            "Denying…".to_string()
        };
        st.decision = Some(Decision {
            session_id: pending.session_id,
            approval_id: pending.id,
            approve,
            nonce: pending.nonce,
            fingerprint: pending.fingerprint,
        });
    }
    notify_ui();
}

fn hide_bar() {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if !hwnd.is_null() {
        unsafe {
            ShowWindow(hwnd, SW_HIDE);
        }
    }
}

/// Show (or focus) the command bar. Called from the tray menu too.
pub fn show_bar() {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if hwnd.is_null() {
        return;
    }
    unsafe {
        let screen_w = GetSystemMetrics(SM_CXSCREEN).max(1);
        let screen_h = GetSystemMetrics(SM_CYSCREEN).max(1);
        let mut rect: RECT = std::mem::zeroed();
        GetWindowRect(hwnd, &mut rect);
        let w = rect.right - rect.left;
        let h = rect.bottom - rect.top;
        let x = ((screen_w - w) / 2).max(0);
        let y = (screen_h / 8).max(0);
        ShowWindow(hwnd, SW_SHOW);
        SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            x,
            y,
            w,
            h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        );
        SetForegroundWindow(hwnd);
        if let Some(c) = controls() {
            let input = c.input as HWND;
            SetFocus(input);
            SendMessageW(input, EM_SETSEL, 0, -1);
        }
    }
    refresh_connection_hint();
}

/// Registered window message the launcher's tray menu posts to bring up the bar from
/// another process (registered so both processes resolve the same id).
fn show_bar_message() -> u32 {
    static ID: LazyLock<u32> = LazyLock::new(|| {
        let name = wide("ZoroShowCommandBar");
        unsafe { RegisterWindowMessageW(name.as_ptr()) }
    });
    *ID
}

/// Toggle the command bar (Ctrl+Alt+Space).
pub fn toggle_bar() {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if hwnd.is_null() {
        return;
    }
    if unsafe { IsWindowVisible(hwnd) } != 0 {
        hide_bar();
    } else {
        show_bar();
    }
}

fn open_url(url: &str) {
    let operation = wide("open");
    let file = wide(url);
    unsafe {
        ShellExecuteW(
            null_mut(),
            operation.as_ptr(),
            file.as_ptr(),
            null(),
            null(),
            SW_SHOWNORMAL,
        );
    }
}

/// Open the browser setup page for the configured brain.
pub fn open_setup() {
    let mut url = format!("{}/ui/setup", brain_url());
    if let Some(token) = brain_token() {
        url.push_str("?token=");
        url.push_str(&percent_encode(&token));
    }
    open_url(&url);
}

/// Open the browser activity journal for the configured brain.
pub fn open_journal() {
    let mut url = format!("{}/ui", brain_url());
    if let Some(token) = brain_token() {
        url.push_str("?token=");
        url.push_str(&percent_encode(&token));
    }
    open_url(&url);
}

fn on_command(id: usize) {
    match id {
        IDC_ASK | IDOK => submit(),
        IDC_APPROVE => decide(true),
        IDC_DENY => decide(false),
        IDC_UNDO => request_undo(),
        IDC_SETUP => open_setup(),
        IDC_HIDE | IDCANCEL => hide_bar(),
        _ => {}
    }
}

/// Enter activates the focused button, or sends the goal when the input (or anything else
/// non-button) has focus. Owner-drawn buttons do not register as a dialog default button,
/// so the keyboard path is handled explicitly here.
fn invoke_from_keyboard() {
    let focus = unsafe { GetFocus() };
    let Some(c) = controls() else {
        return;
    };
    let focus_id = focus as isize;
    match focus_id {
        id if id == c.approve => decide(true),
        id if id == c.deny => decide(false),
        id if id == c.undo => request_undo(),
        id if id == c.setup => open_setup(),
        id if id == c.hide => hide_bar(),
        _ => submit(),
    }
}

unsafe extern "system" fn bar_wndproc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    unsafe {
        match msg {
            WM_HOTKEY => {
                if wparam as i32 == HOTKEY_COMMAND {
                    toggle_bar();
                }
                0
            }
            WM_COMMAND => {
                let id = (wparam & 0xFFFF) as usize;
                on_command(id);
                0
            }
            WM_CLOSE => {
                // Hide instead of destroy so the hotkey and tray entry keep working.
                ShowWindow(hwnd, SW_HIDE);
                0
            }
            WM_APP_BAR => {
                refresh_ui();
                0
            }
            WM_ERASEBKGND => {
                paint_background(hwnd, wparam as HDC);
                1
            }
            WM_CTLCOLORSTATIC => color_static(wparam as HDC, lparam as HWND),
            WM_CTLCOLOREDIT => color_edit(wparam as HDC),
            WM_DRAWITEM => {
                draw_owner_button(lparam as *const DRAWITEMSTRUCT);
                1
            }
            WM_DESTROY => {
                UnregisterHotKey(hwnd, HOTKEY_COMMAND);
                release_resources();
                BAR_HWND.store(0, Ordering::SeqCst);
                0
            }
            _ if msg == show_bar_message() => {
                show_bar();
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }
}

fn paint_background(hwnd: HWND, hdc: HDC) {
    let Some(c) = controls() else {
        return;
    };
    let mut rect: RECT = unsafe { std::mem::zeroed() };
    unsafe {
        if GetClientRect(hwnd, &mut rect) != 0 {
            FillRect(hdc, &rect, c.bg_brush as HBRUSH);
        }
    }
}

fn color_static(hdc: HDC, control: HWND) -> LRESULT {
    let Some(c) = controls() else {
        return 0;
    };
    unsafe {
        if control as isize == c.status {
            // Read-only multiline edit: WM_CTLCOLORSTATIC gives us its colours too.
            SetTextColor(hdc, COLOR_TEXT);
            SetBkColor(hdc, COLOR_STATUS_BG);
            return c.status_brush as LRESULT;
        }
        SetBkMode(hdc, TRANSPARENT as i32);
        SetTextColor(
            hdc,
            if control as isize == c.heading {
                COLOR_TEXT
            } else {
                COLOR_MUTED
            },
        );
        GetStockObject(HOLLOW_BRUSH) as LRESULT
    }
}

fn color_edit(hdc: HDC) -> LRESULT {
    let Some(c) = controls() else {
        return 0;
    };
    unsafe {
        SetTextColor(hdc, COLOR_TEXT);
        SetBkColor(hdc, COLOR_SURFACE);
        c.edit_brush as LRESULT
    }
}

fn release_resources() {
    if let Some(c) = CONTROLS
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .take()
    {
        unsafe {
            for handle in [c.font, c.font_bold, c.font_small] {
                if handle != 0 {
                    DeleteObject(handle as HGDIOBJ);
                }
            }
            for handle in [c.bg_brush, c.edit_brush, c.status_brush] {
                if handle != 0 {
                    DeleteObject(handle as HGDIOBJ);
                }
            }
        }
    }
}

fn button_palette(id: usize, disabled: bool, pressed: bool) -> (COLORREF, COLORREF, COLORREF) {
    if disabled {
        return (COLOR_DISABLED_BG, COLOR_BORDER_SOFT, COLOR_DISABLED_TEXT);
    }
    match id {
        IDC_ASK => {
            let fill = if pressed {
                COLOR_ACCENT_PRESSED
            } else {
                COLOR_ACCENT
            };
            (fill, fill, COLOR_WHITE)
        }
        IDC_APPROVE => {
            let fill = if pressed { COLOR_OK_PRESSED } else { COLOR_OK };
            (fill, fill, COLOR_WHITE)
        }
        IDC_DENY => (
            if pressed {
                COLOR_BAD_SOFT_PRESSED
            } else {
                COLOR_SURFACE
            },
            COLOR_BAD,
            COLOR_BAD,
        ),
        IDC_SETUP => (
            if pressed {
                COLOR_ACCENT_SOFT_PRESSED
            } else {
                COLOR_ACCENT_SOFT
            },
            COLOR_ACCENT,
            COLOR_ACCENT,
        ),
        _ => (
            if pressed {
                COLOR_NEUTRAL_PRESSED
            } else {
                COLOR_SURFACE
            },
            COLOR_BORDER,
            COLOR_TEXT,
        ),
    }
}

fn draw_owner_button(dis: *const DRAWITEMSTRUCT) {
    if dis.is_null() {
        return;
    }
    let Some(c) = controls() else {
        return;
    };
    let dis = unsafe { &*dis };
    if dis.CtlType != ODT_BUTTON || dis.hDC.is_null() {
        return;
    }
    let id = dis.CtlID as usize;
    let disabled = dis.itemState & ODS_DISABLED != 0;
    let pressed = dis.itemState & ODS_SELECTED != 0;
    let focused = dis.itemState & ODS_FOCUS != 0;
    let (fill, border, text) = button_palette(id, disabled, pressed);
    let rc = dis.rcItem;
    let height = rc.bottom - rc.top;
    let radius = ((height as f32 * 0.32).round() as i32).max(4);
    let pen_width = ((height as f32 / 32.0).round() as i32).max(1);
    unsafe {
        let hdc = dis.hDC;
        SetBkMode(hdc, TRANSPARENT as i32);
        let brush = CreateSolidBrush(fill);
        let pen = CreatePen(PS_SOLID, pen_width, border);
        let old_brush = SelectObject(hdc, brush as HGDIOBJ);
        let old_pen = SelectObject(hdc, pen as HGDIOBJ);
        RoundRect(hdc, rc.left, rc.top, rc.right, rc.bottom, radius, radius);

        // Label, vertically centred and ellipsized if it ever overflows.
        let len = GetWindowTextLengthW(dis.hwndItem);
        let mut buffer = vec![0u16; (len + 1).max(1) as usize];
        let copied = if len > 0 {
            GetWindowTextW(dis.hwndItem, buffer.as_mut_ptr(), len + 1)
        } else {
            0
        };
        let old_font = SelectObject(hdc, c.font as HGDIOBJ);
        SetTextColor(hdc, text);
        let mut text_rect = RECT {
            left: rc.left + 8,
            top: rc.top,
            right: rc.right - 8,
            bottom: rc.bottom,
        };
        DrawTextW(
            hdc,
            buffer.as_ptr(),
            copied,
            &mut text_rect,
            DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX,
        );
        SelectObject(hdc, old_font);

        if focused && !disabled {
            // Subtle inner focus ring so keyboard users can see where they are.
            let ring_color = if matches!(id, IDC_ASK | IDC_APPROVE) {
                COLOR_WHITE
            } else {
                COLOR_ACCENT
            };
            let ring = CreatePen(PS_SOLID, pen_width, ring_color);
            let hollow = GetStockObject(HOLLOW_BRUSH);
            let old_ring = SelectObject(hdc, ring as HGDIOBJ);
            let old_hollow = SelectObject(hdc, hollow);
            let inset = 3 + pen_width;
            RoundRect(
                hdc,
                rc.left + inset,
                rc.top + inset,
                rc.right - inset,
                rc.bottom - inset,
                (radius - inset).max(2),
                (radius - inset).max(2),
            );
            SelectObject(hdc, old_hollow);
            SelectObject(hdc, old_ring);
            DeleteObject(ring as HGDIOBJ);
        }

        SelectObject(hdc, old_pen);
        SelectObject(hdc, old_brush);
        DeleteObject(pen as HGDIOBJ);
        DeleteObject(brush as HGDIOBJ);
    }
}

/// Let Tab move between controls; Enter activates and Esc hides while the bar is visible.
pub fn handle_navigation(msg: *const MSG) -> bool {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if hwnd.is_null() || msg.is_null() {
        return false;
    }
    unsafe {
        if IsWindowVisible(hwnd) == 0 {
            return false;
        }
        let msg = &*msg;
        let belongs = msg.hwnd == hwnd || IsChild(hwnd, msg.hwnd) != 0;
        if belongs && msg.message == windows_sys::Win32::UI::WindowsAndMessaging::WM_KEYDOWN {
            let key = msg.wParam as u32;
            if key == VK_ESCAPE as u32 {
                hide_bar();
                return true;
            }
            if key == VK_RETURN as u32 {
                invoke_from_keyboard();
                return true;
            }
        }
        IsDialogMessageW(hwnd, msg) != 0
    }
}

fn create_ui_font(dpi: u32, point_size: i32, weight: u32) -> HFONT {
    let height = -((point_size * dpi as i32 + 36) / 72);
    let face = wide("Segoe UI");
    unsafe {
        CreateFontW(
            height,
            0,
            0,
            0,
            weight as i32,
            0,
            0,
            0,
            DEFAULT_CHARSET.into(),
            OUT_DEFAULT_PRECIS.into(),
            CLIP_DEFAULT_PRECIS.into(),
            CLEARTYPE_QUALITY.into(),
            FF_SWISS.into(),
            face.as_ptr(),
        )
    }
}

/// Create the (hidden) command bar window on the calling UI thread. Returns false on failure.
pub fn create() -> bool {
    unsafe {
        let hinstance = GetModuleHandleW(null());
        let class_name = wide("ZoroCommandBar");
        let wc = WNDCLASSEXW {
            cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
            style: 0,
            lpfnWndProc: Some(bar_wndproc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: hinstance,
            hIcon: LoadIconW(null_mut(), IDI_APPLICATION),
            hCursor: LoadCursorW(null_mut(), IDC_ARROW),
            hbrBackground: null_mut(),
            lpszMenuName: null(),
            lpszClassName: class_name.as_ptr(),
            hIconSm: null_mut(),
        };
        if RegisterClassExW(&wc) == 0 {
            eprintln!("zoro: RegisterClassExW failed for the command bar");
            return false;
        }
        let dpi_raw = GetDpiForSystem();
        let dpi = if dpi_raw == 0 { 96 } else { dpi_raw };
        let k = dpi as f32 / 96.0;
        let scale = |value: i32| -> i32 { (value as f32 * k).round() as i32 };

        // Size the outer window from the desired *client* area, so the caption and
        // borders never eat into the bottom row at high DPI.
        let style = WS_POPUP | WS_CAPTION | WS_SYSMENU;
        let ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW;
        let mut win_rect = RECT {
            left: 0,
            top: 0,
            right: scale(BAR_W),
            bottom: scale(BAR_H),
        };
        AdjustWindowRectExForDpi(&mut win_rect, style, 0, ex_style, dpi);
        let width = win_rect.right - win_rect.left;
        let height = win_rect.bottom - win_rect.top;

        let title = wide("Ask Zoro");
        let hwnd = CreateWindowExW(
            ex_style,
            class_name.as_ptr(),
            title.as_ptr(),
            style,
            0,
            0,
            width,
            height,
            null_mut(),
            null_mut(),
            hinstance,
            null(),
        );
        if hwnd.is_null() {
            eprintln!("zoro: could not create the command bar window");
            return false;
        }
        BAR_HWND.store(hwnd as isize, Ordering::SeqCst);

        let font = create_ui_font(dpi, 10, FW_NORMAL as u32);
        let font_bold = create_ui_font(dpi, 12, FW_SEMIBOLD as u32);
        let font_small = create_ui_font(dpi, 9, FW_NORMAL as u32);
        let bg_brush = CreateSolidBrush(COLOR_BG);
        let edit_brush = CreateSolidBrush(COLOR_SURFACE);
        let status_brush = CreateSolidBrush(COLOR_STATUS_BG);

        let make = |class: &str,
                    text: &str,
                    style: u32,
                    rect: LayoutRect,
                    id: usize,
                    font: HFONT|
         -> isize {
            let class_w = wide(class);
            let text_w = wide(text);
            let child = CreateWindowExW(
                0,
                class_w.as_ptr(),
                text_w.as_ptr(),
                style | WS_CHILD | WS_VISIBLE,
                scale(rect.x),
                scale(rect.y),
                scale(rect.w),
                scale(rect.h),
                hwnd,
                id as *mut c_void,
                hinstance,
                null(),
            );
            if !child.is_null() {
                SendMessageW(child, WM_SETFONT, font as usize as WPARAM, 1);
            }
            child as isize
        };

        let heading = make(
            "STATIC",
            HEADING_TEXT,
            (SS_LEFT | SS_NOPREFIX) as u32,
            RECT_HEADING,
            0,
            font_bold,
        );
        let subhint = make(
            "STATIC",
            SUBHINT_TEXT,
            (SS_LEFT | SS_NOPREFIX) as u32,
            RECT_SUBHINT,
            0,
            font_small,
        );
        let input = make(
            "EDIT",
            "",
            (ES_LEFT | ES_AUTOHSCROLL) as u32 | WS_TABSTOP | WS_BORDER,
            RECT_INPUT,
            IDC_INPUT,
            font,
        );
        let ask = make(
            "BUTTON",
            "Ask",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_ASK,
            IDC_ASK,
            font,
        );
        let status = make(
            "EDIT",
            INITIAL_STATUS,
            (ES_LEFT | ES_MULTILINE | ES_READONLY | ES_AUTOVSCROLL) as u32 | WS_VSCROLL | WS_BORDER,
            RECT_STATUS,
            IDC_STATUS,
            font,
        );
        let approve = make(
            "BUTTON",
            "Approve",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_APPROVE,
            IDC_APPROVE,
            font,
        );
        let deny = make(
            "BUTTON",
            "Deny",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_DENY,
            IDC_DENY,
            font,
        );
        let undo = make(
            "BUTTON",
            "Undo",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_UNDO,
            IDC_UNDO,
            font,
        );
        let setup = make(
            "BUTTON",
            "Setup…",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_SETUP,
            IDC_SETUP,
            font,
        );
        let hide = make(
            "BUTTON",
            "Hide",
            BS_OWNERDRAW as u32 | WS_TABSTOP,
            RECT_HIDE,
            IDC_HIDE,
            font,
        );
        let footer = make(
            "STATIC",
            FOOTER_TEXT,
            (SS_LEFT | SS_NOPREFIX) as u32,
            RECT_FOOTER,
            0,
            font_small,
        );
        if [
            heading, subhint, input, ask, status, approve, deny, undo, setup, hide, footer,
        ]
        .contains(&0)
            || font.is_null()
            || font_bold.is_null()
            || font_small.is_null()
        {
            eprintln!("zoro: could not create the command bar controls");
            release_resources();
            DestroyWindow(hwnd);
            BAR_HWND.store(0, Ordering::SeqCst);
            return false;
        }
        *CONTROLS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(Controls {
            input,
            ask,
            status,
            approve,
            deny,
            undo,
            setup,
            hide,
            heading,
            font: font as isize,
            font_bold: font_bold as isize,
            font_small: font_small as isize,
            bg_brush: bg_brush as isize,
            edit_brush: edit_brush as isize,
            status_brush: status_brush as isize,
        });

        let margin = scale(8) & 0xFFFF;
        let margins = ((margin << 16) | margin) as isize;
        let cue = wide(CUE_TEXT);
        SendMessageW(input as HWND, EM_SETCUEBANNER, 1, cue.as_ptr() as LPARAM);
        SendMessageW(
            input as HWND,
            EM_SETMARGINS,
            (EC_LEFTMARGIN | EC_RIGHTMARGIN) as usize,
            margins,
        );
        SetWindowTextW(status as HWND, wide(&crlf(INITIAL_STATUS)).as_ptr());
        SendMessageW(
            status as HWND,
            EM_SETMARGINS,
            (EC_LEFTMARGIN | EC_RIGHTMARGIN) as usize,
            margins,
        );

        if RegisterHotKey(
            hwnd,
            HOTKEY_COMMAND,
            MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
            VK_SPACE as u32,
        ) == 0
        {
            eprintln!(
                "zoro: Ctrl+Alt+Space is already taken by another app; use the tray menu to open the command bar"
            );
        }
        refresh_ui();
        UpdateWindow(hwnd);
        true
    }
}

/// Hide the command bar and release its hotkey (called when the pet exits).
pub fn shutdown() {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if !hwnd.is_null() {
        unsafe {
            UnregisterHotKey(hwnd, HOTKEY_COMMAND);
            let _ = ShowWindow(hwnd, SW_HIDE);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percent_encode_escapes_reserved_characters() {
        assert_eq!(percent_encode("abc-._~123"), "abc-._~123");
        assert_eq!(percent_encode("a b&c=d"), "a%20b%26c%3Dd");
        assert_eq!(percent_encode("é"), "%C3%A9");
    }

    #[test]
    fn describe_task_shows_verified_result_and_proof() {
        let task = json!({
            "status": "completed",
            "result_card": {
                "status": "completed",
                "headline": "Wrote notes.txt.",
                "verified": true,
                "proof": [
                    {"description": "notes.txt contains 'hello'", "passed": true, "detail": "contains 'hello'"},
                    {"description": "other.txt exists", "passed": false, "detail": "missing"}
                ],
                "next_action": "Undo is available if the result is not what you wanted."
            }
        });
        let text = describe_task(&task);
        assert!(
            text.starts_with("Completed — independently verified\n"),
            "{text}"
        );
        assert!(text.contains("Wrote notes.txt."));
        assert!(text.contains("[PASS] notes.txt contains 'hello' — contains 'hello'"));
        assert!(text.contains("[FAIL] other.txt exists — missing"));
        assert!(text.contains("Undo is available"));
    }

    #[test]
    fn describe_task_never_calls_unverified_done() {
        let task = json!({
            "status": "unverified",
            "result_card": {
                "status": "unverified",
                "headline": "missing.txt does not exist.",
                "verified": false,
                "proof": [{"description": "missing.txt exists", "passed": false, "detail": "not found"}],
                "next_action": "Check the proof below, or retry with clearer success criteria."
            }
        });
        let text = describe_task(&task);
        assert!(text.starts_with("Not verified"), "{text}");
        assert!(!text.contains("Completed"));
        assert!(text.contains("missing.txt does not exist."));
    }

    #[test]
    fn describe_task_shows_approval_summary_and_reasons() {
        let task = json!({
            "status": "awaiting_approval",
            "pending_approval": {
                "summary": "Watch mode - Type 'hello'",
                "reasons": ["Watch mode is on: every step needs your approval before Zoro acts"],
                "checks": [{"code": "typed_text_runs_command", "message": "Typed text runs a command"}]
            }
        });
        let text = describe_task(&task);
        assert!(text.contains("Approval needed"));
        assert!(text.contains("Watch mode - Type 'hello'"));
        assert!(text.contains("! Watch mode is on"));
        assert!(text.contains("safety check: Typed text runs a command"));
        assert!(text.contains("Choose Approve or Deny"));
    }

    #[test]
    fn command_bar_controls_fit_inside_the_client_area() {
        // Regression: the old bar sized the outer window with client coordinates, so the
        // bottom row was clipped by the caption and borders at 150% DPI.
        let rects = [
            RECT_HEADING,
            RECT_SUBHINT,
            RECT_INPUT,
            RECT_ASK,
            RECT_STATUS,
            RECT_APPROVE,
            RECT_DENY,
            RECT_UNDO,
            RECT_SETUP,
            RECT_HIDE,
            RECT_FOOTER,
        ];
        for rect in rects {
            assert!(rect.x >= MARGIN, "{rect:?} crosses the left margin");
            assert!(rect.y >= 12, "{rect:?} crosses the top margin");
            assert!(
                rect.x + rect.w <= BAR_W - MARGIN,
                "{rect:?} crosses the right margin"
            );
            assert!(
                rect.y + rect.h <= BAR_H - 10,
                "{rect:?} crosses the bottom margin"
            );
        }
        // The ask button shares the input row and sits to its right with a gap.
        assert_eq!(RECT_ASK.y, RECT_INPUT.y);
        assert_eq!(RECT_ASK.h, RECT_INPUT.h);
        assert_eq!(RECT_ASK.x, RECT_INPUT.x + RECT_INPUT.w + 8);
        // Bottom-row buttons share a baseline and never overlap.
        let mut bottom = [RECT_APPROVE, RECT_DENY, RECT_UNDO, RECT_SETUP, RECT_HIDE];
        bottom.sort_by_key(|r| r.x);
        for pair in bottom.windows(2) {
            assert!(
                pair[0].x + pair[0].w <= pair[1].x,
                "{:?} overlaps {:?}",
                pair[0],
                pair[1]
            );
            assert_eq!(pair[0].y, pair[1].y);
        }
        // The status box sits between the input row and the action row.
        assert!(RECT_STATUS.y >= RECT_INPUT.y + RECT_INPUT.h);
        assert!(RECT_STATUS.y + RECT_STATUS.h <= RECT_APPROVE.y);
    }

    #[test]
    fn connection_hint_explains_missing_demo_and_ready_states() {
        let none = connection_hint(
            Some(
                &json!({"planner_available": {"sim": true, "openai": false}, "connection_kind": null, "active_connection": null}),
            ),
            "http://127.0.0.1:7790",
            None,
        );
        assert!(none.contains("No model connection is set up yet"), "{none}");
        assert!(none.contains("Setup"));

        let demo = connection_hint(
            Some(
                &json!({"planner_available": {"sim": true, "openai": false}, "connection_kind": "demo", "active_connection": "conn_1"}),
            ),
            "http://127.0.0.1:7790",
            Some("Demo studio"),
        );
        assert!(demo.contains("Demo brain"), "{demo}");
        assert!(demo.contains("scripted simulation"), "{demo}");

        let ready = connection_hint(
            Some(
                &json!({"planner_available": {"sim": true, "openai": true}, "connection_kind": "openai", "active_connection": "conn_1"}),
            ),
            "http://127.0.0.1:7790",
            Some("Work key"),
        );
        assert!(ready.contains("Connected: Work key (OpenAI)"), "{ready}");
        assert!(!ready.contains("conn_1"), "{ready}");

        let unnamed = connection_hint(
            Some(
                &json!({"planner_available": {"sim": true, "openai": true}, "connection_kind": "openai_compatible", "active_connection": "conn_2"}),
            ),
            "http://127.0.0.1:7790",
            None,
        );
        assert!(
            unnamed.contains("Connected: conn_2 (OpenAI-compatible)"),
            "{unnamed}"
        );

        let env = connection_hint(
            Some(
                &json!({"planner_available": {"sim": true, "openai": true}, "connection_kind": "env", "active_connection": null}),
            ),
            "http://127.0.0.1:7790",
            None,
        );
        assert!(env.contains("environment credentials"), "{env}");

        let offline = connection_hint(None, "http://127.0.0.1:7790", None);
        assert!(offline.contains("Can't reach the Zoro brain"), "{offline}");
        assert!(offline.contains("http://127.0.0.1:7790"), "{offline}");
    }

    #[test]
    fn fresh_bar_state_starts_from_the_initial_status() {
        // Regression: BarState::default() used to leave `status` empty, which wiped the
        // "Ready..." text at startup and made the bar think it was never idle to fetch
        // the connection hint from /health.
        let fresh = BarState::default();
        assert_eq!(fresh.status, INITIAL_STATUS);
        assert!(!fresh.hint_active);
        assert!(!fresh.busy);
        assert!(fresh.task_id.is_none());
    }

    #[test]
    fn planner_unavailable_guidance_names_the_active_connection() {
        let demo = planner_unavailable_text(Some(&json!({"connection_kind": "demo"})));
        assert!(demo.contains("Demo brain"), "{demo}");
        assert!(demo.contains("Setup"), "{demo}");
        let none = planner_unavailable_text(Some(&json!({"connection_kind": null})));
        assert!(none.contains("No model connection is ready"), "{none}");
        assert!(!none.contains("Active"), "{none}");
        assert!(none.starts_with("No model connection is ready"), "{none}");
        assert!(none.contains("planner_unavailable") == false, "{none}");
        let unknown = planner_unavailable_text(None);
        assert!(unknown.contains("Click Setup"), "{unknown}");
        assert!(!unknown.contains("planner_unavailable"), "{unknown}");
    }

    #[test]
    fn friendly_error_hides_raw_codes_and_points_to_setup() {
        let planner = friendly_error(
            503,
            &json!({"error": "planner_unavailable", "message": "No planner is available: submit a task with `sim_plan` ..."}),
        );
        // Even the non-health fallback path must stay readable.
        assert!(
            planner.contains("isn't ready yet") || planner.contains("No model connection"),
            "{planner}"
        );
        assert!(planner.contains("Setup"));
        assert!(!planner.contains("planner_unavailable"));

        let key = friendly_error(
            400,
            &json!({"error": "api_key_required", "message": "This connection requires an API key."}),
        );
        assert!(key.contains("needs attention"), "{key}");
        assert!(key.contains("This connection requires an API key."));
        assert!(key.contains("Setup"));

        let busy = friendly_error(
            429,
            &json!({"error": "rate_limited", "message": "Too many tasks."}),
        );
        assert_eq!(busy, "Zoro is busy right now.\nToo many tasks.");

        let auth = friendly_error(
            401,
            &json!({"error": "unauthorized", "message": "bad token"}),
        );
        assert!(auth.contains("access token"), "{auth}");

        let other = friendly_error(500, &json!({"error": "boom", "message": "went wrong"}));
        assert_eq!(other, "Zoro could not start that: boom: went wrong (500)");
    }

    #[test]
    fn crlf_normalises_multiline_status_for_the_edit_control() {
        assert_eq!(crlf("a\nb\nc"), "a\r\nb\r\nc");
        assert_eq!(crlf("a\r\nb"), "a\r\nb");
    }

    #[test]
    fn describe_task_shows_progress_and_failure() {
        let running = json!({
            "status": "running",
            "steps": [{"say": "Opening notes"}, {"say": ""}]
        });
        assert_eq!(describe_task(&running), "Working… Opening notes");
        let queued = json!({"status": "queued", "steps": []});
        assert_eq!(describe_task(&queued), "Queued…");
        let failed = json!({
            "status": "failed",
            "result_card": {"status": "failed", "headline": "The planner failed.", "verified": false, "proof": []}
        });
        let text = describe_task(&failed);
        assert!(text.starts_with("Failed\nThe planner failed."), "{text}");
        let bare = json!({"status": "cancelled", "summary": "Stopped by you."});
        assert_eq!(describe_task(&bare), "Task cancelled: Stopped by you.");
    }
}
