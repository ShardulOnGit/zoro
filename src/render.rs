//! Software renderer for the pet window: sprite blit + pixel-font speech bubble.
//!
//! The canvas is `CANVAS_W x CANVAS_H` logical units; each unit is `k` physical
//! pixels (k = 4 at 100% DPI, scaling with the monitor DPI so pixels stay square
//! and crisp). Output is 32-bit BGRA, premultiplied, as `UpdateLayeredWindow`
//! expects with `AC_SRC_ALPHA`.

use crate::font;
use crate::sprites::{Frame, SIZE};

pub const CANVAS_W: i32 = 56;
pub const CANVAS_H: i32 = 54;
pub const SPRITE_X: i32 = 12;
pub const SPRITE_Y: i32 = 22;
/// Sprite pixels per unit at 100% DPI (32 px art -> 128 px on screen).
pub const BASE_PIXEL: i32 = 4;
/// Top of the bubble body (in canvas units) that the tail hangs down from.
pub const BUBBLE_BOTTOM: i32 = 23;
pub const TAIL_UNITS: i32 = 2;
pub const BUBBLE_MAX_LINES: usize = 3;
pub const BUBBLE_MAX_CHARS: usize = 16;
pub const BUBBLE_BORDER: i32 = 2;

pub const INK: [u8; 3] = [27, 27, 38];
pub const PAPER: [u8; 3] = [255, 250, 235];

/// Pixel scale for a given DPI: round(BASE_PIXEL * dpi / 96), clamped to 3..=16.
pub fn pixel_scale(dpi: u32) -> i32 {
    (((dpi as i32) * BASE_PIXEL + 48) / 96).clamp(3, 16)
}

/// A mutable view over the 32-bit BGRA frame buffer.
pub struct Canvas<'a> {
    pub buf: &'a mut [u8],
    pub w: i32,
    pub h: i32,
}

impl<'a> Canvas<'a> {
    pub fn new(buf: &'a mut [u8], w: i32, h: i32) -> Self {
        Canvas { buf, w, h }
    }

    #[inline]
    pub fn put_rgb(&mut self, x: i32, y: i32, c: [u8; 3]) {
        if x < 0 || y < 0 || x >= self.w || y >= self.h {
            return;
        }
        let i = ((y * self.w + x) * 4) as usize;
        self.buf[i] = c[2];
        self.buf[i + 1] = c[1];
        self.buf[i + 2] = c[0];
        self.buf[i + 3] = 255;
    }

    #[cfg(test)]
    #[inline]
    pub fn alpha_at(&self, x: i32, y: i32) -> u8 {
        if x < 0 || y < 0 || x >= self.w || y >= self.h {
            return 0;
        }
        self.buf[((y * self.w + x) * 4 + 3) as usize]
    }

    pub fn fill(&mut self, x: i32, y: i32, w: i32, h: i32, c: [u8; 3]) {
        if w <= 0 || h <= 0 {
            return;
        }
        let x0 = x.max(0);
        let y0 = y.max(0);
        let x1 = (x + w).min(self.w);
        let y1 = (y + h).min(self.h);
        for yy in y0..y1 {
            for xx in x0..x1 {
                self.put_rgb(xx, yy, c);
            }
        }
    }

    /// Filled rectangle with pixel-rounded corners.
    pub fn rounded(&mut self, x0: i32, y0: i32, w: i32, h: i32, r: i32, c: [u8; 3]) {
        if w <= 0 || h <= 0 {
            return;
        }
        let r = r.max(1).min(w / 2).min(h / 2);
        for yy in 0..h {
            for xx in 0..w {
                let cx = if xx < r {
                    r - 1 - xx
                } else if xx >= w - r {
                    xx - (w - r)
                } else {
                    -1
                };
                let cy = if yy < r {
                    r - 1 - yy
                } else if yy >= h - r {
                    yy - (h - r)
                } else {
                    -1
                };
                let inside = if cx < 0 || cy < 0 {
                    true
                } else {
                    let dx = 2 * cx + 1;
                    let dy = 2 * cy + 1;
                    dx * dx + dy * dy <= 4 * r * r
                };
                if inside {
                    self.put_rgb(x0 + xx, y0 + yy, c);
                }
            }
        }
    }
}

// ---------- speech text ----------

