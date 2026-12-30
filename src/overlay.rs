//! Win32 overlay: layered pixel window, tray icon, keyboard hook, local signals.

use crate::anim::{Engine, ReactInput};
use crate::gfx::Gfx;
use crate::locals::{LocalBrain, Signals};
use crate::render::{self, Canvas, CANVAS_H, CANVAS_W, SPRITE_X, SPRITE_Y};
use crate::sprites::{self, Eye, Mouth};
use crate::state::{Cmd, Shared, WM_APP_WAKE};
use std::collections::VecDeque;
use std::ffi::c_void;
use std::mem::size_of;
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicIsize, Ordering};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows_sys::Win32::Graphics::Gdi::{CreateBitmap, DeleteObject, ScreenToClient, HGDIOBJ};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::System::SystemInformation::GetTickCount;
use windows_sys::Win32::UI::HiDpi::{
    GetDpiForSystem, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    GetLastInputInfo, RegisterHotKey, ReleaseCapture, SetCapture, UnregisterHotKey, LASTINPUTINFO,
    MOD_ALT, MOD_CONTROL, MOD_NOREPEAT,
};
use windows_sys::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CallNextHookEx, CreateIconIndirect, CreatePopupMenu, CreateWindowExW,
    DefWindowProcW, DestroyIcon, DestroyMenu, DestroyWindow, DispatchMessageW, GetCursorPos,
    GetMessageW, GetSystemMetrics, GetWindowLongPtrW, GetWindowRect, KillTimer, LoadCursorW,
    LoadIconW, PostMessageW, PostQuitMessage, RegisterClassExW, SetForegroundWindow, SetTimer,
    SetWindowLongPtrW, SetWindowPos, SetWindowsHookExW, ShowWindow, SystemParametersInfoW,
    TrackPopupMenu, TranslateMessage, UnhookWindowsHookEx, CREATESTRUCTW, GWLP_USERDATA, HC_ACTION,
    HHOOK, HICON, HTCLIENT, HTTRANSPARENT, HWND_TOPMOST, ICONINFO, IDC_ARROW, IDI_APPLICATION,
    KBDLLHOOKSTRUCT, LLKHF_INJECTED, MA_NOACTIVATE, MF_CHECKED, MF_SEPARATOR, MF_STRING, MSG,
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SPI_GETWORKAREA,
    SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER, SWP_SHOWWINDOW, SW_SHOWNOACTIVATE, TPM_BOTTOMALIGN,
    TPM_RETURNCMD, TPM_RIGHTBUTTON, WH_KEYBOARD_LL, WM_APP, WM_CLOSE, WM_CONTEXTMENU, WM_DESTROY,
    WM_DISPLAYCHANGE, WM_DPICHANGED, WM_HOTKEY, WM_KEYDOWN, WM_LBUTTONDBLCLK, WM_LBUTTONDOWN,
    WM_LBUTTONUP, WM_MOUSEACTIVATE, WM_MOUSEMOVE, WM_NCCREATE, WM_NCHITTEST, WM_NULL, WM_RBUTTONUP,
    WM_SETTINGCHANGE, WM_SYSKEYDOWN, WM_TIMER, WNDCLASSEXW, WS_EX_LAYERED, WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
};

const TIMER_TICK: usize = 1;
const TICK_MS: u32 = 40;
const HOTKEY_TOGGLE: i32 = 1;
const TRAY_ID: u32 = 1;
const WM_APP_TRAY: u32 = WM_APP + 2;

const IDM_PAUSE: u32 = 1;
const IDM_MUTE: u32 = 2;
const IDM_RESET_POS: u32 = 3;
const IDM_QUIT: u32 = 4;
const IDM_ASK: u32 = 5;
const IDM_JOURNAL: u32 = 6;
const IDM_SETUP: u32 = 7;

/// Key-down timestamps (last few seconds). No key codes are ever recorded.
static KEY_TIMES: LazyLock<Mutex<VecDeque<Instant>>> =
    LazyLock::new(|| Mutex::new(VecDeque::with_capacity(64)));

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

