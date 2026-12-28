//! Layered-window surface: a 32-bit top-down DIB + `UpdateLayeredWindow`.

use crate::render::{CANVAS_H, CANVAS_W};
use std::ffi::c_void;
use std::mem::size_of;
use std::ptr::{null, null_mut};
use windows_sys::Win32::Foundation::{HWND, POINT, SIZE};
use windows_sys::Win32::Graphics::Gdi::{
    CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, ReleaseDC, SelectObject,
    BITMAPINFO, BITMAPINFOHEADER, BI_RGB, BLENDFUNCTION, DIB_RGB_COLORS, HBITMAP, HDC, HGDIOBJ,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{UpdateLayeredWindow, ULW_ALPHA};

/// A memory DC with a top-down 32-bit BGRA DIB of the window's size.
pub struct Gfx {
    /// Physical screen pixels per canvas unit (4 at 96 DPI).
    pub k: i32,
    pub w: i32,
    pub h: i32,
    screen_dc: HDC,
    mem_dc: HDC,
    dib: HBITMAP,
    old: HGDIOBJ,
    bits: *mut u8,
}

impl Gfx {
    pub fn new(k: i32) -> Option<Self> {
        let k = k.max(2);
        unsafe {
            let screen_dc = GetDC(null_mut());
            if screen_dc.is_null() {
                return None;
            }
            let mem_dc = CreateCompatibleDC(screen_dc);
            if mem_dc.is_null() {
                ReleaseDC(null_mut(), screen_dc);
                return None;
            }
            let mut gfx = Gfx {
                k,
                w: CANVAS_W * k,
                h: CANVAS_H * k,
                screen_dc,
                mem_dc,
                dib: null_mut(),
                old: null_mut(),
                bits: null_mut(),
            };
            if !gfx.create_dib() {
                return None;
            }
            Some(gfx)
        }
    }

    fn create_dib(&mut self) -> bool {
        unsafe {
            let mut bmi = BITMAPINFO::default();
            bmi.bmiHeader = BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: self.w,
                biHeight: -self.h, // top-down
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                biSizeImage: 0,
                biXPelsPerMeter: 0,
                biYPelsPerMeter: 0,
                biClrUsed: 0,
                biClrImportant: 0,
            };
            let mut bits: *mut c_void = null_mut();
            let dib = CreateDIBSection(self.mem_dc, &bmi, DIB_RGB_COLORS, &mut bits, null_mut(), 0);
            if dib.is_null() || bits.is_null() {
                return false;
            }
            let old = SelectObject(self.mem_dc, dib as HGDIOBJ);
            self.dib = dib;
            self.old = old;
            self.bits = bits as *mut u8;
            true
        }
    }

    fn release_dib(&mut self) {
        unsafe {
            if !self.dib.is_null() {
                if !self.old.is_null() {
                    SelectObject(self.mem_dc, self.old);
                }
                DeleteObject(self.dib as HGDIOBJ);
            }
        }
        self.dib = null_mut();
        self.old = null_mut();
        self.bits = null_mut();
    }

    /// Change the pixel scale (DPI change), recreating the backing surface.
    pub fn resize(&mut self, k: i32) {
        let k = k.clamp(2, 16);
        if k == self.k {
            return;
        }
        self.release_dib();
        self.k = k;
        self.w = CANVAS_W * k;
        self.h = CANVAS_H * k;
        let _ = self.create_dib();
    }

    pub fn buf(&mut self) -> &mut [u8] {
        unsafe { std::slice::from_raw_parts_mut(self.bits, (self.w * self.h * 4) as usize) }
    }

    /// Alpha of the last rendered frame at a window pixel (used for hit-testing).
    pub fn alpha_at(&self, x: i32, y: i32) -> u8 {
        if self.bits.is_null() || x < 0 || y < 0 || x >= self.w || y >= self.h {
            return 0;
        }
        unsafe { *self.bits.add(((y * self.w + x) * 4 + 3) as usize) }
    }

    /// Push the DIB to the layered window with per-pixel alpha.
    pub fn present(&self, hwnd: HWND) -> bool {
        if self.bits.is_null() {
            return false;
        }
        unsafe {
            let size = SIZE {
                cx: self.w,
                cy: self.h,
            };
            let src = POINT { x: 0, y: 0 };
            let blend = BLENDFUNCTION {
                BlendOp: 0, // AC_SRC_OVER
                BlendFlags: 0,
                SourceConstantAlpha: 255,
                AlphaFormat: 1, // AC_SRC_ALPHA
            };
            UpdateLayeredWindow(
                hwnd,
                self.screen_dc,
                null(),
                &size,
                self.mem_dc,
                &src,
                0,
                &blend,
                ULW_ALPHA,
            ) != 0
        }
    }
}

impl Drop for Gfx {
    fn drop(&mut self) {
        unsafe {
            self.release_dib();
            if !self.mem_dc.is_null() {
                DeleteDC(self.mem_dc);
            }
            if !self.screen_dc.is_null() {
                ReleaseDC(null_mut(), self.screen_dc);
            }
        }
    }
}