/// Uppercase, ASCII-fold and collapse whitespace for the pixel font.
pub fn normalize_text(text: &str) -> String {
    let mut out = String::new();
    let mut last_space = true;
    for ch in text.chars() {
        let mapped = match ch {
            '…' => '.',
            '—' | '–' => '-',
            '’' | '‘' => '\'',
            '“' | '”' => '"',
            '\n' | '\r' | '\t' => ' ',
            c if c.is_ascii() => c.to_ascii_uppercase(),
            _ => '?',
        };
        if mapped == ' ' {
            if !last_space && !out.is_empty() {
                out.push(' ');
                last_space = true;
            }
        } else {
            let c = if font::glyph_rows(mapped).is_some() {
                mapped
            } else {
                '?'
            };
            out.push(c);
            last_space = false;
        }
    }
    while out.ends_with(' ') {
        out.pop();
    }
    out
}

/// Word-wrap into at most `max_lines` lines of `max_chars` glyphs. When text
/// does not fit, the last line is shortened and ends with "...".
pub fn wrap_text(text: &str, max_chars: usize, max_lines: usize) -> Vec<String> {
    let norm = normalize_text(text);
    if norm.is_empty() || max_chars < 4 || max_lines == 0 {
        return Vec::new();
    }
    let mut lines: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut truncated = false;

    'words: for word in norm.split(' ') {
        // Hard-break words that are longer than one line.
        let mut chunks: Vec<String> = Vec::new();
        let mut rest: Vec<char> = word.chars().collect();
        while rest.len() > max_chars {
            chunks.push(rest[..max_chars].iter().collect());
            rest = rest[max_chars..].to_vec();
        }
        chunks.push(rest.into_iter().collect());

        for (ci, chunk) in chunks.iter().enumerate() {
            let len = chunk.chars().count();
            if cur.is_empty() {
                if lines.len() >= max_lines {
                    truncated = true;
                    break 'words;
                }
                cur = chunk.clone();
            } else if cur.chars().count() + 1 + len <= max_chars {
                cur.push(' ');
                cur.push_str(chunk);
            } else {
                lines.push(std::mem::take(&mut cur));
                if lines.len() >= max_lines {
                    truncated = true;
                    break 'words;
                }
                cur = chunk.clone();
            }
            // A chunk that filled the line exactly and has a continuation must break here.
            if len == max_chars && ci + 1 < chunks.len() {
                lines.push(std::mem::take(&mut cur));
                if lines.len() >= max_lines {
                    truncated = true;
                    break 'words;
                }
            }
        }
    }
    if !truncated && !cur.is_empty() {
        if lines.len() < max_lines {
            lines.push(cur);
        } else {
            truncated = true;
        }
    }
    if truncated {
        if let Some(last) = lines.last_mut() {
            let keep = max_chars.saturating_sub(3).max(1);
            let mut s: String = last.chars().take(keep).collect();
            while s.ends_with(' ') {
                s.pop();
            }
            s.push_str("...");
            *last = s;
        } else {
            lines.push("...".to_string());
        }
    }
    lines
}

// ---------- bubble layout & drawing ----------

#[derive(Clone, Debug)]
pub struct BubbleLayout {
    pub lines: Vec<String>,
    pub font: i32,
    pub pad: i32,
    pub line_height: i32,
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
    pub tail_h: i32,
}

pub fn layout_bubble(text: &str, k: i32) -> BubbleLayout {
    let f = (k / 2).max(2);
    let pad = 2 * k;
    let win_w = CANVAS_W * k;
    let margin = k;
    let max_box_w = win_w - 2 * margin;
    let max_text_w = max_box_w - 2 * pad;
    let advance = 6 * f;
    let max_chars = (((max_text_w + f) / advance).clamp(8, BUBBLE_MAX_CHARS as i32)) as usize;
    let lines = wrap_text(text, max_chars, BUBBLE_MAX_LINES);
    let line_height = 9 * f;
    let empty = BubbleLayout {
        lines: Vec::new(),
        font: f,
        pad,
        line_height,
        x: 0,
        y: 0,
        w: 0,
        h: 0,
        tail_h: TAIL_UNITS * k,
    };
    if lines.is_empty() {
        return empty;
    }
    let longest = lines.iter().map(|l| l.chars().count()).max().unwrap_or(1) as i32;
    let text_w = longest * advance - f;
    let text_h = lines.len() as i32 * 7 * f + (lines.len() as i32 - 1) * 2 * f;
    let w = (text_w + 2 * pad).min(max_box_w);
    let h = text_h + 2 * pad;
    let x = (win_w - w) / 2;
    let bottom = BUBBLE_BOTTOM * k;
    let y = (bottom - h).max(margin);
    BubbleLayout {
        lines,
        font: f,
        pad,
        line_height,
        x,
        y,
        w,
        h,
        tail_h: TAIL_UNITS * k,
    }
}

