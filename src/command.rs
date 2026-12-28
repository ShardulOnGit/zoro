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
use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows_sys::Win32::Graphics::Gdi::{GetStockObject, UpdateWindow, DEFAULT_GUI_FONT};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::System::SystemServices::{SS_LEFT, SS_NOPREFIX};
use windows_sys::Win32::UI::HiDpi::GetDpiForSystem;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    EnableWindow, RegisterHotKey, SetFocus, UnregisterHotKey, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT,
    VK_SPACE,
};
use windows_sys::Win32::UI::Shell::ShellExecuteW;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, GetSystemMetrics, GetWindowRect, GetWindowTextLengthW,
    GetWindowTextW, IsDialogMessageW, IsWindowVisible, LoadCursorW, LoadIconW, PostMessageW,
    RegisterClassExW, SendMessageW, SetForegroundWindow, SetWindowPos, SetWindowTextW, ShowWindow,
    BS_DEFPUSHBUTTON, BS_PUSHBUTTON, ES_AUTOHSCROLL, ES_LEFT, HWND_TOPMOST, IDC_ARROW,
    IDI_APPLICATION, MSG, SM_CXSCREEN, SM_CYSCREEN, SWP_NOACTIVATE, SWP_SHOWWINDOW, SW_HIDE,
    SW_SHOW, SW_SHOWNORMAL, WM_APP, WM_CLOSE, WM_COMMAND, WM_DESTROY, WM_HOTKEY, WM_SETFONT,
    WNDCLASSEXW, WS_BORDER, WS_CAPTION, WS_CHILD, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
    WS_SYSMENU, WS_TABSTOP, WS_VISIBLE,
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
const INITIAL_STATUS: &str = "Type a goal and press Enter. Zoro previews what it will do and asks before anything risky. Esc hides this bar.";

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
    #[allow(dead_code)]
    setup: isize,
    #[allow(dead_code)]
    hide: isize,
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

#[derive(Default)]
struct BarState {
    /// Bumped for every new goal so stale workers stop updating the bar.
    generation: u64,
    status: String,
    can_approve: bool,
    can_undo: bool,
    pending: Option<PendingApproval>,
    decision: Option<Decision>,
    task_id: Option<String>,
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
        st.generation
    };
    notify_ui();
    let _ = thread::Builder::new()
        .name("zoro-ask".into())
        .spawn(move || run_task(goal, generation));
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
        set_status(
            generation,
            format!("Zoro could not start that: {}", error_from(status, &body)),
            false,
            false,
            None,
        );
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
                SetWindowTextW(c.status as HWND, wide(&status).as_ptr());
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

/// Open the browser setup page for the configured brain.
pub fn open_setup() {
    let mut url = format!("{}/ui/setup", brain_url());
    if let Some(token) = brain_token() {
        url.push_str("?token=");
        url.push_str(&percent_encode(&token));
    }
    let operation = wide("open");
    let file = wide(&url);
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
            WM_DESTROY => {
                UnregisterHotKey(hwnd, HOTKEY_COMMAND);
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }
}

/// Let Tab move between controls and Enter press the default button while the bar is visible.
pub fn handle_navigation(msg: *const MSG) -> bool {
    let hwnd = BAR_HWND.load(Ordering::SeqCst) as HWND;
    if hwnd.is_null() || msg.is_null() {
        return false;
    }
    unsafe {
        if IsWindowVisible(hwnd) == 0 {
            return false;
        }
        IsDialogMessageW(hwnd, msg) != 0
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
        let dpi = GetDpiForSystem();
        let k = if dpi == 0 { 1.0 } else { dpi as f32 / 96.0 };
        let scale = |value: i32| -> i32 { (value as f32 * k).round() as i32 };
        let width = scale(640);
        let height = scale(222);
        let title = wide("Ask Zoro");
        let hwnd = CreateWindowExW(
            WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
            class_name.as_ptr(),
            title.as_ptr(),
            WS_POPUP | WS_CAPTION | WS_SYSMENU,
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

        let font = GetStockObject(DEFAULT_GUI_FONT);
        let make = |class: &str,
                    text: &str,
                    style: u32,
                    x: i32,
                    y: i32,
                    w: i32,
                    h: i32,
                    id: usize|
         -> isize {
            let class_w = wide(class);
            let text_w = wide(text);
            let child = CreateWindowExW(
                0,
                class_w.as_ptr(),
                text_w.as_ptr(),
                style | WS_CHILD | WS_VISIBLE,
                scale(x),
                scale(y),
                scale(w),
                scale(h),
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

        let input = make(
            "EDIT",
            "",
            (ES_LEFT | ES_AUTOHSCROLL) as u32 | WS_TABSTOP | WS_BORDER,
            14,
            40,
            520,
            26,
            IDC_INPUT,
        );
        let ask = make(
            "BUTTON",
            "Ask",
            BS_DEFPUSHBUTTON as u32 | WS_TABSTOP,
            542,
            40,
            84,
            26,
            IDC_ASK,
        );
        let status = make(
            "STATIC",
            INITIAL_STATUS,
            (SS_LEFT | SS_NOPREFIX) as u32,
            14,
            78,
            612,
            96,
            IDC_STATUS,
        );
        let approve = make(
            "BUTTON",
            "Approve",
            BS_PUSHBUTTON as u32 | WS_TABSTOP,
            14,
            182,
            92,
            28,
            IDC_APPROVE,
        );
        let deny = make(
            "BUTTON",
            "Deny",
            BS_PUSHBUTTON as u32 | WS_TABSTOP,
            112,
            182,
            80,
            28,
            IDC_DENY,
        );
        let undo = make(
            "BUTTON",
            "Undo",
            BS_PUSHBUTTON as u32 | WS_TABSTOP,
            198,
            182,
            76,
            28,
            IDC_UNDO,
        );
        let setup = make(
            "BUTTON",
            "Setup…",
            BS_PUSHBUTTON as u32 | WS_TABSTOP,
            446,
            182,
            86,
            28,
            IDC_SETUP,
        );
        let hide = make(
            "BUTTON",
            "Hide",
            BS_PUSHBUTTON as u32 | WS_TABSTOP,
            538,
            182,
            88,
            28,
            IDC_HIDE,
        );
        if input == 0 || ask == 0 || status == 0 || approve == 0 || deny == 0 || undo == 0 {
            eprintln!("zoro: could not create the command bar controls");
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
        });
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
