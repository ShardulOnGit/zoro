//! Zoro launcher: a tray application that supervises the Zoro brain and the pet
//! companion.
//!
//! Responsibilities:
//! - single instance (named mutex)
//! - generate + store the shared auth token in `<data dir>\token.txt`
//! - start `zoro-brain` (frozen exe next to the launcher, or `python -m zoro_brain`)
//!   and `zoro.exe` (the pet), restarting them with backoff if they die
//! - tray menu: Ask Zoro, open the activity journal and setup page, start/stop,
//!   toggle "start with Windows"
//! - on first run, open the setup page for onboarding
//!
//! The launcher never blocks the UI thread: process checks happen on a 1s timer.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::ptr::{null, null_mut};
use std::sync::Mutex;
use std::time::SystemTime;
use windows_sys::Win32::Foundation::{
    CloseHandle, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM, LRESULT, STILL_ACTIVE, WPARAM,
};
use windows_sys::Win32::Security::Cryptography::BCryptGenRandom;
use windows_sys::Win32::Storage::FileSystem::SYNCHRONIZE;
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegQueryValueExW, RegSetValueExW, HKEY, HKEY_CURRENT_USER, REG_SZ,
};
use windows_sys::Win32::System::Threading::{
    CreateMutexW, CreateProcessW, GetExitCodeProcess, OpenProcess, WaitForSingleObject,
    CREATE_NO_WINDOW, PROCESS_QUERY_INFORMATION, STARTUPINFOW,
};
use windows_sys::Win32::UI::Shell::{
    ShellExecuteW, Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE,
    NIM_MODIFY, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DestroyWindow, DispatchMessageW, GetMessageW, LoadCursorW,
    LoadIconW, PostQuitMessage, RegisterClassExW, SetTimer, ShowWindow, TranslateMessage,
    IDI_APPLICATION, MSG, SW_HIDE, WM_APP, WM_CLOSE, WM_COMMAND, WM_DESTROY, WM_TIMER, WNDCLASSEXW,
    WS_POPUP,
};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
const WM_APP_TRAY: u32 = WM_APP + 10;
const TIMER_SUPERVISE: usize = 1;
const TRAY_ID: u32 = 1;

const IDM_START: u32 = 1;
const IDM_STOP: u32 = 2;
const IDM_SETUP: u32 = 3;
const IDM_AUTOSTART: u32 = 4;
const IDM_QUIT: u32 = 5;
const IDM_JOURNAL: u32 = 6;
const IDM_ASK: u32 = 7;

const RUN_KEY: &str = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";
const RUN_VALUE: &str = "Zoro";
const SINGLE_INSTANCE_MUTEX: &str = "Local\\ZoroLauncherSingleInstance";

// ---------------------------------------------------------------------------------------
// Configuration (pure, serializable, unit-testable)
// ---------------------------------------------------------------------------------------

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct Config {
    /// Where token.txt, connections, journal and logs live. Default %APPDATA%\Zoro.
    pub data_dir: Option<String>,
    pub brain_port: u16,
    pub pet_port: u16,
    /// Working directory for the `python -m zoro_brain` fallback. Default: exe dir.
    pub brain_cwd: Option<String>,
    /// Set after the first-run setup page was opened.
    pub seen_onboarding: bool,
    /// Whether "Start with Windows" is enabled (mirrors the registry Run key).
    pub autostart: bool,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            data_dir: None,
            brain_port: 7790,
            pet_port: 7788,
            brain_cwd: None,
            seen_onboarding: false,
            autostart: false,
        }
    }
}

impl Config {
    pub fn load(path: &Path) -> Self {
        match std::fs::read_to_string(path) {
            Ok(text) => serde_json::from_str(&text).unwrap_or_else(|err| {
                eprintln!("zoro-launcher: ignoring unreadable config {path:?}: {err}");
                Config::default()
            }),
            Err(_) => Config::default(),
        }
    }

    pub fn save(&self, path: &Path) -> Result<(), String> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("could not create {}: {e}", parent.display()))?;
        }
        let text = serde_json::to_string_pretty(self)
            .map_err(|e| format!("could not serialize config: {e}"))?;
        std::fs::write(path, text).map_err(|e| format!("could not write {}: {e}", path.display()))
    }

    /// Resolve the data directory: explicit config, else %APPDATA%\Zoro.
    pub fn resolve_data_dir(&self) -> PathBuf {
        if let Some(dir) = self
            .data_dir
            .as_deref()
            .map(str::trim)
            .filter(|d| !d.is_empty())
        {
            return PathBuf::from(dir);
        }
        let appdata = std::env::var("APPDATA").unwrap_or_else(|_| ".".to_string());
        PathBuf::from(appdata).join("Zoro")
    }

    pub fn brain_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.brain_port)
    }
}

