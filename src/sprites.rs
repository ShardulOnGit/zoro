//! Procedural 32x32 pixel-art frames for Zoro the cat.
//!
//! Every frame is generated in code (no image assets), so the companion ships
//! as a single small executable and the art can be tweaked from one file.

use std::collections::HashMap;

pub const SIZE: usize = 32;
pub const CANVAS_PIXELS: usize = SIZE * SIZE;

/// Transparent RGBA pixel.
pub const CLEAR: [u8; 4] = [0, 0, 0, 0];

/// Turn a palette character into an RGBA colour.
pub fn pal(c: char) -> [u8; 4] {
    match c {
        '#' | 'k' => [27, 27, 38, 255], // outline / ink
        'o' => [244, 162, 89, 255],     // orange fur
        'd' => [214, 126, 58, 255],     // shaded fur
        'w' => [255, 240, 210, 255],    // cream
        'p' => [242, 141, 165, 255],    // pink
        'W' => [255, 255, 255, 255],    // white
        'e' => [92, 200, 130, 255],     // green
        'y' => [255, 216, 102, 255],    // yellow
        'r' => [232, 93, 74, 255],      // red
        'b' => [111, 168, 255, 255],    // blue
        's' => [138, 143, 152, 255],    // grey
        _ => CLEAR,
    }
}

/// One 32x32 RGBA frame.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Frame {
    pub px: Vec<[u8; 4]>,
}

impl Default for Frame {
    fn default() -> Self {
        Self::new()
    }
}

impl Frame {
    pub fn new() -> Self {
        Frame {
            px: vec![CLEAR; CANVAS_PIXELS],
        }
    }

    #[inline]
    fn index(x: i32, y: i32) -> Option<usize> {
        if (0..SIZE as i32).contains(&x) && (0..SIZE as i32).contains(&y) {
            Some((y as usize) * SIZE + x as usize)
        } else {
            None
        }
    }

    pub fn put(&mut self, x: i32, y: i32, c: char) {
        if let Some(i) = Self::index(x, y) {
            self.px[i] = pal(c);
        }
    }

    pub fn rect(&mut self, x0: i32, y0: i32, w: i32, h: i32, c: char) {
        for y in y0..y0 + h {
            for x in x0..x0 + w {
                self.put(x, y, c);
            }
        }
    }

    /// Stamp a small glyph map, adding a 1px dark outline around non-`#` pixels.
    pub fn stamp_outlined(&mut self, glyphs: &[&str], x0: i32, y0: i32) {
        let mut cells: HashMap<(i32, i32), char> = HashMap::new();
        for (dy, row) in glyphs.iter().enumerate() {
            for (dx, c) in row.chars().enumerate() {
                if c != '.' && c != ' ' {
                    cells.insert((x0 + dx as i32, y0 + dy as i32), c);
                }
            }
        }
        let mut outline: Vec<(i32, i32)> = Vec::new();
        for (&(x, y), &c) in cells.iter() {
            if c == '#' {
                continue;
            }
            for (nx, ny) in [(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)] {
                if !cells.contains_key(&(nx, ny))
                    && (0..SIZE as i32).contains(&nx)
                    && (0..SIZE as i32).contains(&ny)
                {
                    outline.push((nx, ny));
                }
            }
        }
        for (x, y) in outline {
            cells.entry((x, y)).or_insert('#');
        }
        for ((x, y), c) in cells {
            self.put(x, y, c);
        }
    }

    /// Shift the whole frame vertically, dropping pixels that fall off the canvas.
    pub fn shift_y(&self, dy: i32) -> Frame {
        let mut out = Frame::new();
        for y in 0..SIZE as i32 {
            let ny = y + dy;
            if !(0..SIZE as i32).contains(&ny) {
                continue;
            }
            for x in 0..SIZE as i32 {
                out.px[(ny as usize) * SIZE + x as usize] =
                    self.px[(y as usize) * SIZE + x as usize];
            }
        }
        out
    }

    /// True when this pixel is visible.
    #[cfg(test)]
    pub fn opaque(&self, x: usize, y: usize) -> bool {
        x < SIZE && y < SIZE && self.px[y * SIZE + x][3] != 0
    }
}

