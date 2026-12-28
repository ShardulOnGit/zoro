//! Pet animation state machine.
//!
//! Three layers decide what is on screen:
//!   1. user layer  - petting/clicking Zoro (priority 3, short lived)
//!   2. agent layer - states pushed by the brain through `POST /v1/pet/react`
//!   3. local layer - built-in reactions (idle / curious / work / sleep)
//!
//! The highest live priority wins; ties go to the user, then the agent, then
//! local. Speech bubbles live in their own slot with their own expiry.

use crate::sprites::{self, AnimDef, Eye, Frame, Mouth};
use std::collections::HashMap;
use std::time::{Duration, Instant};

/// States without an explicit TTL are capped at this long, so a crashed brain
/// can never leave Zoro stuck in e.g. "waiting_approval" forever.
pub const MAX_PERSIST_MS: u64 = 600_000;
pub const MAX_SPEECH_CHARS: usize = 240;
pub const USER_PRIORITY: u8 = 3;

const GAZE_FRAMES: [u16; 4] = [600, 300, 120, 450];
const PET_LINES: [&str; 4] = [
    "Purrr...",
    "That tickles!",
    "Hi there!",
    "More pets please!",
];
const USER_PET_MS: u64 = 1650;

/// Map API animation names (and friendly aliases) to canonical sprite names.
pub fn canonical_animation(input: &str) -> Option<&'static str> {
    let key = input.trim().to_ascii_lowercase();
    let name = match key.as_str() {
        "idle" => "idle",
        "curious" => "curious",
        "happy" => "happy",
        "talk" | "talking" => "talk",
        "listen" | "listening" => "listen",
        "think" | "thinking" => "think",
        "work" | "working" => "work",
        "wait" | "waiting" | "waiting_approval" | "approval" => "wait",
        "celebrate" | "celebrating" => "celebrate",
        "oops" | "error" | "failure" => "oops",
        "sleep" | "sleeping" => "sleep",
        "walk" | "walking" => "walk",
        _ => return None,
    };
    Some(name)
}

/// Default lifetime for states that represent a short moment. `None` means
/// "persistent until replaced" (still capped by `MAX_PERSIST_MS`).
fn default_duration(anim: &str) -> Option<u64> {
    match anim {
        "happy" => Some(1800),
        "celebrate" => Some(2800),
        "oops" => Some(2200),
        "curious" => Some(1600),
        "talk" => Some(1800),
        "walk" => Some(1800),
        _ => None,
    }
}

#[derive(Clone, Debug)]
struct Layer {
    anim: &'static str,
    priority: u8,
    expires_at: Instant,
}

#[derive(Clone, Debug)]
struct Speech {
    text: String,
    until: Instant,
}

pub struct ReactInput {
    pub anim: &'static str,
    pub speech: Option<String>,
    pub duration_ms: Option<u64>,
    pub priority: u8,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReactOutcome {
    pub applied: bool,
    pub reason: Option<&'static str>,
}

impl ReactOutcome {
    fn applied() -> Self {
        ReactOutcome {
            applied: true,
            reason: None,
        }
    }
    fn ignored(reason: &'static str) -> Self {
        ReactOutcome {
            applied: false,
            reason: Some(reason),
        }
    }
}

pub struct Engine {
    anims: Vec<AnimDef>,
    index: HashMap<&'static str, usize>,
    /// Same four idle frames with eyes shifted for each gaze direction.
    gaze_idle: HashMap<(i32, i32), Vec<(Frame, u16)>>,
    agent: Option<Layer>,
    user: Option<Layer>,
    local_anim: &'static str,
    local_until: Option<Instant>,
    speech: Option<Speech>,
    paused: bool,
    muted: bool,
    pets: u32,
    display_anim: &'static str,
    display_source: &'static str,
    cur_frame: usize,
    frame_started: Instant,
    gaze: (i32, i32),
    dirty: bool,
}

impl Engine {
    pub fn new(now: Instant) -> Self {
        let anims = sprites::build_animations();
        let mut index = HashMap::new();
        for (i, a) in anims.iter().enumerate() {
            index.insert(a.name, i);
        }
        let mut gaze_idle = HashMap::new();
        for dx in -1..=1 {
            for dy in -1..=1 {
                let frames = vec![
                    (
                        sprites::cat(Eye::Open, Mouth::Smile, dx, dy, false, 0),
                        GAZE_FRAMES[0],
                    ),
                    (
                        sprites::cat(Eye::Open, Mouth::Smile, dx, dy, false, 1),
                        GAZE_FRAMES[1],
                    ),
                    (
                        sprites::cat(Eye::Closed, Mouth::Smile, dx, dy, false, 0),
                        GAZE_FRAMES[2],
                    ),
                    (
                        sprites::cat(Eye::Open, Mouth::Smile, dx, dy, false, 0),
                        GAZE_FRAMES[3],
                    ),
                ];
                gaze_idle.insert((dx, dy), frames);
            }
        }
        Engine {
            anims,
            index,
            gaze_idle,
            agent: None,
            user: None,
            local_anim: "idle",
            local_until: None,
            speech: None,
            paused: false,
            muted: false,
            pets: 0,
            display_anim: "idle",
            display_source: "local",
            cur_frame: 0,
            frame_started: now,
            gaze: (0, 0),
            dirty: true,
        }
    }

