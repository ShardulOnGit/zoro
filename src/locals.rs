//! Built-in reactions that need no network and no API calls.
//!
//! Signals: time since last keyboard/mouse input, whether the cursor is near
//! Zoro, and how many keys were pressed in the last two seconds (counts only,
//! never key codes). The rules are pure so they can be unit tested.

use crate::anim::Engine;
use crate::personality::Personality;
use std::time::{Duration, Instant};

pub const CURIOSITY_DELAY_MS: u64 = 350;
pub const TYPING_KEYS_IN_WINDOW: u32 = 6;
pub const TYPING_LINGER_MS: u64 = 2_400;
pub const WAKE_MS: u64 = 600;
const WAKE_LINE_MS: u64 = 1_800;

#[derive(Clone, Copy, Debug)]
pub struct Signals {
    pub now: Instant,
    /// Milliseconds since the last keyboard or mouse input anywhere on the desktop.
    pub idle_ms: u64,
    /// True when the cursor is within the pet's "personal space".
    pub cursor_near: bool,
    /// Key-down events (not key codes) counted over the last two seconds.
    pub keys_last_2s: u32,
}

pub struct LocalBrain {
    personality: Personality,
    asleep: bool,
    near_since: Option<Instant>,
    curious_armed: bool,
    /// Hover-triggered curiosity window.
    curious_until: Option<Instant>,
    /// Waking up makes Zoro curious for a moment, independent of the cursor.
    wake_curious_until: Option<Instant>,
    typing_until: Option<Instant>,
}

impl Default for LocalBrain {
    fn default() -> Self {
        Self::new()
    }
}

impl LocalBrain {
    pub fn new() -> Self {
        Self::with_personality(Personality::Playful)
    }

    /// Build a local brain whose lines and timings come from `personality`.
    pub fn with_personality(personality: Personality) -> Self {
        LocalBrain {
            personality,
            asleep: false,
            near_since: None,
            curious_armed: true,
            curious_until: None,
            wake_curious_until: None,
            typing_until: None,
        }
    }

    #[cfg(test)]
    pub fn asleep(&self) -> bool {
        self.asleep
    }

    /// Forget transient proximity/typing state (used when un-pausing).
    pub fn reset_transients(&mut self) {
        self.near_since = None;
        self.curious_armed = true;
        self.curious_until = None;
        self.wake_curious_until = None;
        self.typing_until = None;
    }