fn draw_tail(c: &mut Canvas, lay: &BubbleLayout, k: i32, color: [u8; 3], inset: i32) {
    let bottom = lay.y + lay.h - 1;
    let cx = lay.x + lay.w / 2;
    let th = lay.tail_h;
    let half0 = 3 * k - inset;
    let span = th - inset;
    for t in 0..span {
        let y = bottom + inset + t;
        let half = half0 * (span - t) / th;
        if half > 0 {
            c.fill(cx - half, y, half * 2, 1, color);
        }
    }
}

pub fn draw_bubble(c: &mut Canvas, text: &str, k: i32) {
    let lay = layout_bubble(text, k);
    if lay.lines.is_empty() {
        return;
    }
    let r = k.min(lay.h / 2).max(2);
    c.rounded(lay.x, lay.y, lay.w, lay.h, r, INK);
    draw_tail(c, &lay, k, INK, 0);
    let b = BUBBLE_BORDER;
    c.rounded(
        lay.x + b,
        lay.y + b,
        lay.w - 2 * b,
        lay.h - 2 * b,
        (r - b).max(1),
        PAPER,
    );
    draw_tail(c, &lay, k, PAPER, b);

    let f = lay.font;
    let text_area_w = lay.w - 2 * lay.pad;
    for (i, line) in lay.lines.iter().enumerate() {
        let line_w = line.chars().count() as i32 * 6 * f - f;
        let mut tx = lay.x + lay.pad + (text_area_w - line_w) / 2;
        let ty = lay.y + lay.pad + i as i32 * lay.line_height;
        for ch in line.chars() {
            if let Some(rows) = font::glyph_rows(ch) {
                for (ry, row) in rows.iter().enumerate() {
                    for (rx, b) in row.bytes().enumerate() {
                        if b == b'#' {
                            c.fill(tx + rx as i32 * f, ty + ry as i32 * f, f, f, INK);
                        }
                    }
                }
            }
            tx += 6 * f;
        }
    }
}