/// The URL of the browser setup page, with the auth token as a query parameter.
pub fn setup_url(brain_url: &str, token: &str) -> String {
    format!(
        "{}/ui/setup?token={}",
        brain_url.trim_end_matches('/'),
        token
    )
}

/// The URL of the browser activity journal, with the auth token as a query parameter.
pub fn journal_url(brain_url: &str, token: &str) -> String {
    format!("{}/ui?token={}", brain_url.trim_end_matches('/'), token)
}

/// Open a URL in the user's default browser.
fn open_in_browser(url: &str) {
    let op_wide = wide("open");
    let url_wide = wide(url);
    unsafe {
        ShellExecuteW(
            null_mut(),
            op_wide.as_ptr(),
            url_wide.as_ptr(),
            null(),
            null(),
            1,
        );
    }
}

/// Bring up the pet's "Ask Zoro" window from the tray menu. The bar lives in the pet
/// process, so post it a registered window message that `command.rs` handles.
fn show_command_bar() -> bool {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        FindWindowW, PostMessageW, RegisterWindowMessageW,
    };
    let class_name = wide("ZoroCommandBar");
    let msg_name = wide("ZoroShowCommandBar");
    unsafe {
        let hwnd = FindWindowW(class_name.as_ptr(), null());
        if hwnd.is_null() {
            return false;
        }
        let msg = RegisterWindowMessageW(msg_name.as_ptr());
        if msg == 0 {
            return false;
        }
        PostMessageW(hwnd, msg, 0, 0) != 0
    }
}

/// Restart backoff: 1s, 2s, 4s, 8s ... capped at 30s. Pure so it can be tested.
pub fn restart_delay_ms(failure_count: u32) -> u64 {
    let capped = failure_count.min(5);
    (1000u64 << capped).min(30_000)
}