/// The sitting cat base silhouette (no face; face features are overlaid).
pub const BASE: [&str; SIZE] = [
    "................................",
    "................................",
    "................................",
    "................................",
    "..........#...........#.........",
    ".........#o#.........#o#........",
    "........#opo#.......#opo#.......",
    "........#opo#.......#opo#.......",
    ".......##oooo#######oooo##......",
    "......#ooooooooooooooooooo#.....",
    ".....#ooooooooooooooooooooo#....",
    ".....#ooooooooooooooooooooo#....",
    ".....#ooooooooooooooooooooo#....",
    ".....#ooooooooooooooooooooo#....",
    ".....#ooooooooooooooooooooo#....",
    ".....#ooooooowwwwwwwwwwoooo#....",
    "......#ooooowwwwwwwwwwwwooo#....",
    ".......#ooowwwwwwwwwwwwwwo#.....",
    "........#ooowwwwwwwwwwwwoo#.....",
    ".......##oooowwwwwwwwwwooo##....",
    "......#ooooooowwwwwwwoooooo#....",
    "......#oooooooooooooooooooo#....",
    "......#oooooooooooooooooooo#....",
    "......#oooooooooooooooooooo#....",
    "......#dooooooooooooooooooo#....",
    "......#dooooooooooooooooooo#....",
    "......#ddooooooooooooooooo#.....",
    "......#ddoooowwooooowwoood#.....",
    "......#ddddoowwoooowwoooodd#....",
    "......##dddd##wwww##dddddd##....",
    ".......####################.....",
    "................................",
];

// ---------- prop glyphs (fill chars are auto-outlined) ----------
const HEART: [&str; 4] = [".r.r.", "rrrrr", ".rrr.", "..r.."];
const Z_BIG: [&str; 6] = ["yyyyy", "...yy", "..yy.", ".yy..", "yy...", "yyyyy"];
const Z_SMALL: [&str; 5] = ["yyy", "..y", ".y.", "y..", "yyy"];
const QMARK: [&str; 7] = [
    ".yyy.", "y...y", "....y", "...y.", "..y..", ".....", "..y..",
];
const BANG: [&str; 6] = ["y", "y", "y", "y", ".", "y"];
const SPARKLE: [&str; 3] = [".y.", "yyy", ".y."];
const SPARKLE_BIG: [&str; 5] = ["..y..", "..y..", "yy.yy", "..y..", "..y.."];
const SWEAT: [&str; 5] = [".b.", ".b.", "bbb", "bbb", ".b."];
const DUST: [&str; 2] = [".s.", "sss"];

