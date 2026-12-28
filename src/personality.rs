//! Pet personality: chooses Zoro's local lines and reaction timings.
//!
//! Selected with the `ZORO_PERSONALITY` env var (`playful`, `calm` or
//! `focused`; unknown values fall back to `playful`). The personality only
//! shapes the built-in local layer - API-driven reactions from the brain are
//! shown exactly as requested.

/// The three shipped personalities.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Personality {
    /// Bubbly: sleeps late, gets curious fast, chatty lines.
    Playful,
    /// Relaxed: sleeps sooner, stays curious longer, soft lines.
    Calm,
    /// Business-like: sleeps latest, quick curiosity, terse lines.
    Focused,
}

impl Personality {
    /// Read `ZORO_PERSONALITY`; defaults to [`Personality::Playful`].
    pub fn from_env() -> Self {
        Self::parse(&std::env::var("ZORO_PERSONALITY").unwrap_or_default())
    }

    /// Case-insensitive parse; anything unknown (including empty) is Playful.
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "calm" => Personality::Calm,
            "focused" => Personality::Focused,
            _ => Personality::Playful,
        }
    }

    /// Lowercase name used in logs, health output and tests.
    pub fn name(&self) -> &'static str {
        match self {
            Personality::Playful => "playful",
            Personality::Calm => "calm",
            Personality::Focused => "focused",
        }
    }

    /// The line Zoro says while waking up from the sleep reaction.
    pub fn wake_line(&self) -> &'static str {
        match self {
            Personality::Playful => "Mmh? I'm up!",
            Personality::Calm => "Ah... I'm awake.",
            Personality::Focused => "Back to work.",
        }
    }

    /// The line Zoro says when the cursor hovers and triggers curiosity.
    pub fn curious_line(&self) -> &'static str {
        match self {
            Personality::Playful => "Ooh, what's that?",
            Personality::Calm => "Hello there.",
            Personality::Focused => "Hmm, interesting.",
        }
    }

    /// Idle time (ms) before Zoro falls asleep.
    pub fn sleep_after_ms(&self) -> u64 {
        match self {
            Personality::Playful => 90_000,
            Personality::Calm => 60_000,
            Personality::Focused => 120_000,
        }
    }

    /// How long the curious reaction lasts (ms).
    pub fn curiosity_ms(&self) -> u64 {
        match self {
            Personality::Playful => 1_600,
            Personality::Calm => 2_400,
            Personality::Focused => 1_100,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_is_case_insensitive_and_defaults_to_playful() {
        assert_eq!(Personality::parse("calm"), Personality::Calm);
        assert_eq!(Personality::parse("  FOCUSED "), Personality::Focused);
        assert_eq!(Personality::parse("playful"), Personality::Playful);
        assert_eq!(Personality::parse(""), Personality::Playful);
        assert_eq!(Personality::parse("grumpy-cat"), Personality::Playful);
    }

    #[test]
    fn each_personality_has_distinct_lines_and_timings() {
        let all = [
            Personality::Playful,
            Personality::Calm,
            Personality::Focused,
        ];
        let wakes: Vec<&str> = all.iter().map(|p| p.wake_line()).collect();
        let curi: Vec<&str> = all.iter().map(|p| p.curious_line()).collect();
        for list in [&wakes, &curi] {
            let mut sorted = list.clone();
            sorted.sort();
            sorted.dedup();
            assert_eq!(sorted.len(), 3, "lines must differ per personality");
        }
        assert_eq!(
            all.iter().map(|p| p.sleep_after_ms()).collect::<Vec<_>>(),
            vec![90_000, 60_000, 120_000]
        );
        assert_eq!(
            all.iter().map(|p| p.curiosity_ms()).collect::<Vec<_>>(),
            vec![1_600, 2_400, 1_100]
        );
    }

    #[test]
    fn names_match_the_parse_tokens() {
        for token in ["playful", "calm", "focused"] {
            assert_eq!(Personality::parse(token).name(), token);
        }
    }
}