/// Generate a 32-character hex token from BCryptGenRandom.
pub fn generate_token() -> Result<String, String> {
    let mut bytes = [0u8; 16];
    // BCRYPT_USE_SYSTEM_PREFERRED_RNG = 0x2
    let status = unsafe { BCryptGenRandom(null_mut(), bytes.as_mut_ptr(), bytes.len() as u32, 2) };
    if status != 0 {
        // Fallback: OS-seeded RandomState hash (still unpredictable per process).
        use std::collections::hash_map::RandomState;
        use std::hash::{BuildHasher, Hasher};
        let rs = RandomState::new();
        let mut hasher = rs.build_hasher();
        let mut out = Vec::with_capacity(16);
        let mut i = 0u64;
        while out.len() < 16 {
            hasher.write_u64(i);
            out.extend_from_slice(&hasher.finish().to_ne_bytes());
            i += 1;
        }
        bytes.copy_from_slice(&out[..16]);
    }
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// Read the token from `<data_dir>\token.txt`, or create one and persist it.
pub fn ensure_token(data_dir: &Path) -> Result<String, String> {
    std::fs::create_dir_all(data_dir)
        .map_err(|e| format!("could not create data dir {}: {e}", data_dir.display()))?;
    let path = data_dir.join("token.txt");
    if let Ok(text) = std::fs::read_to_string(&path) {
        let token = text.trim().to_string();
        if !token.is_empty() {
            return Ok(token);
        }
    }
    let token = generate_token()?;
    std::fs::write(&path, token.as_bytes())
        .map_err(|e| format!("could not write {}: {e}", path.display()))?;
    Ok(token)
}

// ---------------------------------------------------------------------------------------
// Autostart registry (HKCU Run key)
// ---------------------------------------------------------------------------------------

fn open_run_key(write: bool) -> Result<HKEY, String> {
    let key_wide: Vec<u16> = RUN_KEY.encode_utf16().chain(std::iter::once(0)).collect();
    let mut key: HKEY = null_mut();
    let result = unsafe {
        RegCreateKeyExW(
            HKEY_CURRENT_USER,
            key_wide.as_ptr(),
            0,
            null(),
            REG_SZ as u32,
            if write {
                windows_sys::Win32::System::Registry::KEY_ALL_ACCESS
            } else {
                windows_sys::Win32::System::Registry::KEY_READ
            },
            null_mut(),
            &mut key,
            null_mut(),
        )
    };
    if result != 0 {
        return Err(format!("registry Run key open failed (code {result})"));
    }
    Ok(key)
}

/// True when the Run key points at `exe_path`.
pub fn autostart_enabled(exe_path: &Path) -> bool {
    let Ok(key) = open_run_key(false) else {
        return false;
    };
    let value_wide: Vec<u16> = RUN_VALUE.encode_utf16().chain(std::iter::once(0)).collect();
    let mut buf = vec![0u16; 512];
    let mut buf_len = (buf.len() * 2) as u32;
    let mut value_type = 0u32;
    let ok = unsafe {
        RegQueryValueExW(
            key,
            value_wide.as_ptr(),
            null_mut(),
            &mut value_type,
            buf.as_mut_ptr() as *mut u8,
            &mut buf_len,
        )
    };
    unsafe { RegCloseKey(key) };
    if ok != 0 || value_type != REG_SZ {
        return false;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    let stored = String::from_utf16_lossy(&buf[..end]);
    stored.trim_matches('"') == exe_path.display().to_string()
}

/// Add or remove the Run key so Zoro starts with the user's session.
pub fn set_autostart(exe_path: &Path, enabled: bool) -> Result<(), String> {
    let key = open_run_key(true)?;
    let value_wide: Vec<u16> = RUN_VALUE.encode_utf16().chain(std::iter::once(0)).collect();
    let result = if enabled {
        let cmd = format!("\"{}\"", exe_path.display());
        let cmd_wide: Vec<u16> = cmd.encode_utf16().chain(std::iter::once(0)).collect();
        unsafe {
            RegSetValueExW(
                key,
                value_wide.as_ptr(),
                0,
                REG_SZ,
                cmd_wide.as_ptr() as *const u8,
                (cmd_wide.len() as u32) * 2,
            )
        }
    } else {
        // Deleting a value: RegSetValueExW with NULL data removes it.
        unsafe { RegSetValueExW(key, value_wide.as_ptr(), 0, REG_SZ, null(), 0) }
    };
    unsafe { RegCloseKey(key) };
    if result != 0 {
        return Err(format!("registry write failed (code {result})"));
    }
    Ok(())
}

// ---------------------------------------------------------------------------------------
// Child processes
// ---------------------------------------------------------------------------------------

/// A spawned child: process handle plus the command line we started (for the tray tooltip).
pub struct Child {
    /// Process handle stored as isize so `App` stays `Send` inside the static.
    pub process: isize,
    pub pid: u32,
    pub label: String,
}

impl Child {
    pub fn alive(&self) -> bool {
        unsafe {
            let handle = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_INFORMATION, 0, self.pid);
            if handle.is_null() {
                return false;
            }
            let mut code = 0u32;
            let ok = GetExitCodeProcess(handle, &mut code);
            CloseHandle(handle);
            ok != 0 && code == STILL_ACTIVE as u32
        }
    }

    pub fn stop(&self) {
        unsafe {
            let handle = OpenProcess(SYNCHRONIZE, 0, self.pid);
            if !handle.is_null() {
                // Give it a moment to exit cleanly, then terminate.
                if WaitForSingleObject(handle, 2000) != 0 {
                    use windows_sys::Win32::System::Threading::TerminateProcess;
                    TerminateProcess(handle, 1);
                }
                CloseHandle(handle);
            }
            CloseHandle(self.process as HANDLE);
        }
    }
}

/// Build the command line for the brain. The frozen brain is looked for next to
/// the launcher (portable/dev layout) and then in the `brain\` subfolder (the
/// installer layout, where PyInstaller keeps `zoro-brain.exe` beside its
/// `_internal\`). If neither exists, fall back to `python -m zoro_brain`.
pub fn brain_command(exe_dir: &Path, config: &Config) -> Result<(String, Option<PathBuf>), String> {
    for candidate in [
        exe_dir.join("zoro-brain.exe"),
        exe_dir.join("brain").join("zoro-brain.exe"),
    ] {
        if candidate.is_file() {
            return Ok((
                format!("\"{}\" --port {}", candidate.display(), config.brain_port),
                None,
            ));
        }
    }
    let cwd = config
        .brain_cwd
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| exe_dir.to_path_buf());
    Ok((
        format!("python -m zoro_brain --port {}", config.brain_port),
        Some(cwd),
    ))
}