unsafe extern "system" fn keyboard_hook_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    unsafe {
        if code == HC_ACTION as i32 {
            let msg = wparam as u32;
            if msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN {
                let kb = &*(lparam as *const KBDLLHOOKSTRUCT);
                if kb.flags & LLKHF_INJECTED == 0 {
                    if let Ok(mut q) = KEY_TIMES.lock() {
                        let now = Instant::now();
                        q.push_back(now);
                        while q.len() > 64 {
                            q.pop_front();
                        }
                        while q.front().is_some_and(|t| {
                            now.saturating_duration_since(*t) > Duration::from_secs(5)
                        }) {
                            q.pop_front();
                        }
                    }
                }
            }
        }
        // Never swallow input: always hand the event to the next hook in the chain.
        CallNextHookEx(null_mut(), code, wparam, lparam)
    }
}

fn keys_last_2s(now: Instant) -> u32 {
    let Ok(mut q) = KEY_TIMES.lock() else {
        return 0;
    };
    while q
        .front()
        .is_some_and(|t| now.saturating_duration_since(*t) > Duration::from_secs(2))
    {
        q.pop_front();
    }
    q.len() as u32
}

fn idle_millis() -> u64 {
    unsafe {
        let mut lii = LASTINPUTINFO {
            cbSize: size_of::<LASTINPUTINFO>() as u32,
            dwTime: 0,
        };
        if GetLastInputInfo(&mut lii) != 0 {
            GetTickCount().wrapping_sub(lii.dwTime) as u64
        } else {
            0
        }
    }
}

fn cursor_pos() -> POINT {
    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        let _ = GetCursorPos(&mut pt);
    }
    pt
}

fn default_position(k: i32) -> (i32, i32) {
    let w = CANVAS_W * k;
    let h = CANVAS_H * k;
    unsafe {
        let mut wa: RECT = std::mem::zeroed();
        if SystemParametersInfoW(SPI_GETWORKAREA, 0, &mut wa as *mut RECT as *mut c_void, 0) != 0
            && wa.right > wa.left + w
        {
            return (wa.right - w - 8, (wa.bottom - h - 2).max(wa.top));
        }
        let vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
        let vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
        let vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        let vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
        (vx + vw - w - 8, vy + vh - h - 2)
    }
}

fn gaze_toward(cursor: POINT, rect: &RECT, k: i32) -> (i32, i32) {
    let cx = (rect.left + rect.right) / 2;
    let cy = rect.top + 12 * k; // eye line
    let dead = 2 * k;
    let gx = if cursor.x < cx - dead {
        -1
    } else if cursor.x > cx + dead {
        1
    } else {
        0
    };
    let gy = if cursor.y < cy - dead {
        -1
    } else if cursor.y > cy + dead {
        1
    } else {
        0
    };
    (gx, gy)
}

/// Build a 16x16 tray icon from the idle sprite (falls back to the stock app icon).
fn make_icon() -> (HICON, bool) {
    unsafe {
        let frame = sprites::cat(Eye::Open, Mouth::Smile, 0, 0, false, 0);
        let mut color = [0u8; 16 * 16 * 4];
        let mut mask = [0u8; 16 * 2];
        for y in 0..16usize {
            for x in 0..16usize {
                let p = frame.px[(y * 2) * 32 + (x * 2)];
                let i = (y * 16 + x) * 4;
                color[i] = p[2];
                color[i + 1] = p[1];
                color[i + 2] = p[0];
                color[i + 3] = p[3];
                if p[3] == 0 {
                    let row = 15 - y; // 1bpp masks are bottom-up
                    mask[row * 2 + x / 8] |= 0x80 >> (x % 8);
                }
            }
        }
        let hbm_color = CreateBitmap(16, 16, 1, 32, color.as_ptr() as *const c_void);
        let hbm_mask = CreateBitmap(16, 16, 1, 1, mask.as_ptr() as *const c_void);
        if hbm_color.is_null() || hbm_mask.is_null() {
            if !hbm_color.is_null() {
                DeleteObject(hbm_color as HGDIOBJ);
            }
            if !hbm_mask.is_null() {
                DeleteObject(hbm_mask as HGDIOBJ);
            }
            return (LoadIconW(null_mut(), IDI_APPLICATION), false);
        }
        let info = ICONINFO {
            fIcon: 1,
            xHotspot: 0,
            yHotspot: 0,
            hbmMask: hbm_mask,
            hbmColor: hbm_color,
        };
        let icon = CreateIconIndirect(&info);
        // CreateIconIndirect copies the bitmaps.
        DeleteObject(hbm_color as HGDIOBJ);
        DeleteObject(hbm_mask as HGDIOBJ);
        if icon.is_null() {
            (LoadIconW(null_mut(), IDI_APPLICATION), false)
        } else {
            (icon, true)
        }
    }
}

