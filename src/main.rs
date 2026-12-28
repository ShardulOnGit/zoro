//! Zoro - a lightweight pixel desktop pet that is the face of an agent backend.
//!
//! Run `zoro` with no arguments to put the cat on your desktop. It serves a
//! localhost API on 127.0.0.1:7788 (override with `--port`).

mod anim;
mod api;
mod command;
mod font;
mod gfx;
mod locals;
mod net;
mod overlay;
mod personality;
mod render;
mod sprites;
mod state;

use state::{Cmd, Shared};
use std::io::Write;
use std::sync::atomic::AtomicIsize;
use std::sync::Arc;

const DEFAULT_PORT: u16 = 7788;

fn print_help() {
    println!(
        "zoro {version} - desktop pet + localhost API

USAGE:
    zoro [OPTIONS]

OPTIONS:
    --port <PORT>          API port on 127.0.0.1 (default {DEFAULT_PORT})
    --dump-sheet <FILE>    Write the generated sprite sheet as a PPM image and exit
    -V, --version          Print version and exit
    -h, --help             Print this help and exit

DESKTOP CONTROLS:
    drag                   Move Zoro (stays on screen, topmost)
    click                  Pet Zoro (happy + hearts)
    right-click            Menu: ask Zoro, pause, mute, reset position, quit
    Ctrl+Alt+Z             Toggle pause (Zoro sleeps and ignores API reactions)
    Ctrl+Alt+Space         Toggle the \"Ask Zoro\" command bar

    BRAIN LINK (command bar + tray \"Ask Zoro\"):
    ZORO_BRAIN_URL         Brain URL (default http://127.0.0.1:7790)
    ZORO_BRAIN_TOKEN       Brain auth token (falls back to ZORO_AUTH_TOKEN and <data_dir>/token.txt)

API (localhost only):
    GET  /health                     liveness + version
    GET  /v1/pet/state               current state snapshot
    GET  /v1/pet/state  (WebSocket)  snapshot on connect, then one message per change
    GET  /v1/pet/animations          animation names, aliases and duration/priority rules
    POST /v1/pet/react               {{\"animation\":\"waiting_approval\",\"speech\":\"Approve?\"}}

    Try: curl -s http://127.0.0.1:{DEFAULT_PORT}/v1/pet/state
         curl -s -X POST http://127.0.0.1:{DEFAULT_PORT}/v1/pet/react -H \"Content-Type: application/json\" -d \"{{\\\"animation\\\":\\\"celebrate\\\",\\\"speech\\\":\\\"All done!\\\"}}\"",
        version = env!("CARGO_PKG_VERSION")
    );
}

/// Dump all generated frames on a flat background as a binary PPM (P6).
fn dump_sheet_ppm(path: &str) -> std::io::Result<(usize, usize, usize)> {
    let (w, h, rgba) = sprites::dump_sheet();
    let total_frames: usize = sprites::build_animations()
        .iter()
        .map(|a| a.frames.len())
        .sum();
    let bg = [90u16, 110, 140];
    let mut out = Vec::with_capacity(w * h * 3);
    for px in rgba.chunks_exact(4) {
        let a = px[3] as u16;
        for (c, b) in px[..3].iter().zip(bg) {
            out.push(((*c as u16 * a + b * (255 - a)) / 255) as u8);
        }
    }
    let mut file = std::fs::File::create(path)?;
    write!(file, "P6\n{w} {h}\n255\n")?;
    file.write_all(&out)?;
    Ok((w, h, total_frames))
}

/// When Zoro is launched by double-click it owns a console nobody wants to see.
/// If it shares the console with a terminal, leave that terminal alone.
fn hide_own_console_if_exclusive() {
    unsafe {
        use windows_sys::Win32::System::Console::{GetConsoleProcessList, GetConsoleWindow};
        use windows_sys::Win32::UI::WindowsAndMessaging::{ShowWindow, SW_HIDE};
        let mut list = [0u32; 4];
        let count = GetConsoleProcessList(list.as_mut_ptr(), list.len() as u32);
        if count == 1 {
            let console = GetConsoleWindow();
            if !console.is_null() {
                ShowWindow(console, SW_HIDE);
            }
        }
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut port = DEFAULT_PORT;
    let mut dump_sheet: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "-h" | "--help" => {
                print_help();
                return;
            }
            "-V" | "--version" => {
                println!("zoro {}", env!("CARGO_PKG_VERSION"));
                return;
            }
            "--port" => {
                i += 1;
                match args.get(i).and_then(|p| p.parse::<u16>().ok()) {
                    Some(p) if p > 0 => port = p,
                    _ => {
                        eprintln!("zoro: --port needs a port number between 1 and 65535");
                        std::process::exit(2);
                    }
                }
            }
            "--dump-sheet" => {
                i += 1;
                match args.get(i) {
                    Some(p) => dump_sheet = Some(p.clone()),
                    None => {
                        eprintln!("zoro: --dump-sheet needs an output path (e.g. sheet.ppm)");
                        std::process::exit(2);
                    }
                }
            }
            other => {
                eprintln!("zoro: unknown argument `{other}` (try --help)");
                std::process::exit(2);
            }
        }
        i += 1;
    }

    if let Some(path) = dump_sheet {
        match dump_sheet_ppm(&path) {
            Ok((w, h, frames)) => println!("wrote {path}: {w}x{h}, {frames} frames"),
            Err(err) => {
                eprintln!("zoro: could not write {path}: {err}");
                std::process::exit(1);
            }
        }
        return;
    }

    hide_own_console_if_exclusive();

    let listener = match api::bind(port) {
        Ok(l) => l,
        Err(err) => {
            eprintln!(
                "zoro: cannot listen on 127.0.0.1:{port}: {err} (is another Zoro already running?)"
            );
            std::process::exit(1);
        }
    };
    let shared = Arc::new(Shared::new(port));
    let (cmd_tx, cmd_rx) = std::sync::mpsc::channel::<Cmd>();
    let hwnd_slot = Arc::new(AtomicIsize::new(0));
    let auth_token = std::env::var("ZORO_PET_TOKEN")
        .ok()
        .or_else(|| std::env::var("ZORO_AUTH_TOKEN").ok())
        .map(|t| t.trim().to_string())
        .filter(|t| !t.is_empty());
    let ctx = Arc::new(api::ApiCtx {
        shared: shared.clone(),
        cmd_tx: cmd_tx.clone(),
        hwnd_slot: hwnd_slot.clone(),
        port,
        auth_token,
    });
    if let Err(err) = std::thread::Builder::new()
        .name("zoro-api".into())
        .spawn(move || api::serve(listener, ctx))
    {
        eprintln!("zoro: could not start API thread: {err}");
        std::process::exit(1);
    }

    eprintln!(
        "zoro {VERSION} listening on http://127.0.0.1:{port}",
        VERSION = env!("CARGO_PKG_VERSION")
    );
    let code = overlay::run(shared, cmd_rx, hwnd_slot, port);
    drop(cmd_tx);
    std::process::exit(code);
}