fn spawn(command: &str, cwd: Option<&Path>, label: &str) -> Result<Child, String> {
    let mut cmd_wide: Vec<u16> = command.encode_utf16().collect();
    cmd_wide.push(0);
    let cwd_wide: Option<Vec<u16>> = cwd.map(|p| {
        let mut v: Vec<u16> = p.display().to_string().encode_utf16().collect();
        v.push(0);
        v
    });
    let mut startup = STARTUPINFOW {
        cb: std::mem::size_of::<STARTUPINFOW>() as u32,
        lpReserved: null_mut(),
        lpDesktop: null_mut(),
        lpTitle: null_mut(),
        dwX: 0,
        dwY: 0,
        dwXSize: 0,
        dwYSize: 0,
        dwXCountChars: 0,
        dwYCountChars: 0,
        dwFillAttribute: 0,
        dwFlags: 0,
        wShowWindow: 0,
        cbReserved2: 0,
        lpReserved2: null_mut(),
        hStdInput: null_mut(),
        hStdOutput: null_mut(),
        hStdError: null_mut(),
    };
    let mut info =
        unsafe { std::mem::zeroed::<windows_sys::Win32::System::Threading::PROCESS_INFORMATION>() };
    let ok = unsafe {
        CreateProcessW(
            null(),
            cmd_wide.as_mut_ptr(),
            null(),
            null(),
            0,
            CREATE_NO_WINDOW,
            null(),
            cwd_wide.as_ref().map(|w| w.as_ptr()).unwrap_or(null()),
            &mut startup,
            &mut info,
        )
    };
    if ok == 0 {
        return Err(format!(
            "could not start {label}: CreateProcessW failed (code {})",
            unsafe { windows_sys::Win32::Foundation::GetLastError() }
        ));
    }
    unsafe {
        CloseHandle(info.hThread);
    }
    Ok(Child {
        process: info.hProcess as isize,
        pid: info.dwProcessId,
        label: label.to_string(),
    })
}

// ---------------------------------------------------------------------------------------
// Tray UI
// ---------------------------------------------------------------------------------------

struct App {
    hwnd: HWND,
    config_path: PathBuf,
    exe_dir: PathBuf,
    config: Config,
    token: String,
    brain: Option<Child>,
    pet: Option<Child>,
    /// Number of consecutive crash-restarts; reset when a child stays up 60s.
    restarts: u32,
    /// Timestamp of the last (re)start used for the "stable" check.
    started_at: Option<SystemTime>,
    tray_tip: String,
}

/// `App` holds raw Win32 handles (HWND), which are not `Send`. That is safe here:
/// the only thread that ever touches `App` is the launcher's UI thread, which
/// accesses it exclusively through the `APP` mutex inside the wndproc.
unsafe impl Send for App {}

impl App {
    fn new(hwnd: HWND, config_path: PathBuf, exe_dir: PathBuf) -> Result<Self, String> {
        let config = Config::load(&config_path);
        let token = ensure_token(&config.resolve_data_dir())?;
        Ok(App {
            hwnd,
            config_path,
            exe_dir,
            config,
            token,
            brain: None,
            pet: None,
            restarts: 0,
            started_at: None,
            tray_tip: String::from("Zoro — stopped"),
        })
    }

    fn set_tip(&mut self, tip: &str) {
        self.tray_tip = tip.to_string();
        unsafe {
            let mut nid: NOTIFYICONDATAW = std::mem::zeroed();
            nid.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
            nid.hWnd = self.hwnd;
            nid.uID = TRAY_ID;
            nid.uFlags = NIF_TIP | NIF_MESSAGE;
            nid.uCallbackMessage = WM_APP_TRAY;
            let mut tip_wide: [u16; 128] = [0; 128];
            for (slot, ch) in tip_wide.iter_mut().zip(self.tray_tip.encode_utf16()) {
                *slot = ch;
            }
            nid.szTip = tip_wide;
            Shell_NotifyIconW(NIM_MODIFY, &nid);
        }
    }

    fn add_tray(&mut self) {
        unsafe {
            let mut nid: NOTIFYICONDATAW = std::mem::zeroed();
            nid.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
            nid.hWnd = self.hwnd;
            nid.uID = TRAY_ID;
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP;
            nid.uCallbackMessage = WM_APP_TRAY;
            nid.hIcon = LoadIconW(null_mut(), IDI_APPLICATION);
            let mut tip_wide: [u16; 128] = [0; 128];
            for (slot, ch) in tip_wide.iter_mut().zip(self.tray_tip.encode_utf16()) {
                *slot = ch;
            }
            nid.szTip = tip_wide;
            Shell_NotifyIconW(NIM_ADD, &nid);
        }
    }