struct Drag {
    start_cursor: POINT,
    start_win: (i32, i32),
    moved: bool,
}

struct Overlay {
    hwnd: HWND,
    cmd_rx: std::sync::mpsc::Receiver<Cmd>,
    shared: Arc<Shared>,
    hwnd_slot: Arc<AtomicIsize>,
    engine: Engine,
    local: LocalBrain,
    gfx: Gfx,
    started: Instant,
    icon: HICON,
    icon_owned: bool,
    notified: bool,
    hook: HHOOK,
    drag: Option<Drag>,
}

impl Overlay {
    // ---------- geometry / state publishing ----------

    fn window_pos(&self) -> (i32, i32) {
        unsafe {
            let mut rect: RECT = std::mem::zeroed();
            if GetWindowRect(self.hwnd, &mut rect) != 0 {
                (rect.left, rect.top)
            } else {
                (0, 0)
            }
        }
    }

    fn sprite_rect(&self) -> RECT {
        let (wx, wy) = self.window_pos();
        let k = self.gfx.k;
        let left = wx + SPRITE_X * k;
        let top = wy + SPRITE_Y * k;
        RECT {
            left,
            top,
            right: left + 32 * k,
            bottom: top + 32 * k,
        }
    }

    fn publish(&self, now: Instant) {
        let (anim, source) = self.engine.displayed();
        let agent = self.engine.agent_animation();
        let base = self.engine.base_animation();
        let speech = self.engine.visible_speech();
        let paused = self.engine.paused();
        let muted = self.engine.muted();
        let pets = self.engine.pets();
        let (wx, wy) = self.window_pos();
        let uptime_ms = now.saturating_duration_since(self.started).as_millis() as u64;

        let mut s = self.shared.lock();
        let changed = s.animation != anim
            || s.animation_source != source
            || s.agent_animation.as_deref() != agent
            || s.base_animation != base
            || s.speech.as_deref() != speech
            || s.paused != paused
            || s.muted != muted
            || s.pets != pets;
        s.animation.clear();
        s.animation.push_str(anim);
        s.animation_source = source;
        s.agent_animation = agent.map(|a| a.to_string());
        s.base_animation.clear();
        s.base_animation.push_str(base);
        s.speech = speech.map(|t| t.to_string());
        s.paused = paused;
        s.muted = muted;
        s.pets = pets;
        s.position.x = wx;
        s.position.y = wy;
        s.uptime_ms = uptime_ms;
        if changed {
            s.seq = s.seq.wrapping_add(1);
            drop(s);
            self.shared.notify();
        }
    }

    fn render(&mut self) {
        let k = self.gfx.k;
        let (w, h) = (self.gfx.w, self.gfx.h);
        let frame = self.engine.frame();
        let bubble = self.engine.bubble();
        {
            let buf = self.gfx.buf();
            let mut canvas = Canvas::new(buf, w, h);
            render::render_pet(&mut canvas, frame, k, bubble);
        }
        let _ = self.gfx.present(self.hwnd);
    }

    // ---------- reactions ----------

    fn pet_click(&mut self) {
        let now = Instant::now();
        if self.engine.user_pet(now) {
            self.publish(now);
            self.render();
        }
    }