/// Render one complete window frame: pet sprite plus optional speech bubble.
pub fn render_pet(canvas: &mut Canvas, frame: &Frame, k: i32, bubble: Option<&str>) {
    canvas.buf.fill(0);
    let ox = SPRITE_X * k;
    let oy = SPRITE_Y * k;
    for sy in 0..SIZE {
        for sx in 0..SIZE {
            let p = frame.px[sy * SIZE + sx];
            if p[3] == 0 {
                continue;
            }
            let x = ox + sx as i32 * k;
            let y = oy + sy as i32 * k;
            canvas.fill(x, y, k, k, [p[0], p[1], p[2]]);
        }
    }
    if let Some(text) = bubble {
        if !normalize_text(text).is_empty() {
            draw_bubble(canvas, text, k);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sprites::{cat, Eye, Mouth};

    #[test]
    fn pixel_scale_rounds_with_dpi() {
        assert_eq!(pixel_scale(96), 4);
        assert_eq!(pixel_scale(120), 5);
        assert_eq!(pixel_scale(144), 6);
        assert_eq!(pixel_scale(168), 7);
        assert_eq!(pixel_scale(192), 8);
        assert_eq!(pixel_scale(10), 3);
        assert_eq!(pixel_scale(900), 16);
    }

    #[test]
    fn wrap_short_text_keeps_one_line() {
        assert_eq!(wrap_text("All done!", 16, 3), vec!["ALL DONE!"]);
        assert_eq!(wrap_text("  hello   world \n", 16, 3), vec!["HELLO WORLD"]);
        assert!(wrap_text("   ", 16, 3).is_empty());
    }

    #[test]
    fn wrap_breaks_words_and_truncates_with_ellipsis() {
        let lines = wrap_text("Approve deleting 12 files from the project folder?", 16, 3);
        assert_eq!(lines.len(), 3);
        for l in &lines {
            assert!(l.chars().count() <= 16, "line too long: {l}");
        }
        assert!(
            lines[2].ends_with("..."),
            "truncated last line should end with ellipsis: {:?}",
            lines
        );
    }

    #[test]
    fn wrap_hard_breaks_long_tokens() {
        // 40 chars fit exactly in 16 + 16 + 8: no truncation needed.
        let fits = "A".repeat(40);
        let lines = wrap_text(&fits, 16, 3);
        assert_eq!(lines, vec!["A".repeat(16), "A".repeat(16), "A".repeat(8)]);

        // 50 chars overflow the third line, so it is cut and marked with "...".
        let overflow = "A".repeat(50);
        let lines = wrap_text(&overflow, 16, 3);
        assert_eq!(lines.len(), 3);
        assert_eq!(lines[0].chars().count(), 16);
        assert_eq!(lines[1].chars().count(), 16);
        assert_eq!(lines[2].chars().count(), 16);
        assert!(lines[2].ends_with("..."));
    }

    #[test]
    fn wrap_maps_unicode_to_font_safe_ascii() {
        let lines = wrap_text("Café — “done”…", 16, 3);
        assert_eq!(lines, vec!["CAF? - \"DONE\"."]);
    }

    #[test]
    fn bubble_always_fits_inside_the_canvas() {
        let samples = [
            "Hi",
            "All done!",
            "Approve deleting 12 files from the project folder? This cannot be undone and will also clear the cache.",
            &"W".repeat(80),
            "x",
        ];
        for k in [3, 4, 5, 6, 7, 8, 10, 12, 16] {
            let win_w = CANVAS_W * k;
            for s in samples {
                let lay = layout_bubble(s, k);
                assert!(!lay.lines.is_empty());
                assert!(lay.x >= 0, "k={k} text={s:?} x={}", lay.x);
                assert!(
                    lay.x + lay.w <= win_w,
                    "k={k} text={s:?} right edge {}",
                    lay.x + lay.w
                );
                assert!(lay.y >= 0, "k={k} text={s:?} y={}", lay.y);
                assert!(
                    lay.y + lay.h + lay.tail_h <= SPRITE_Y * k + 4 * k,
                    "k={k} text={s:?} tail must end above the ears (tip={}, ears={})",
                    lay.y + lay.h + lay.tail_h,
                    SPRITE_Y * k + 4 * k
                );
                for line in &lay.lines {
                    let line_w = line.chars().count() as i32 * 6 * lay.font - lay.font;
                    assert!(
                        line_w <= lay.w - 2 * lay.pad,
                        "k={k} line {line:?} wider than inner box"
                    );
                }
            }
        }
    }

    #[test]
    fn rendered_sprite_is_crisp_and_transparent_outside() {
        let k = 4;
        let (w, h) = (CANVAS_W * k, CANVAS_H * k);
        let mut buf = vec![0u8; (w * h * 4) as usize];
        let frame = cat(Eye::Open, Mouth::Smile, 0, 0, false, 0);
        {
            let mut c = Canvas::new(&mut buf, w, h);
            render_pet(&mut c, &frame, k, None);
            assert_eq!(c.alpha_at(0, 0), 0, "window corner stays click-through");
            assert_eq!(c.alpha_at(w - 1, h - 1), 0);
            // Sprite occupies SPRITE_X*k..+128 and SPRITE_Y*k..+128.
            assert_eq!(
                c.alpha_at(SPRITE_X * k + 16 * k, SPRITE_Y * k + 12 * k),
                255,
                "face is opaque"
            );
            assert_eq!(
                c.alpha_at(SPRITE_X * k + 16 * k, SPRITE_Y * k + 2 * k),
                0,
                "above ears is clear"
            );
        }
        // 4x4 blocks are solid: every pixel in a block equals the top-left one.
        let px = |x: i32, y: i32| -> [u8; 4] {
            let i = ((y * w + x) * 4) as usize;
            [buf[i], buf[i + 1], buf[i + 2], buf[i + 3]]
        };
        let bx = SPRITE_X * k + 16 * k;
        let by = SPRITE_Y * k + 12 * k;
        for dy in 0..k {
            for dx in 0..k {
                assert_eq!(px(bx + dx, by + dy), px(bx, by));
            }
        }
    }

    #[test]
    fn bubble_pixels_appear_above_the_sprite() {
        let k = 4;
        let (w, h) = (CANVAS_W * k, CANVAS_H * k);
        let mut buf = vec![0u8; (w * h * 4) as usize];
        let frame = cat(Eye::Open, Mouth::Smile, 0, 0, false, 0);
        let mut c = Canvas::new(&mut buf, w, h);
        render_pet(&mut c, &frame, k, Some("Hi"));
        let lay = layout_bubble("Hi", k);
        let mut paper = 0;
        for y in lay.y..lay.y + lay.h {
            for x in lay.x..lay.x + lay.w {
                let i = ((y * w + x) * 4) as usize;
                if c.buf[i] == PAPER[2]
                    && c.buf[i + 1] == PAPER[1]
                    && c.buf[i + 2] == PAPER[0]
                    && c.buf[i + 3] == 255
                {
                    paper += 1;
                }
            }
        }
        assert!(
            paper > 100,
            "bubble body should be filled with paper colour, got {paper}"
        );
        assert_eq!(c.alpha_at(0, 0), 0);
    }
}