    fn remove_tray(&mut self) {
        unsafe {
            let mut nid: NOTIFYICONDATAW = std::mem::zeroed();
            nid.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
            nid.hWnd = self.hwnd;
            nid.uID = TRAY_ID;
            Shell_NotifyIconW(NIM_DELETE, &nid);
        }
    }

    fn start(&mut self) -> Result<(), String> {
        if self.brain.is_none() && self.pet.is_none() {
            // Inject the shared environment so children inherit it.
            unsafe {
                std::env::set_var("ZORO_AUTH_TOKEN", &self.token);
                std::env::set_var("ZORO_DATA_DIR", self.config.resolve_data_dir());
                std::env::set_var("ZORO_BRAIN_URL", self.config.brain_url());
                std::env::set_var("ZORO_PET_TOKEN", &self.token);
            }

            let (cmd, cwd) = brain_command(&self.exe_dir, &self.config)?;
            let brain = spawn(&cmd, cwd.as_deref(), "the Zoro brain")?;
            self.brain = Some(brain);

            let pet_path = self.exe_dir.join("zoro.exe");
            if !pet_path.is_file() {
                return Err(format!(
                    "zoro.exe was not found next to the launcher ({})",
                    pet_path.display()
                ));
            }
            let pet_cmd = format!("\"{}\" --port {}", pet_path.display(), self.config.pet_port);
            let pet = spawn(&pet_cmd, None, "the Zoro pet")?;
            self.pet = Some(pet);

            self.restarts = 0;
            self.started_at = Some(SystemTime::now());
            self.set_tip("Zoro — running");
            Ok(())
        } else {
            Err("Zoro is already running".to_string())
        }
    }

    fn stop(&mut self) {
        if let Some(pet) = self.pet.take() {
            pet.stop();
        }
        if let Some(brain) = self.brain.take() {
            brain.stop();
        }
        self.restarts = 0;
        self.started_at = None;
        self.set_tip("Zoro — stopped");
    }

    /// Called every second: restart children that died, and mark a stable run.
    fn supervise(&mut self) {
        let Some(started) = self.started_at else {
            return;
        };
        if let Ok(elapsed) = started.elapsed() {
            if elapsed.as_secs() >= 60 && self.restarts != 0 {
                self.restarts = 0;
            }
        }
        let mut died: Option<&str> = None;
        if let Some(brain) = self.brain.as_ref() {
            if !brain.alive() {
                died = Some("brain");
            }
        }
        if let Some(pet) = self.pet.as_ref() {
            if !pet.alive() {
                died = Some("pet");
            }
        }
        let Some(what) = died else {
            return;
        };
        self.restarts += 1;
        let delay = restart_delay_ms(self.restarts);
        self.set_tip(&format!(
            "Zoro — restarting {what} (attempt {})",
            self.restarts
        ));
        // Wait for the backoff before restarting so a crash-loop does not spin.
        std::thread::sleep(std::time::Duration::from_millis(delay));
        self.stop_children_only(what);
        match what {
            "brain" => {
                let _ = self.restart_brain();
            }
            _ => {
                let _ = self.restart_pet();
            }
        }
    }

    fn stop_children_only(&mut self, which: &str) {
        if which == "brain" {
            if let Some(brain) = self.brain.take() {
                brain.stop();
            }
        } else if let Some(pet) = self.pet.take() {
            pet.stop();
        }
    }

    fn restart_brain(&mut self) -> Result<(), String> {
        let (cmd, cwd) = brain_command(&self.exe_dir, &self.config)?;
        let brain = spawn(&cmd, cwd.as_deref(), "the Zoro brain")?;
        self.brain = Some(brain);
        self.started_at = Some(SystemTime::now());
        self.set_tip("Zoro — running (brain restarted)");
        Ok(())
    }

    fn restart_pet(&mut self) -> Result<(), String> {
        let pet_path = self.exe_dir.join("zoro.exe");
        if !pet_path.is_file() {
            return Err(format!("zoro.exe not found ({})", pet_path.display()));
        }
        let pet_cmd = format!("\"{}\" --port {}", pet_path.display(), self.config.pet_port);
        let pet = spawn(&pet_cmd, None, "the Zoro pet")?;
        self.pet = Some(pet);
        self.started_at = Some(SystemTime::now());
        self.set_tip("Zoro — running (pet restarted)");
        Ok(())
    }