    fn toggle_pause(&mut self) {
        let now = Instant::now();
        let paused = !self.engine.paused();
        self.engine.set_paused(paused, now);
        if !paused {
            self.local.reset_transients();
        }
        self.publish(now);
        self.render();
    }

    fn toggle_mute(&mut self) {
        let now = Instant::now();
        self.engine.set_muted(!self.engine.muted());
        self.publish(now);
        self.render();
    }

    fn reset_position(&mut self) {
        let (x, y) = default_position(self.gfx.k);
        unsafe {
            SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                x,
                y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE,
            );
        }
        self.publish(Instant::now());
    }

    fn drain_commands(&mut self) {
        loop {
            let cmd = match self.cmd_rx.try_recv() {
                Ok(c) => c,
                Err(_) => break,
            };
            match cmd {
                Cmd::React {
                    anim,
                    speech,
                    duration_ms,
                    priority,
                    ack,
                } => {
                    let now = Instant::now();
                    let outcome = self.engine.react(
                        ReactInput {
                            anim,
                            speech,
                            duration_ms,
                            priority,
                        },
                        now,
                    );
                    self.publish(now);
                    self.render();
                    if let Some(tx) = ack {
                        let _ = tx.send(outcome);
                    }
                }
            }
        }
    }

    fn tick(&mut self) {
        let now = Instant::now();
        self.drain_commands();

        let mut cursor = POINT { x: 0, y: 0 };
        let have_cursor = unsafe { GetCursorPos(&mut cursor) != 0 };
        if !self.engine.paused() {
            let k = self.gfx.k;
            let near = if have_cursor {
                let r = self.sprite_rect();
                let m = 6 * k;
                cursor.x >= r.left - m
                    && cursor.x < r.right + m
                    && cursor.y >= r.top - m
                    && cursor.y < r.bottom + m
            } else {
                false
            };
            let sig = Signals {
                now,
                idle_ms: idle_millis(),
                cursor_near: near,
                keys_last_2s: keys_last_2s(now),
            };
            self.local.update(&sig, &mut self.engine);
            if have_cursor {
                let r = self.sprite_rect();
                let (gx, gy) = gaze_toward(cursor, &r, k);
                self.engine.set_gaze(gx, gy);
            }
        }

        let dirty = self.engine.tick(now);
        self.publish(now);
        if dirty {
            self.render();
        }
    }

    // ---------- window messages ----------

    fn on_hit_test(&self, lparam: LPARAM) -> LRESULT {
        let sx = (lparam & 0xFFFF) as u16 as i16 as i32;
        let sy = ((lparam >> 16) & 0xFFFF) as u16 as i16 as i32;
        let mut pt = POINT { x: sx, y: sy };
        unsafe {
            let _ = ScreenToClient(self.hwnd, &mut pt);
        }
        if self.gfx.alpha_at(pt.x, pt.y) > 0 {
            HTCLIENT as LRESULT
        } else {
            HTTRANSPARENT as LRESULT
        }
    }

    fn on_lbutton_down(&mut self) {
        let pt = cursor_pos();
        let (wx, wy) = self.window_pos();
        unsafe {
            SetCapture(self.hwnd);
        }
        self.drag = Some(Drag {
            start_cursor: pt,
            start_win: (wx, wy),
            moved: false,
        });
    }

    fn on_mouse_move(&mut self) {
        let Some(drag) = &mut self.drag else {
            return;
        };
        let pt = cursor_pos();
        let dx = pt.x - drag.start_cursor.x;
        let dy = pt.y - drag.start_cursor.y;
        if dx.abs() > 4 || dy.abs() > 4 {
            drag.moved = true;
        }
        let w = self.gfx.w;
        let h = self.gfx.h;
        unsafe {
            let vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
            let vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
            let vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
            let vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
            let x = (drag.start_win.0 + dx).clamp(vx, (vx + vw - w).max(vx));
            let y = (drag.start_win.1 + dy).clamp(vy, (vy + vh - h).max(vy));
            SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                x,
                y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE,
            );
        }
    }

    fn on_lbutton_up(&mut self) {
        let Some(drag) = self.drag.take() else {
            return;
        };
        unsafe {
            ReleaseCapture();
        }
        if drag.moved {
            self.publish(Instant::now());
        } else {
            self.pet_click();
        }
    }

    fn on_dpi_changed(&mut self, wparam: WPARAM, lparam: LPARAM) {
        let dpi = (wparam & 0xFFFF) as u32;
        let k = render::pixel_scale(if dpi == 0 { 96 } else { dpi });
        self.gfx.resize(k);
        let (x, y) = unsafe {
            let suggested = &*(lparam as *const RECT);
            (suggested.left, suggested.top)
        };
        unsafe {
            SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                x,
                y,
                CANVAS_W * self.gfx.k,
                CANVAS_H * self.gfx.k,
                SWP_NOZORDER | SWP_NOACTIVATE,
            );
        }
        self.render();
        self.publish(Instant::now());
    }

    fn clamp_to_screen(&mut self) {
        unsafe {
            let mut rect: RECT = std::mem::zeroed();
            if GetWindowRect(self.hwnd, &mut rect) == 0 {
                return;
            }
            let vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
            let vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
            let vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
            let vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
            let w = rect.right - rect.left;
            let h = rect.bottom - rect.top;
            let x = rect.left.clamp(vx, (vx + vw - w).max(vx));
            let y = rect.top.clamp(vy, (vy + vh - h).max(vy));
            if x != rect.left || y != rect.top {
                SetWindowPos(
                    self.hwnd,
                    HWND_TOPMOST,
                    x,
                    y,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOACTIVATE,
                );
            }
        }
        self.publish(Instant::now());
    }

    // ---------- tray icon / context menu ----------

    fn tray_add(&mut self) {
        let mut nid: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
        nid.cbSize = size_of::<NOTIFYICONDATAW>() as u32;
        nid.hWnd = self.hwnd;
        nid.uID = TRAY_ID;
        nid.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
        nid.uCallbackMessage = WM_APP_TRAY;
        nid.hIcon = self.icon;
        let tip = wide("Zoro - desktop pet");
        for (slot, ch) in nid.szTip.iter_mut().zip(tip.iter()) {
            *slot = *ch;
        }
        self.notified = unsafe { Shell_NotifyIconW(NIM_ADD, &nid) != 0 };
    }

    fn tray_remove(&mut self) {
        if !self.notified {
            return;
        }
        let mut nid: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
        nid.cbSize = size_of::<NOTIFYICONDATAW>() as u32;
        nid.hWnd = self.hwnd;
        nid.uID = TRAY_ID;
        unsafe {
            let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
        }
        self.notified = false;
    }

    fn on_tray(&mut self, lparam: LPARAM) {
        let event = (lparam & 0xFFFF) as u32;
        if event == WM_RBUTTONUP || event == WM_CONTEXTMENU {
            self.show_menu();
        } else if event == WM_LBUTTONUP || event == WM_LBUTTONDBLCLK {
            self.pet_click();
        }
    }

    fn show_menu(&mut self) {
        let paused = self.engine.paused();
        let muted = self.engine.muted();
        let mut pt = cursor_pos();
        unsafe {
            let menu = CreatePopupMenu();
            if menu.is_null() {
                return;
            }
            let pause_label = wide(if paused {
                "Resume reactions"
            } else {
                "Pause reactions"
            });
            let mute_label = wide(if muted {
                "Unmute speech"
            } else {
                "Mute speech"
            });
            let reset_label = wide("Reset position");
            let ask_label = wide("Ask Zoro…\tCtrl+Alt+Space");
            let journal_label = wide("Open activity journal");
            let setup_label = wide("Open setup…");
            let quit_label = wide("Quit Zoro");
            let pause_flags = MF_STRING | if paused { MF_CHECKED } else { 0 };
            let mute_flags = MF_STRING | if muted { MF_CHECKED } else { 0 };
            AppendMenuW(menu, MF_STRING, IDM_ASK as usize, ask_label.as_ptr());
            AppendMenuW(
                menu,
                MF_STRING,
                IDM_JOURNAL as usize,
                journal_label.as_ptr(),
            );
            AppendMenuW(menu, MF_STRING, IDM_SETUP as usize, setup_label.as_ptr());
            AppendMenuW(menu, MF_SEPARATOR, 0, null());
            AppendMenuW(menu, pause_flags, IDM_PAUSE as usize, pause_label.as_ptr());
            AppendMenuW(menu, mute_flags, IDM_MUTE as usize, mute_label.as_ptr());
            AppendMenuW(menu, MF_SEPARATOR, 0, null());
            AppendMenuW(
                menu,
                MF_STRING,
                IDM_RESET_POS as usize,
                reset_label.as_ptr(),
            );
            AppendMenuW(menu, MF_SEPARATOR, 0, null());
            AppendMenuW(menu, MF_STRING, IDM_QUIT as usize, quit_label.as_ptr());
            SetForegroundWindow(self.hwnd);
            let cmd = TrackPopupMenu(
                menu,
                TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN,
                pt.x,
                pt.y,
                0,
                self.hwnd,
                null(),
            );
            PostMessageW(self.hwnd, WM_NULL, 0, 0);
            DestroyMenu(menu);
            let _ = &mut pt;
            match cmd as u32 {
                IDM_ASK => crate::command::show_bar(),
                IDM_JOURNAL => crate::command::open_journal(),
                IDM_SETUP => crate::command::open_setup(),
                IDM_PAUSE => self.toggle_pause(),
                IDM_MUTE => self.toggle_mute(),
                IDM_RESET_POS => self.reset_position(),
                IDM_QUIT => {
                    PostMessageW(self.hwnd, WM_CLOSE, 0, 0);
                }
                _ => {}
            }
        }
    }

    fn on_destroy(&mut self) {
        unsafe {
            self.tray_remove();
            if !self.hook.is_null() {
                UnhookWindowsHookEx(self.hook);
                self.hook = null_mut();
            }
            UnregisterHotKey(self.hwnd, HOTKEY_TOGGLE);
            KillTimer(self.hwnd, TIMER_TICK);
            crate::command::shutdown();
            if self.icon_owned && !self.icon.is_null() {
                DestroyIcon(self.icon);
            }
            self.icon = null_mut();
        }
    }
}