    // ---------- queries ----------

    pub fn displayed(&self) -> (&'static str, &'static str) {
        (self.display_anim, self.display_source)
    }

    pub fn agent_animation(&self) -> Option<&'static str> {
        self.agent.as_ref().map(|l| l.anim)
    }

    /// The built-in layer's state even while an agent/user layer covers it.
    pub fn base_animation(&self) -> &'static str {
        if self.paused {
            "sleep"
        } else {
            self.local_anim
        }
    }

    /// Speech text that should be visible right now (hidden while muted or paused).
    pub fn visible_speech(&self) -> Option<&str> {
        if self.muted || self.paused {
            None
        } else {
            self.speech.as_ref().map(|s| s.text.as_str())
        }
    }

    pub fn bubble(&self) -> Option<&str> {
        self.visible_speech()
    }

    pub fn paused(&self) -> bool {
        self.paused
    }

    pub fn muted(&self) -> bool {
        self.muted
    }

    pub fn pets(&self) -> u32 {
        self.pets
    }

    fn active_frames(&self) -> &[(Frame, u16)] {
        if self.display_anim == "idle" && self.display_source == "local" && self.gaze != (0, 0) {
            if let Some(frames) = self.gaze_idle.get(&self.gaze) {
                return frames;
            }
        }
        let idx = self.index.get(self.display_anim).copied().unwrap_or(0);
        &self.anims[idx].frames
    }

    /// The frame that should be on screen right now.
    pub fn frame(&self) -> &Frame {
        let frames = self.active_frames();
        let idx = self.cur_frame.min(frames.len().saturating_sub(1));
        &frames[idx].0
    }

    // ---------- commands ----------

    /// Purge expired layers/speech and pick the winning layer for `now`.
    fn refresh(&mut self, now: Instant) {
        if self.agent.as_ref().is_some_and(|l| now >= l.expires_at) {
            self.agent = None;
            self.dirty = true;
        }
        if self.user.as_ref().is_some_and(|l| now >= l.expires_at) {
            self.user = None;
            self.dirty = true;
        }
        if let Some(until) = self.local_until {
            if now >= until {
                self.local_until = None;
                if self.local_anim != "idle" {
                    self.local_anim = "idle";
                }
                self.dirty = true;
            }
        }
        if self.speech.as_ref().is_some_and(|s| now >= s.until) {
            self.speech = None;
            self.dirty = true;
        }

        let resolved: (&'static str, &'static str) = if self.paused {
            ("sleep", "local")
        } else {
            // (anim, source, priority)
            let mut best: Option<(&'static str, &'static str, u8)> = None;
            if let Some(u) = &self.user {
                best = Some((u.anim, "user", u.priority));
            }
            if let Some(a) = &self.agent {
                if best.is_none_or(|b| a.priority > b.2) {
                    best = Some((a.anim, "agent", a.priority));
                }
            }
            match best {
                Some((anim, source, _)) => (anim, source),
                None => (self.local_anim, "local"),
            }
        };
        if resolved != (self.display_anim, self.display_source) {
            self.display_anim = resolved.0;
            self.display_source = resolved.1;
            self.cur_frame = 0;
            self.frame_started = now;
            self.dirty = true;
        }
    }

    /// Apply an API reaction. Returns whether it was applied and why not.
    pub fn react(&mut self, req: ReactInput, now: Instant) -> ReactOutcome {
        self.refresh(now);
        if self.paused {
            return ReactOutcome::ignored("paused");
        }
        let anim = req.anim;

        // Bare "idle" is the reset gesture: drop agent/user layers and the bubble.
        if anim == "idle" && req.speech.is_none() && req.duration_ms.is_none() {
            self.agent = None;
            self.user = None;
            self.speech = None;
            self.dirty = true;
            self.refresh(now);
            return ReactOutcome::applied();
        }

        if let Some(active) = &self.agent {
            if req.priority < active.priority {
                return ReactOutcome::ignored("lower_priority");
            }
        }

        let speech_ms = req.speech.as_ref().map(|text| {
            let chars = text.chars().count() as u64;
            let natural = (1500 + 60 * chars).clamp(1500, 12_000);
            match req.duration_ms {
                Some(d) => d.clamp(600, MAX_PERSIST_MS),
                None => natural,
            }
        });
        let anim_ms: u64 = match req.duration_ms {
            Some(d) => d.clamp(100, MAX_PERSIST_MS),
            None => match (anim, speech_ms) {
                // A talking (or speech-carrying idle) frame lasts as long as the line.
                ("talk" | "idle", Some(ms)) => ms,
                _ => default_duration(anim).unwrap_or(MAX_PERSIST_MS),
            },
        };

        self.agent = Some(Layer {
            anim,
            priority: req.priority.min(USER_PRIORITY),
            expires_at: now + Duration::from_millis(anim_ms),
        });
        if let (Some(text), Some(ms)) = (req.speech, speech_ms) {
            self.speech = Some(Speech {
                text,
                until: now + Duration::from_millis(ms),
            });
        }
        self.dirty = true;
        self.refresh(now);
        ReactOutcome::applied()
    }

    /// The user clicked/petted Zoro. Ignored while paused.
    pub fn user_pet(&mut self, now: Instant) -> bool {
        self.refresh(now);
        if self.paused {
            return false;
        }
        self.pets = self.pets.wrapping_add(1);
        self.user = Some(Layer {
            anim: "happy",
            priority: USER_PRIORITY,
            expires_at: now + Duration::from_millis(USER_PET_MS),
        });
        if !self.muted {
            let text =
                PET_LINES[((self.pets.saturating_sub(1)) as usize) % PET_LINES.len()].to_string();
            self.speech = Some(Speech {
                text,
                until: now + Duration::from_millis(1500),
            });
        }
        self.dirty = true;
        self.refresh(now);
        true
    }

    /// Local one-liner (e.g. waking up). Only speaks when nothing else is on screen.
    pub fn local_say(&mut self, text: &str, now: Instant, dur_ms: u64) {
        if self.muted || self.paused {
            return;
        }
        self.refresh(now);
        if self.speech.is_some() {
            return;
        }
        self.speech = Some(Speech {
            text: text.to_string(),
            until: now + Duration::from_millis(dur_ms.clamp(100, MAX_PERSIST_MS)),
        });
        self.dirty = true;
    }

    /// Set the built-in reaction layer (idle / curious / work / sleep).
    pub fn set_local(&mut self, anim: &'static str, until: Option<Instant>, now: Instant) {
        if self.local_anim != anim || self.local_until != until {
            self.local_anim = anim;
            self.local_until = until;
            self.dirty = true;
        }
        self.refresh(now);
    }

    pub fn set_paused(&mut self, paused: bool, now: Instant) {
        if self.paused != paused {
            self.paused = paused;
            self.dirty = true;
            self.refresh(now);
        }
    }

    pub fn set_muted(&mut self, muted: bool) {
        if self.muted != muted {
            self.muted = muted;
            self.dirty = true;
        }
    }

    /// Point the eyes (-1..=1 on each axis). Returns true when the gaze changed.
    pub fn set_gaze(&mut self, dx: i32, dy: i32) -> bool {
        let gaze = (dx.clamp(-1, 1), dy.clamp(-1, 1));
        if self.gaze == gaze {
            return false;
        }
        self.gaze = gaze;
        if !self.paused && self.display_source == "local" && self.display_anim == "idle" {
            self.dirty = true;
        }
        true
    }

    /// Advance expiries and frame timers. Returns true if the picture changed.
    pub fn tick(&mut self, now: Instant) -> bool {
        self.refresh(now);
        let len = self.active_frames().len();
        if len > 0 {
            if self.cur_frame >= len {
                self.cur_frame = 0;
            }
            let mut guard = 0;
            loop {
                let dur = {
                    let frames = self.active_frames();
                    Duration::from_millis(frames[self.cur_frame].1 as u64)
                };
                if now.saturating_duration_since(self.frame_started) >= dur {
                    self.frame_started += dur;
                    self.cur_frame = (self.cur_frame + 1) % len;
                    self.dirty = true;
                } else {
                    break;
                }
                guard += 1;
                if guard >= 64 {
                    // Woke up from sleep or a long stall: re-anchor instead of spinning.
                    self.frame_started = now;
                    break;
                }
            }
        }
        std::mem::take(&mut self.dirty)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ms(now: Instant, n: u64) -> Instant {
        now + Duration::from_millis(n)
    }

    fn input(
        anim: &'static str,
        speech: Option<&str>,
        duration_ms: Option<u64>,
        priority: u8,
    ) -> ReactInput {
        ReactInput {
            anim,
            speech: speech.map(str::to_string),
            duration_ms,
            priority,
        }
    }

    #[test]
    fn aliases_map_to_canonical_names() {
        assert_eq!(canonical_animation("waiting_approval"), Some("wait"));
        assert_eq!(canonical_animation("WORKING"), Some("work"));
        assert_eq!(canonical_animation(" Thinking "), Some("think"));
        assert_eq!(canonical_animation("celebrate"), Some("celebrate"));
        assert_eq!(canonical_animation("nope"), None);
        for name in sprites::ANIMATION_NAMES {
            assert_eq!(
                canonical_animation(name),
                Some(name),
                "canonical {name} must round-trip"
            );
        }
    }

    #[test]
    fn agent_state_shows_then_falls_back_to_local() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        let out = e.react(input("celebrate", Some("All done!"), None, 1), now);
        assert!(out.applied);
        assert_eq!(e.displayed(), ("celebrate", "agent"));
        assert_eq!(e.visible_speech(), Some("All done!"));
        assert_eq!(e.agent_animation(), Some("celebrate"));

        // celebrate lives 2800 ms, the bubble "All done!" 1500 + 9*60 = 2040 ms
        e.tick(ms(now, 2040));
        assert_eq!(e.visible_speech(), None);
        assert_eq!(e.displayed(), ("celebrate", "agent"));
        e.tick(ms(now, 2801));
        assert_eq!(e.displayed(), ("idle", "local"));
        assert_eq!(e.agent_animation(), None);
    }

    #[test]
    fn persistent_state_is_capped_and_talk_ties_to_speech() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("wait", Some("Delete 12 files?"), None, 1), now);
        e.tick(ms(now, 30_000));
        assert_eq!(e.displayed(), ("wait", "agent"), "wait persists");
        assert_eq!(e.visible_speech(), None);
        e.tick(ms(now, MAX_PERSIST_MS + 1));
        assert_eq!(
            e.displayed(),
            ("idle", "local"),
            "persistent state must expire at the cap"
        );

        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("talk", Some("Hello there friend"), None, 1), now);
        // 1500 + 18*60 = 2580 ms for both
        e.tick(ms(now, 2579));
        assert_eq!(e.displayed(), ("talk", "agent"));
        e.tick(ms(now, 2581));
        assert_eq!(e.displayed(), ("idle", "local"));
        assert_eq!(e.visible_speech(), None);
    }

    #[test]
    fn lower_priority_is_ignored_and_idle_resets() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        assert!(e.react(input("wait", None, None, 2), now).applied);
        let ignored = e.react(input("work", None, None, 1), now);
        assert!(!ignored.applied);
        assert_eq!(ignored.reason, Some("lower_priority"));
        assert_eq!(e.displayed(), ("wait", "agent"));
        assert!(e.react(input("celebrate", None, None, 2), now).applied);
        let reset = e.react(input("idle", None, None, 1), now);
        assert!(reset.applied);
        assert_eq!(e.displayed(), ("idle", "local"));
    }

    #[test]
    fn petting_wins_briefly_then_agent_state_returns() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("wait", Some("Approve?"), Some(60_000), 1), now);
        assert!(e.user_pet(now));
        assert_eq!(e.displayed(), ("happy", "user"));
        assert_eq!(e.pets(), 1);
        assert_eq!(e.visible_speech(), Some("Purrr..."));
        e.tick(ms(now, USER_PET_MS + 1));
        assert_eq!(e.displayed(), ("wait", "agent"));
        // second pet uses the next line
        assert!(e.user_pet(ms(now, USER_PET_MS + 2)));
        assert_eq!(e.visible_speech(), Some("That tickles!"));
    }

    #[test]
    fn pause_shows_sleep_and_rejects_react() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("work", Some("Busy"), Some(10_000), 1), now);
        e.set_paused(true, now);
        assert_eq!(e.displayed(), ("sleep", "local"));
        assert_eq!(e.base_animation(), "sleep");
        assert_eq!(e.visible_speech(), None);
        assert!(!e.user_pet(now));
        let out = e.react(input("happy", None, None, 1), now);
        assert_eq!(out.reason, Some("paused"));
        e.set_paused(false, ms(now, 100));
        assert_eq!(e.displayed(), ("work", "agent"));
    }

    #[test]
    fn mute_hides_bubble_but_keeps_animation() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("oops", Some("Something broke"), None, 1), now);
        assert_eq!(e.visible_speech(), Some("Something broke"));
        e.set_muted(true);
        assert_eq!(e.visible_speech(), None);
        assert_eq!(e.displayed(), ("oops", "agent"));
        e.set_muted(false);
        assert_eq!(e.visible_speech(), Some("Something broke"));
    }

    #[test]
    fn local_layer_transitions_and_expiry() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.set_local("sleep", None, now);
        assert_eq!(e.displayed(), ("sleep", "local"));
        e.set_local("curious", Some(ms(now, 1600)), now);
        assert_eq!(e.displayed(), ("curious", "local"));
        e.tick(ms(now, 1601));
        assert_eq!(e.displayed(), ("idle", "local"));
        assert_eq!(e.base_animation(), "idle");
    }

    #[test]
    fn tick_drives_frames_and_sets_dirty_only_on_change() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        assert!(e.tick(now), "first tick consumes the initial dirty flag");
        assert!(
            !e.tick(ms(now, 50)),
            "nothing changes 50 ms into a 600 ms idle frame"
        );
        assert!(e.tick(ms(now, 601)), "frame 2 starts after 600 ms");
        assert!(!e.tick(ms(now, 610)));
        assert!(
            e.tick(ms(now, 1000)),
            "gaze change invalidates the idle frame"
        );
        e.set_gaze(-1, 1);
        assert!(e.tick(ms(now, 1001)), "gaze change marks dirty");
        assert!(!e.tick(ms(now, 1010)));
    }

    #[test]
    fn gaze_only_affects_local_idle_and_clamps() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.tick(now);
        assert!(e.set_gaze(-5, 5));
        assert!(!e.set_gaze(-1, 1));
        let gaze_frame = e.frame().clone();
        assert_ne!(
            &gaze_frame,
            e.gaze_idle.get(&(0, 0)).map(|f| &f[0].0).unwrap()
        );
        // While an agent animation is showing the displayed frame does not depend on gaze.
        e.set_gaze(0, 0);
        e.react(input("happy", None, None, 1), now);
        e.tick(now);
        let before = e.frame().clone();
        e.set_gaze(1, -1);
        e.tick(ms(now, 1));
        assert_eq!(&before, e.frame());
    }

    #[test]
    fn speech_only_request_defaults_are_handled_upstream_but_talk_ttl_follows_text() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        e.react(input("talk", Some("Hi"), Some(5000), 1), now);
        e.tick(ms(now, 4999));
        assert_eq!(e.displayed(), ("talk", "agent"));
        assert_eq!(e.visible_speech(), Some("Hi"));
        e.tick(ms(now, 5001));
        assert_eq!(e.displayed(), ("idle", "local"));
        assert_eq!(e.visible_speech(), None);
    }

    #[test]
    pub fn frame_access_never_panics_for_every_animation() {
        let now = Instant::now();
        let mut e = Engine::new(now);
        for name in sprites::ANIMATION_NAMES {
            let anim = canonical_animation(name).unwrap();
            e.react(input(anim, None, Some(1000), 1), now);
            for step in 0..40u64 {
                e.tick(ms(now, step * 40));
                let _ = e.frame();
            }
        }
    }
}