    fn on_menu(&mut self, id: u32) {
        match id {
            IDM_START => {
                if let Err(err) = self.start() {
                    self.set_tip(&format!("Zoro — could not start: {err}"));
                }
            }
            IDM_STOP => self.stop(),
            IDM_ASK => {
                if !show_command_bar() {
                    self.set_tip("Zoro — command bar not ready yet; try again in a moment");
                }
            }
            IDM_JOURNAL => {
                let url = journal_url(&self.config.brain_url(), &self.token);
                open_in_browser(&url);
            }
            IDM_SETUP => {
                let url = setup_url(&self.config.brain_url(), &self.token);
                open_in_browser(&url);
            }
            IDM_AUTOSTART => {
                let target = std::env::current_exe()
                    .unwrap_or_else(|_| self.exe_dir.join("zoro-launcher.exe"));
                let enable = !self.config.autostart;
                match set_autostart(&target, enable) {
                    Ok(()) => {
                        self.config.autostart = enable;
                        let _ = self.config.save(&self.config_path);
                    }
                    Err(err) => self.set_tip(&format!("Zoro — autostart failed: {err}")),
                }
            }
            IDM_QUIT => {
                self.stop();
                self.remove_tray();
                unsafe {
                    DestroyWindow(self.hwnd);
                }
            }
            _ => {}
        }
    }

    fn maybe_onboard(&mut self) {
        if !self.config.seen_onboarding {
            self.config.seen_onboarding = true;
            let _ = self.config.save(&self.config_path);
            self.on_menu(IDM_SETUP);
        }
    }
}

static APP: Mutex<Option<App>> = Mutex::new(None);