unsafe extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    unsafe {
        if msg == WM_NCCREATE {
            let cs = lparam as *const CREATESTRUCTW;
            let ptr = (*cs).lpCreateParams as *mut Overlay;
            if !ptr.is_null() {
                (*ptr).hwnd = hwnd;
                SetWindowLongPtrW(hwnd, GWLP_USERDATA, ptr as isize);
            }
            return 1;
        }
        let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut Overlay;
        if ptr.is_null() {
            return DefWindowProcW(hwnd, msg, wparam, lparam);
        }
        let ov = &mut *ptr;
        match msg {
            WM_NCHITTEST => ov.on_hit_test(lparam),
            WM_MOUSEACTIVATE => MA_NOACTIVATE as LRESULT,
            WM_LBUTTONDOWN => {
                ov.on_lbutton_down();
                0
            }
            WM_MOUSEMOVE => {
                ov.on_mouse_move();
                0
            }
            WM_LBUTTONUP => {
                ov.on_lbutton_up();
                0
            }
            windows_sys::Win32::UI::WindowsAndMessaging::WM_CAPTURECHANGED => {
                ov.drag = None;
                0
            }
            WM_RBUTTONUP => {
                ov.show_menu();
                0
            }
            WM_TIMER => {
                if wparam == TIMER_TICK {
                    ov.tick();
                }
                0
            }
            WM_APP_WAKE => {
                ov.drain_commands();
                0
            }
            WM_APP_TRAY => {
                ov.on_tray(lparam);
                0
            }
            WM_HOTKEY => {
                if wparam as i32 == HOTKEY_TOGGLE {
                    ov.toggle_pause();
                }
                0
            }
            WM_DPICHANGED => {
                ov.on_dpi_changed(wparam, lparam);
                0
            }
            WM_DISPLAYCHANGE | WM_SETTINGCHANGE => {
                ov.clamp_to_screen();
                0
            }
            WM_CLOSE => {
                DestroyWindow(hwnd);
                0
            }
            WM_DESTROY => {
                ov.on_destroy();
                PostQuitMessage(0);
                0
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }
}

/// Run the pet overlay on the calling thread until the user quits.
pub fn run(
    shared: Arc<Shared>,
    cmd_rx: std::sync::mpsc::Receiver<Cmd>,
    hwnd_slot: Arc<AtomicIsize>,
    _port: u16,
) -> i32 {
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let dpi = GetDpiForSystem();
        let k = render::pixel_scale(if dpi == 0 { 96 } else { dpi });
        let Some(gfx) = Gfx::new(k) else {
            eprintln!("zoro: could not create the layered-window surface");
            return 1;
        };
        let now = Instant::now();
        let personality = crate::personality::Personality::from_env();
        {
            let mut snap = shared.lock();
            snap.personality = personality.name();
        }
        let (icon, icon_owned) = make_icon();
        let mut overlay = Box::new(Overlay {
            hwnd: null_mut(),
            cmd_rx,
            shared,
            hwnd_slot,
            engine: Engine::new(now),
            local: LocalBrain::with_personality(personality),
            gfx,
            started: now,
            icon,
            icon_owned,
            notified: false,
            hook: null_mut(),
            drag: None,
        });

        let hinstance = GetModuleHandleW(null());
        let class_name = wide("ZoroPetWindow");
        let wc = WNDCLASSEXW {
            cbSize: size_of::<WNDCLASSEXW>() as u32,
            style: 0,
            lpfnWndProc: Some(wndproc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: hinstance,
            hIcon: overlay.icon,
            hCursor: LoadCursorW(null_mut(), IDC_ARROW),
            hbrBackground: null_mut(),
            lpszMenuName: null(),
            lpszClassName: class_name.as_ptr(),
            hIconSm: overlay.icon,
        };
        if RegisterClassExW(&wc) == 0 {
            eprintln!("zoro: RegisterClassExW failed");
            return 1;
        }

        let (x, y) = default_position(k);
        let title = wide("Zoro");
        let ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
        let w = CANVAS_W * k;
        let h = CANVAS_H * k;
        let hwnd = CreateWindowExW(
            ex_style,
            class_name.as_ptr(),
            title.as_ptr(),
            WS_POPUP,
            x,
            y,
            w,
            h,
            null_mut(),
            null_mut(),
            hinstance,
            &mut *overlay as *mut Overlay as *const c_void,
        );
        if hwnd.is_null() {
            eprintln!("zoro: CreateWindowExW failed");
            return 1;
        }
        overlay.hwnd = hwnd;
        overlay.hwnd_slot.store(hwnd as isize, Ordering::SeqCst);

        overlay.tray_add();
        if !crate::command::create() {
            eprintln!("zoro: the command bar could not be created; Ctrl+Alt+Z and the tray menu still work");
        }
        let hook = SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard_hook_proc), hinstance, 0);
        if hook.is_null() {
            eprintln!("zoro: low-level keyboard hook unavailable; typing reactions are off");
        } else {
            overlay.hook = hook;
        }
        if RegisterHotKey(
            hwnd,
            HOTKEY_TOGGLE,
            MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
            'Z' as u32,
        ) == 0
        {
            eprintln!(
                "zoro: Ctrl+Alt+Z is already taken by another app; use the tray menu to pause"
            );
        }
        SetTimer(hwnd, TIMER_TICK, TICK_MS, None);

        overlay.publish(Instant::now());
        overlay.render();
        ShowWindow(hwnd, SW_SHOWNOACTIVATE);
        SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            x,
            y,
            w,
            h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        );

        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            // When the command bar is visible, Tab/Enter/Esc belong to it: a handled
            // message must not be translated or dispatched a second time.
            if !crate::command::handle_navigation(&msg) {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
        msg.wParam as i32
    }
}
