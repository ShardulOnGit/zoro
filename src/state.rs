//! Shared state between the overlay (UI thread) and the localhost API threads.

use crate::anim::ReactOutcome;
use serde::Serialize;
use std::sync::mpsc::SyncSender;
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::Duration;

pub const PET_NAME: &str = "zoro";
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// Window message posted to the overlay when a command is queued.
pub const WM_APP_WAKE: u32 = 0x8000 + 1;

#[derive(Clone, Debug, Serialize)]
pub struct Position {
    pub x: i32,
    pub y: i32,
}

#[derive(Clone, Debug, Serialize)]
pub struct ApiInfo {
    pub host: &'static str,
    pub port: u16,
}

/// Everything the API reports about the pet. Serialized as JSON for
/// `GET /v1/pet/state` and streamed over `WS /v1/pet/state`.
#[derive(Clone, Debug, Serialize)]
pub struct Snapshot {
    pub name: &'static str,
    pub version: &'static str,
    /// Animation currently on screen.
    pub animation: String,
    /// Which layer won: "user" (petting), "agent" (API), or "local" (built-in rules).
    pub animation_source: &'static str,
    /// Active API-driven state, if any (survives petting and local reactions).
    pub agent_animation: Option<String>,
    /// Built-in reaction layer state: idle | curious | work | sleep.
    pub base_animation: String,
    /// Visible speech bubble text (null while muted or paused).
    pub speech: Option<String>,
    pub paused: bool,
    pub muted: bool,
    /// Top-left corner of the pet window in physical screen pixels.
    pub position: Position,
    /// How many times the user has petted Zoro this session.
    pub pets: u32,
    /// Selected personality (playful | calm | focused) shaping local lines/timings.
    pub personality: &'static str,
    /// Incremented whenever a field other than uptime_ms/position changes.
    pub seq: u64,
    pub uptime_ms: u64,
    pub api: ApiInfo,
}

impl Snapshot {
    pub fn new(port: u16) -> Self {
        Snapshot {
            name: PET_NAME,
            version: VERSION,
            animation: "idle".to_string(),
            animation_source: "local",
            agent_animation: None,
            base_animation: "idle".to_string(),
            speech: None,
            paused: false,
            muted: false,
            position: Position { x: 0, y: 0 },
            pets: 0,
            personality: "playful",
            seq: 0,
            uptime_ms: 0,
            api: ApiInfo {
                host: "127.0.0.1",
                port,
            },
        }
    }

    pub fn to_json(&self) -> String {
        serde_json::to_string(self).unwrap_or_else(|_| "{}".to_string())
    }
}

/// Mutex + condvar pair: API threads wait on `changed` for the next state event.
pub struct Shared {
    snapshot: Mutex<Snapshot>,
    changed: Condvar,
}

impl Shared {
    pub fn new(port: u16) -> Self {
        Shared {
            snapshot: Mutex::new(Snapshot::new(port)),
            changed: Condvar::new(),
        }
    }

    pub fn lock(&self) -> MutexGuard<'_, Snapshot> {
        self.snapshot
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    pub fn notify(&self) {
        self.changed.notify_all();
    }

    pub fn wait_timeout<'a>(
        &self,
        guard: MutexGuard<'a, Snapshot>,
        dur: Duration,
    ) -> (MutexGuard<'a, Snapshot>, bool) {
        let (guard, timeout) = self
            .changed
            .wait_timeout(guard, dur)
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        (guard, timeout.timed_out())
    }
}

/// Commands sent from the API threads to the overlay (UI) thread.
/// Tray actions are handled directly on the UI thread and never go through here.
pub enum Cmd {
    React {
        anim: &'static str,
        speech: Option<String>,
        duration_ms: Option<u64>,
        priority: u8,
        ack: Option<SyncSender<ReactOutcome>>,
    },
}