    pub fn update(&mut self, sig: &Signals, engine: &mut Engine) {
        let now = sig.now;

        if sig.idle_ms >= self.personality.sleep_after_ms() {
            if !self.asleep {
                self.asleep = true;
                self.curious_until = None;
                self.wake_curious_until = None;
                self.typing_until = None;
                self.near_since = None;
                self.curious_armed = true;
            }
        } else if self.asleep && sig.idle_ms < WAKE_MS {
            self.asleep = false;
            self.wake_curious_until = Some(now + Duration::from_millis(WAKE_LINE_MS));
            self.curious_armed = false;
            self.near_since = None;
            engine.local_say(self.personality.wake_line(), now, WAKE_LINE_MS);
        }

        if !self.asleep {
            if sig.cursor_near {
                let since = *self.near_since.get_or_insert(now);
                if self.curious_armed
                    && now.saturating_duration_since(since)
                        >= Duration::from_millis(CURIOSITY_DELAY_MS)
                {
                    self.curious_until =
                        Some(now + Duration::from_millis(self.personality.curiosity_ms()));
                    self.curious_armed = false;
                    engine.local_say(self.personality.curious_line(), now, WAKE_LINE_MS);
                }
            } else {
                // Leaving resets the hover trigger but must not cancel the wake-up moment.
                self.near_since = None;
                self.curious_armed = true;
                self.curious_until = None;
            }
            if sig.keys_last_2s >= TYPING_KEYS_IN_WINDOW {
                self.typing_until = Some(now + Duration::from_millis(TYPING_LINGER_MS));
            }
        }

        let (anim, until): (&'static str, Option<Instant>) = if self.asleep {
            ("sleep", None)
        } else if let Some(t) = self
            .wake_curious_until
            .filter(|t| *t > now)
            .or_else(|| self.curious_until.filter(|t| *t > now))
        {
            ("curious", Some(t))
        } else if let Some(t) = self.typing_until.filter(|t| *t > now) {
            ("work", Some(t))
        } else {
            ("idle", None)
        };
        engine.set_local(anim, until, now);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::anim::Engine;

    fn sig(now: Instant, idle_ms: u64, near: bool, keys: u32) -> Signals {
        Signals {
            now,
            idle_ms,
            cursor_near: near,
            keys_last_2s: keys,
        }
    }

    fn run(brain: &mut LocalBrain, engine: &mut Engine, s: Signals) {
        brain.update(&s, engine);
        engine.tick(s.now);
    }

    #[test]
    fn falls_asleep_after_idle_and_wakes_with_a_line() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::new();
        let mut engine = Engine::new(t0);
        run(&mut brain, &mut engine, sig(t0, 0, false, 0));
        assert_eq!(engine.displayed(), ("idle", "local"));

        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(90_001), 90_001, false, 0),
        );
        assert!(brain.asleep());
        assert_eq!(engine.displayed(), ("sleep", "local"));

        // Still asleep while idle_ms hovers above WAKE_MS.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(91_001), 2_000, false, 0),
        );
        assert!(brain.asleep());

        // Any input drops idle_ms below WAKE_MS: wake up, look curious and say hello.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(92_001), 200, false, 0),
        );
        assert!(!brain.asleep());
        assert_eq!(engine.displayed(), ("curious", "local"));
        assert_eq!(engine.visible_speech(), Some("Mmh? I'm up!"));
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(92_101), 300, false, 0),
        );
        assert_eq!(engine.visible_speech(), Some("Mmh? I'm up!"));
    }

    #[test]
    fn hover_makes_zoro_curious_once_until_cursor_leaves() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::new();
        let mut engine = Engine::new(t0);
        // Cursor arrives.
        run(&mut brain, &mut engine, sig(t0, 0, true, 0));
        assert_eq!(
            engine.displayed(),
            ("idle", "local"),
            "delay not elapsed yet"
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(200), 200, true, 0),
        );
        assert_eq!(engine.displayed(), ("idle", "local"));
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(400), 400, true, 0),
        );
        assert_eq!(engine.displayed(), ("curious", "local"));

        // Curious expires after 1600 ms but does not retrigger while hovering.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2001), 2001, true, 0),
        );
        assert_eq!(engine.displayed(), ("idle", "local"));
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2400), 2400, true, 0),
        );
        assert_eq!(
            engine.displayed(),
            ("idle", "local"),
            "must not loop curious while hovering"
        );

        // Leave and come back: curious again.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2500), 2500, false, 0),
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2600), 2600, true, 0),
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(3000), 3000, true, 0),
        );
        assert_eq!(engine.displayed(), ("curious", "local"));
    }

    #[test]
    fn fast_typing_shows_work_and_lingers() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::new();
        let mut engine = Engine::new(t0);
        run(&mut brain, &mut engine, sig(t0, 0, false, 3));
        assert_eq!(
            engine.displayed(),
            ("idle", "local"),
            "slow typing is ignored"
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(100), 100, false, 6),
        );
        assert_eq!(engine.displayed(), ("work", "local"));
        // Linger for TYPING_LINGER_MS after the last burst.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2400), 2400, false, 0),
        );
        assert_eq!(engine.displayed(), ("work", "local"));
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(2601), 2601, false, 0),
        );
        assert_eq!(engine.displayed(), ("idle", "local"));
    }

    #[test]
    fn calm_personality_sleeps_sooner_and_says_its_own_lines() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::with_personality(crate::personality::Personality::Calm);
        let mut engine = Engine::new(t0);
        run(&mut brain, &mut engine, sig(t0, 0, false, 0));
        assert_eq!(engine.displayed(), ("idle", "local"));

        // Calm sleeps after 60s, not the playful 90s default.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(61_000), 61_000, false, 0),
        );
        assert!(brain.asleep());

        // Waking says the calm line.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(62_000), 200, false, 0),
        );
        assert!(!brain.asleep());
        assert_eq!(engine.visible_speech(), Some("Ah... I'm awake."));
    }

    #[test]
    fn hovering_says_the_personality_curious_line() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::with_personality(crate::personality::Personality::Focused);
        let mut engine = Engine::new(t0);
        run(&mut brain, &mut engine, sig(t0, 0, true, 0));
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(400), 400, true, 0),
        );
        assert_eq!(engine.displayed(), ("curious", "local"));
        assert_eq!(engine.visible_speech(), Some("Hmm, interesting."));
    }

    #[test]
    fn agent_layer_beats_local_layer() {
        let t0 = Instant::now();
        let mut brain = LocalBrain::new();
        let mut engine = Engine::new(t0);
        engine.react(
            crate::anim::ReactInput {
                anim: "wait",
                speech: Some("Approve?".into()),
                duration_ms: Some(5_000),
                priority: 1,
            },
            t0,
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(50), 50, true, 10),
        );
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(500), 500, true, 10),
        );
        assert_eq!(engine.displayed(), ("wait", "agent"));
        assert_eq!(engine.base_animation(), "curious");
        // After the agent TTL the local layer shows through.
        run(
            &mut brain,
            &mut engine,
            sig(t0 + Duration::from_millis(5100), 5100, false, 0),
        );
        assert_eq!(engine.displayed(), ("idle", "local"));
    }
}