unsafe extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    unsafe {
        match msg {
            WM_TIMER => {
                if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
                    if wparam as usize == TIMER_SUPERVISE {
                        app.supervise();
                    }
                }
                0
            }
            WM_COMMAND => {
                let id = (wparam & 0xFFFF) as u32;
                if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
                    app.on_menu(id);
                }
                0
            }
            WM_CLOSE => {
                if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
                    app.on_menu(IDM_QUIT);
                }
                0
            }
            WM_APP_TRAY => {
                // Right-click (and double-click) opens the menu.
                let mouse_msg = (lparam & 0xFFFF) as u32;
                const WM_RBUTTONUP: u32 = 0x0205;
                const WM_LBUTTONDBLCLK: u32 = 0x0203;
                if mouse_msg == WM_RBUTTONUP || mouse_msg == WM_LBUTTONDBLCLK {
                    if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
                        let running = app.brain.is_some() || app.pet.is_some();
                        let pt = cursor_pos();
                        let menu = windows_sys::Win32::UI::WindowsAndMessaging::CreatePopupMenu();
                        if menu.is_null() {
                            return 0;
                        }
                        use windows_sys::Win32::UI::WindowsAndMessaging::{
                            AppendMenuW, DestroyMenu, SetForegroundWindow, SetMenuDefaultItem,
                            TrackPopupMenu, MF_SEPARATOR, MF_STRING, TPM_BOTTOMALIGN,
                            TPM_RETURNCMD, TPM_RIGHTBUTTON,
                        };
                        let ask_label = wide("Ask Zoro\u{2026}\tCtrl+Alt+Space");
                        let journal_label = wide("Open activity journal");
                        let setup_label = wide("Open setup\u{2026}");
                        let start_label = wide(if running { "Stop Zoro" } else { "Start Zoro" });
                        let auto_label = wide(if app.config.autostart {
                            "✓ Start with Windows"
                        } else {
                            "Start with Windows"
                        });
                        let quit_label = wide("Quit launcher");
                        AppendMenuW(menu, MF_STRING, IDM_ASK as usize, ask_label.as_ptr());
                        AppendMenuW(
                            menu,
                            MF_STRING,
                            IDM_JOURNAL as usize,
                            journal_label.as_ptr(),
                        );
                        AppendMenuW(menu, MF_STRING, IDM_SETUP as usize, setup_label.as_ptr());
                        AppendMenuW(menu, MF_SEPARATOR, 0, null());
                        AppendMenuW(
                            menu,
                            MF_STRING,
                            if running {
                                IDM_STOP as usize
                            } else {
                                IDM_START as usize
                            },
                            start_label.as_ptr(),
                        );
                        AppendMenuW(menu, MF_SEPARATOR, 0, null());
                        AppendMenuW(menu, MF_STRING, IDM_AUTOSTART as usize, auto_label.as_ptr());
                        AppendMenuW(menu, MF_SEPARATOR, 0, null());
                        AppendMenuW(menu, MF_STRING, IDM_QUIT as usize, quit_label.as_ptr());
                        SetMenuDefaultItem(menu, IDM_ASK, 0);
                        SetForegroundWindow(app.hwnd);
                        let cmd = TrackPopupMenu(
                            menu,
                            TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN,
                            pt.x,
                            pt.y,
                            0,
                            app.hwnd,
                            null(),
                        );
                        DestroyMenu(menu);
                        if cmd != 0 {
                            app.on_menu(cmd as u32);
                        }
                    }
                }
                0
            }
            WM_DESTROY => {
                if let Some(app) = APP.lock().unwrap_or_else(|p| p.into_inner()).as_mut() {
                    app.remove_tray();
                }
                PostQuitMessage(0);
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn cursor_pos() -> windows_sys::Win32::Foundation::POINT {
    use windows_sys::Win32::UI::WindowsAndMessaging::GetCursorPos;
    let mut pt = unsafe { std::mem::zeroed() };
    unsafe {
        GetCursorPos(&mut pt);
    }
    pt
}

fn run() -> i32 {
    unsafe {
        // Single instance.
        let mutex = CreateMutexW(null(), 0, wide(SINGLE_INSTANCE_MUTEX).as_ptr());
        if mutex.is_null() {
            eprintln!("zoro-launcher: CreateMutexW failed");
            return 1;
        }
        if windows_sys::Win32::Foundation::GetLastError() == ERROR_ALREADY_EXISTS {
            eprintln!("zoro-launcher: Zoro is already running (check the system tray)");
            return 0;
        }

        let exe_dir = std::env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(|d| d.to_path_buf()))
            .unwrap_or_else(|| PathBuf::from("."));
        let appdata = std::env::var("APPDATA").unwrap_or_else(|_| ".".to_string());
        let config_path = PathBuf::from(appdata).join("Zoro").join("launcher.json");

        let hinstance = windows_sys::Win32::System::LibraryLoader::GetModuleHandleW(null());
        let class_name = wide("ZoroLauncherWindow");
        let wc = WNDCLASSEXW {
            cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
            style: 0,
            lpfnWndProc: Some(wndproc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: hinstance,
            hIcon: LoadIconW(null_mut(), IDI_APPLICATION),
            hCursor: LoadCursorW(
                null_mut(),
                windows_sys::Win32::UI::WindowsAndMessaging::IDC_ARROW,
            ),
            hbrBackground: null_mut(),
            lpszMenuName: null(),
            lpszClassName: class_name.as_ptr(),
            hIconSm: null_mut(),
        };
        if RegisterClassExW(&wc) == 0 {
            eprintln!("zoro-launcher: RegisterClassExW failed");
            return 1;
        }
        let hwnd = CreateWindowExW(
            0,
            class_name.as_ptr(),
            wide("Zoro Launcher").as_ptr(),
            WS_POPUP,
            0,
            0,
            0,
            0,
            null_mut(),
            null_mut(),
            hinstance,
            null(),
        );
        if hwnd.is_null() {
            eprintln!("zoro-launcher: CreateWindowExW failed");
            return 1;
        }
        let app = match App::new(hwnd, config_path, exe_dir) {
            Ok(app) => app,
            Err(err) => {
                eprintln!("zoro-launcher: {err}");
                return 1;
            }
        };
        *APP.lock().unwrap_or_else(|p| p.into_inner()) = Some(app);
        {
            // Scope the guard so the mutex is released before the message loop
            // (wndproc locks APP on tray/timer messages).
            let mut guard = APP.lock().unwrap_or_else(|p| p.into_inner());
            let app = guard.as_mut().unwrap();
            app.add_tray();
            // The launcher's job is to keep Zoro running: start it on launch.
            // (The registry autostart flag only controls whether the launcher
            // itself starts at logon.)
            if let Err(err) = app.start() {
                app.set_tip(&format!("Zoro — could not start: {err}"));
            }
            app.maybe_onboard();
        }
        SetTimer(hwnd, TIMER_SUPERVISE, 1000, None);
        ShowWindow(hwnd, SW_HIDE);

        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        msg.wParam as i32
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    for arg in &args {
        match arg.as_str() {
            "-h" | "--help" => {
                println!(
                    "zoro-launcher {VERSION} - tray supervisor for the Zoro brain and pet

USAGE:
    zoro-launcher [OPTIONS]

OPTIONS:
    -h, --help    Print this help and exit

BEHAVIOUR:
    Starts zoro-brain and zoro.exe from the same folder, generates the shared
    auth token in %APPDATA%\\Zoro\\token.txt, restarts children that crash,
    and offers a tray menu with Start/Stop, the setup page and autostart.

CONFIG:
    %APPDATA%\\Zoro\\launcher.json (data_dir, brain_port, pet_port, brain_cwd,
    autostart, seen_onboarding). Created with sane defaults on first run."
                );
                return;
            }
            "-V" | "--version" => {
                println!("zoro-launcher {VERSION}");
                return;
            }
            other => {
                eprintln!("zoro-launcher: unknown argument `{other}` (try --help)");
                std::process::exit(2);
            }
        }
    }
    let code = run();
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn config_defaults_round_trip() {
        let dir = std::env::temp_dir().join(format!("zoro-launcher-test-{}", std::process::id()));
        let path = dir.join("launcher.json");
        let config = Config::default();
        config.save(&path).expect("save");
        let loaded = Config::load(&path);
        assert_eq!(loaded, config);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn corrupt_config_falls_back_to_defaults() {
        let dir =
            std::env::temp_dir().join(format!("zoro-launcher-corrupt-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("launcher.json");
        std::fs::write(&path, "{ not json").unwrap();
        assert_eq!(Config::load(&path), Config::default());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn data_dir_respects_explicit_config() {
        let mut config = Config::default();
        config.data_dir = Some(r"C:\custom\zoro".to_string());
        assert_eq!(config.resolve_data_dir(), PathBuf::from(r"C:\custom\zoro"));
        config.data_dir = None;
        let appdata = std::env::var("APPDATA").unwrap_or_else(|_| ".".to_string());
        assert_eq!(
            config.resolve_data_dir(),
            PathBuf::from(appdata).join("Zoro")
        );
    }

    #[test]
    fn setup_url_strips_trailing_slash_and_appends_token() {
        assert_eq!(
            setup_url("http://127.0.0.1:7790/", "abc123"),
            "http://127.0.0.1:7790/ui/setup?token=abc123"
        );
    }

    #[test]
    fn journal_url_strips_trailing_slash_and_appends_token() {
        assert_eq!(
            journal_url("http://127.0.0.1:7790/", "abc123"),
            "http://127.0.0.1:7790/ui?token=abc123"
        );
    }

    #[test]
    fn restart_backoff_grows_and_caps() {
        assert_eq!(restart_delay_ms(0), 1000);
        assert_eq!(restart_delay_ms(1), 2000);
        assert_eq!(restart_delay_ms(2), 4000);
        assert_eq!(restart_delay_ms(4), 16000);
        assert_eq!(restart_delay_ms(5), 30000);
        assert_eq!(restart_delay_ms(99), 30000);
    }

    #[test]
    fn token_is_32_hex_chars_and_stable_when_present() {
        let dir = std::env::temp_dir().join(format!("zoro-token-test-{}", std::process::id()));
        let token = ensure_token(&dir).expect("token");
        assert_eq!(token.len(), 32);
        assert!(token.chars().all(|c| c.is_ascii_hexdigit()), "{token}");
        // Second call reads the same file.
        assert_eq!(ensure_token(&dir).unwrap(), token);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn brain_command_prefers_frozen_exe() {
        let dir = std::env::temp_dir().join(format!("zoro-brain-cmd-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("zoro-brain.exe"), b"fake").unwrap();
        let (cmd, cwd) = brain_command(&dir, &Config::default()).unwrap();
        assert!(cmd.contains("zoro-brain.exe"), "{cmd}");
        assert!(cwd.is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn brain_command_falls_back_to_python_module() {
        let dir = std::env::temp_dir().join(format!("zoro-brain-cmd2-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (cmd, cwd) = brain_command(&dir, &Config::default()).unwrap();
        assert!(cmd.contains("python -m zoro_brain --port 7790"), "{cmd}");
        assert_eq!(cwd, Some(dir.clone()));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn brain_command_finds_brain_subfolder() {
        // Installer layout: the frozen brain lives in a `brain\` subfolder
        // (PyInstaller onedir keeps zoro-brain.exe beside its _internal\), while
        // the launcher sits in the app root next to zoro.exe.
        let dir = std::env::temp_dir().join(format!("zoro-brain-cmd3-{}", std::process::id()));
        let brain_dir = dir.join("brain");
        std::fs::create_dir_all(&brain_dir).unwrap();
        std::fs::write(brain_dir.join("zoro-brain.exe"), b"fake").unwrap();
        let (cmd, cwd) = brain_command(&dir, &Config::default()).unwrap();
        assert!(cmd.contains("zoro-brain.exe"), "{cmd}");
        assert!(cmd.contains("brain"), "{cmd}");
        assert!(cwd.is_none(), "frozen brain needs no working directory");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