/// Add Zoro's upright tail on the right-hand side of the body.
fn add_tail(f: &mut Frame) {
    f.put(29, 16, '#');
    f.put(30, 16, '#');
    f.put(28, 17, '#');
    f.put(29, 17, 'o');
    f.put(30, 17, 'o');
    f.put(31, 17, '#');
    for y in 18..29 {
        f.put(28, y, '#');
        f.put(29, y, 'o');
        f.put(30, y, if y < 24 { 'o' } else { 'd' });
        f.put(31, y, '#');
    }
    for x in 28..32 {
        f.put(x, 29, '#');
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Eye {
    Open,
    Closed,
    Happy,
    Sparkle,
    Half,
    Worried,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mouth {
    Smile,
    Open,
    Small,
    Flat,
    O,
}

fn eyes(f: &mut Frame, kind: Eye, dx: i32, dy: i32) {
    for ax in [10, 19] {
        let x = ax + dx;
        let y = 11 + dy;
        match kind {
            Eye::Open => {
                f.rect(x, y, 3, 4, 'k');
                f.put(x, y, 'W');
            }
            Eye::Closed => {
                f.rect(x, y + 2, 3, 1, 'k');
                f.put(x - 1, y + 2, 'k');
                f.put(x + 3, y + 2, 'k');
            }
            Eye::Happy => {
                f.put(x, y + 2, 'k');
                f.put(x + 2, y + 2, 'k');
                f.put(x + 1, y + 1, 'k');
            }
            Eye::Sparkle => {
                f.rect(x, y, 3, 4, 'k');
                f.put(x, y, 'W');
                f.put(x + 2, y + 2, 'W');
            }
            Eye::Half => {
                f.rect(x, y + 1, 3, 3, 'k');
                f.put(x, y + 1, 'W');
            }
            Eye::Worried => {
                f.rect(x, y + 1, 3, 3, 'k');
                f.put(x, y + 1, 'W');
                f.put(x - 1, y, 'k');
                f.put(x + 3, y, 'k');
            }
        }
    }
}

fn mouth(f: &mut Frame, kind: Mouth, dy: i32) {
    let y = 16 + dy;
    match kind {
        Mouth::Smile => {
            f.put(15, y, 'k');
            f.put(16, y, 'k');
            f.put(14, y + 1, 'k');
            f.put(17, y + 1, 'k');
        }
        Mouth::Open => {
            f.rect(14, y, 4, 2, 'k');
            f.rect(15, y + 1, 2, 1, 'p');
        }
        Mouth::Small => {
            f.put(15, y, 'k');
            f.put(16, y, 'k');
        }
        Mouth::Flat => f.rect(14, y, 4, 1, 'k'),
        Mouth::O => f.rect(15, y, 2, 2, 'k'),
    }
}

fn blush(f: &mut Frame, dy: i32) {
    f.rect(8, 15 + dy, 2, 1, 'p');
    f.rect(22, 15 + dy, 2, 1, 'p');
}

/// Compose one cat frame from base + face + optional bob.
pub fn cat(eye: Eye, mouth_kind: Mouth, dx: i32, dy: i32, blush_on: bool, body_dy: i32) -> Frame {
    let mut f = Frame::new();
    for (y, row) in BASE.iter().enumerate() {
        for (x, c) in row.chars().enumerate() {
            if c != '.' {
                f.put(x as i32, y as i32, c);
            }
        }
    }
    add_tail(&mut f);
    eyes(&mut f, eye, dx, dy);
    f.rect(15, 15, 2, 1, 'p'); // nose
    mouth(&mut f, mouth_kind, dy);
    if blush_on {
        blush(&mut f, dy);
    }
    if body_dy != 0 {
        f.shift_y(body_dy)
    } else {
        f
    }
}

/// An animation: a named sequence of frames with per-frame durations.
pub struct AnimDef {
    pub name: &'static str,
    pub frames: Vec<(Frame, u16)>,
}

/// Every public animation name, in display order.
pub const ANIMATION_NAMES: [&str; 12] = [
    "idle",
    "curious",
    "happy",
    "talk",
    "listen",
    "think",
    "work",
    "wait",
    "celebrate",
    "oops",
    "sleep",
    "walk",
];

fn frames(raw: Vec<Frame>, durations: &[u16]) -> Vec<(Frame, u16)> {
    raw.into_iter().zip(durations.iter().copied()).collect()
}

fn build_frames(name: &str) -> (Vec<Frame>, &'static [u16]) {
    match name {
        "idle" => (
            vec![
                cat(Eye::Open, Mouth::Smile, 0, 0, false, 0),
                cat(Eye::Open, Mouth::Smile, 0, 0, false, 1),
                cat(Eye::Closed, Mouth::Smile, 0, 0, false, 0),
                cat(Eye::Open, Mouth::Smile, 0, 0, false, 0),
            ],
            &[600, 300, 120, 450],
        ),
        "curious" => {
            let mut f = vec![
                cat(Eye::Open, Mouth::Smile, -1, 0, false, 0),
                cat(Eye::Open, Mouth::Smile, 1, 0, false, 0),
                cat(Eye::Open, Mouth::Smile, 0, -1, false, 0),
                cat(Eye::Open, Mouth::Smile, -1, 0, false, 0),
            ];
            f[0].stamp_outlined(&SPARKLE, 3, 6);
            f[1].stamp_outlined(&SPARKLE, 26, 5);
            (f, &[260, 260, 260, 260])
        }
        "happy" => {
            let specs = [(0, 2, 16), (-1, 2, 13), (0, 2, 10), (-1, 3, 7)];
            let mut f = Vec::with_capacity(4);
            for (dy, hx, hy) in specs {
                let mut img = cat(Eye::Happy, Mouth::Open, 0, 0, true, dy);
                img.stamp_outlined(&HEART, hx, hy);
                let right_y = if hy > 8 { hy - 6 } else { 22 };
                img.stamp_outlined(&HEART, 25, right_y);
                f.push(img);
            }
            (f, &[150, 150, 150, 150])
        }
        "talk" => (
            vec![
                cat(Eye::Open, Mouth::Open, 0, 0, true, 0),
                cat(Eye::Open, Mouth::Small, 0, 0, true, 0),
                cat(Eye::Open, Mouth::Open, 0, 0, true, 1),
                cat(Eye::Open, Mouth::Small, 0, 0, true, 0),
            ],
            &[120, 120, 120, 120],
        ),
        "listen" => {
            let arc1 = [
                (3, 10),
                (2, 11),
                (1, 12),
                (1, 13),
                (1, 14),
                (1, 15),
                (2, 16),
                (3, 17),
            ];
            let arc2 = [
                (5, 8),
                (4, 9),
                (3, 10),
                (2, 11),
                (1, 12),
                (1, 13),
                (1, 14),
                (1, 15),
                (2, 16),
                (3, 17),
                (4, 18),
                (5, 19),
            ];
            let mut f = Vec::with_capacity(4);
            for i in 0..4 {
                let mut img = cat(Eye::Sparkle, Mouth::Small, 0, 0, false, 0);
                let arc: &[(i32, i32)] = if i == 0 || i == 2 { &arc1 } else { &arc2 };
                for &(x, y) in arc {
                    img.put(x, y, 'b');
                }
                f.push(img);
            }
            (f, &[170, 170, 170, 170])
        }
        "think" => {
            let mut f = Vec::with_capacity(4);
            for i in 0..4 {
                let mut img = cat(Eye::Open, Mouth::Small, 0, -1, false, 0);
                img.stamp_outlined(&["WW", "WW"], 22 + i, 2);
                img.stamp_outlined(&["W"], 19 - i, 6);
                f.push(img);
            }
            (f, &[260, 260, 260, 260])
        }
        "work" => {
            let mut f = Vec::with_capacity(4);
            for hy in [0, -2, 0, 2] {
                let mut img = cat(Eye::Half, Mouth::Flat, 0, 0, false, 0);
                let (x, y) = (25, 17 + hy);
                img.rect(x, y, 6, 3, 's');
                img.rect(x, y, 6, 1, 'W');
                img.put(x, y, '#');
                img.rect(x + 2, y + 3, 2, 6, 'd');
                img.put(x + 2, y + 8, '#');
                img.put(x + 3, y + 8, '#');
                if hy == 2 {
                    img.put(24, y + 1, 'y');
                    img.put(23, y - 1, 'y');
                }
                f.push(img);
            }
            (f, &[150, 150, 150, 150])
        }
        "wait" => {
            let mut f = Vec::with_capacity(4);
            for qy in [3, 2, 3, 4] {
                let mut img = cat(Eye::Open, Mouth::Small, 1, -1, false, 0);
                img.stamp_outlined(&QMARK, 25, qy);
                f.push(img);
            }
            (f, &[320, 320, 320, 320])
        }
        "celebrate" => {
            let confetti: [[(i32, i32, char); 6]; 4] = [
                [
                    (2, 8, 'y'),
                    (5, 3, 'b'),
                    (26, 8, 'r'),
                    (29, 2, 'y'),
                    (12, 1, 'b'),
                    (18, 2, 'e'),
                ],
                [
                    (3, 9, 'r'),
                    (6, 4, 'y'),
                    (25, 9, 'y'),
                    (28, 3, 'b'),
                    (13, 2, 'e'),
                    (19, 1, 'r'),
                ],
                [
                    (2, 10, 'b'),
                    (5, 5, 'r'),
                    (26, 10, 'e'),
                    (29, 4, 'y'),
                    (12, 2, 'y'),
                    (18, 3, 'b'),
                ],
                [
                    (3, 11, 'e'),
                    (6, 6, 'b'),
                    (25, 11, 'b'),
                    (28, 5, 'r'),
                    (13, 3, 'r'),
                    (19, 2, 'y'),
                ],
            ];
            let mut f = Vec::with_capacity(4);
            for (i, row) in confetti.iter().enumerate() {
                let mut img = cat(
                    Eye::Sparkle,
                    Mouth::Open,
                    0,
                    0,
                    true,
                    if i % 2 == 1 { -1 } else { 0 },
                );
                for &(x, y, c) in row {
                    img.rect(x, y, 2, 2, c);
                }
                if i % 2 == 0 {
                    img.stamp_outlined(&SPARKLE_BIG, 2, 14);
                }
                f.push(img);
            }
            (f, &[140, 140, 140, 140])
        }
        "oops" => {
            let mut f = Vec::with_capacity(3);
            for (i, sy) in [7, 9, 11].into_iter().enumerate() {
                let mut img = cat(Eye::Worried, Mouth::O, 0, 0, false, 0);
                img.stamp_outlined(&SWEAT, 23, sy);
                if i == 1 {
                    img.stamp_outlined(&BANG, 3, 5);
                }
                f.push(img);
            }
            (f, &[280, 280, 280])
        }
        "sleep" => {
            let mut f = Vec::with_capacity(4);
            for i in 0..4i32 {
                let mut img = cat(Eye::Closed, Mouth::Small, 0, 0, false, 1);
                img.stamp_outlined(&Z_SMALL, 24, 10 - i * 2);
                if i >= 1 {
                    img.stamp_outlined(&Z_BIG, 26, 3 - i.min(2));
                }
                f.push(img);
            }
            (f, &[600, 600, 600, 600])
        }
        "walk" => {
            let mut f = Vec::with_capacity(4);
            for (i, dy) in [0, -1, 0, -1].into_iter().enumerate() {
                let dx = if i < 2 { -1 } else { 1 };
                let mut img = cat(Eye::Open, Mouth::Smile, dx, 0, false, dy);
                if i == 1 {
                    img.stamp_outlined(&DUST, 3, 28);
                }
                if i == 3 {
                    img.stamp_outlined(&DUST, 26, 28);
                }
                f.push(img);
            }
            (f, &[140, 140, 140, 140])
        }
        other => panic!("unknown animation definition: {other}"),
    }
}

/// Build the full animation registry (frames are generated on demand and cached by callers).
pub fn build_animations() -> Vec<AnimDef> {
    ANIMATION_NAMES
        .iter()
        .map(|&name| {
            let (raw, durations) = build_frames(name);
            AnimDef {
                name,
                frames: frames(raw, durations),
            }
        })
        .collect()
}

/// Dump every frame as raw RGBA rows (8 frames per row) for visual inspection.
pub fn dump_sheet() -> (usize, usize, Vec<u8>) {
    let anims = build_animations();
    let all: Vec<&Frame> = anims
        .iter()
        .flat_map(|a| a.frames.iter().map(|(f, _)| f))
        .collect();
    let cols = 8usize;
    let rows = all.len().div_ceil(cols);
    let (w, h) = (cols * SIZE, rows * SIZE);
    let mut out = vec![0u8; w * h * 4];
    for (i, frame) in all.iter().enumerate() {
        let ox = (i % cols) * SIZE;
        let oy = (i / cols) * SIZE;
        for y in 0..SIZE {
            for x in 0..SIZE {
                let p = frame.px[y * SIZE + x];
                let di = ((oy + y) * w + ox + x) * 4;
                out[di..di + 4].copy_from_slice(&p);
            }
        }
    }
    (w, h, out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_animation_builds_with_matching_durations() {
        let anims = build_animations();
        assert_eq!(anims.len(), ANIMATION_NAMES.len());
        for a in &anims {
            assert!(!a.frames.is_empty(), "{} has no frames", a.name);
            assert!(a.frames.len() >= 2, "{} should animate", a.name);
            for (f, ms) in &a.frames {
                assert_eq!(f.px.len(), CANVAS_PIXELS);
                assert!(*ms >= 50, "{} frame duration too short", a.name);
            }
        }
    }

    #[test]
    fn frames_contain_visible_pixels_and_are_not_identical() {
        let anims = build_animations();
        for a in &anims {
            for (f, _) in &a.frames {
                let visible = f.px.iter().filter(|p| p[3] != 0).count();
                assert!(
                    visible > 200,
                    "{} frame has only {visible} visible pixels",
                    a.name
                );
            }
            let first = &a.frames[0].0;
            assert!(
                a.frames.iter().any(|(f, _)| f != first),
                "{} never changes frame",
                a.name
            );
        }
    }

    #[test]
    fn base_grid_is_32_by_32() {
        assert_eq!(BASE.len(), SIZE);
        for (i, row) in BASE.iter().enumerate() {
            assert_eq!(row.chars().count(), SIZE, "row {i}");
        }
    }

    #[test]
    fn opaque_matches_alpha() {
        let f = cat(Eye::Open, Mouth::Smile, 0, 0, false, 0);
        assert!(f.opaque(15, 10));
        assert!(!f.opaque(0, 0));
    }
}
