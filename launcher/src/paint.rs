//! Small drawing layer for the native launcher. Use GDI+ for antialiased
//! geometry, and GDI for ClearType text and the existing native edit control.
use super::*;
use windows_sys::Win32::Graphics::GdiPlus as gd;

pub(super) struct Runtime(usize);
impl Runtime {
    pub(super) unsafe fn start() -> Option<Self> {
        let mut token = 0;
        let options = gd::GdiplusStartupInput {
            GdiplusVersion: 1,
            ..Default::default()
        };
        (gd::GdiplusStartup(&mut token, &options, null_mut()) == 0).then(|| Self(token))
    }
}
impl Drop for Runtime {
    fn drop(&mut self) {
        unsafe { gd::GdiplusShutdown(self.0) }
    }
}

pub(super) struct Canvas {
    dc: HDC,
    graphics: *mut gd::GpGraphics,
    dpi: i32,
}

impl Canvas {
    pub(super) unsafe fn new(dc: HDC, dpi: i32) -> Self {
        let mut graphics = null_mut();
        gd::GdipCreateFromHDC(dc, &mut graphics);
        gd::GdipSetSmoothingMode(graphics, gd::SmoothingModeAntiAlias);
        gd::GdipSetPixelOffsetMode(graphics, gd::PixelOffsetModeHalf);
        Self { dc, graphics, dpi }
    }
    fn px(&self, n: i32) -> i32 {
        (n * self.dpi + 48) / 96
    }
    pub(super) unsafe fn fill(&self, rect: RECT, color: u32) {
        let old = SetDCBrushColor(self.dc, rgb(color));
        FillRect(self.dc, &rect, GetStockObject(DC_BRUSH));
        SetDCBrushColor(self.dc, old);
    }
    pub(super) unsafe fn panel(&self, r: RECT, radius: i32, color: u32) {
        self.gradient(r, radius, color, color);
    }
    pub(super) unsafe fn gradient(&self, r: RECT, radius: i32, start: u32, end: u32) {
        let mut path = null_mut();
        let (x, y, w, h) = (r.left, r.top, r.right - r.left, r.bottom - r.top);
        let d = self.px(2 * radius).min(w).min(h);
        if d <= 0 || gd::GdipCreatePath(gd::FillModeWinding, &mut path) != 0 {
            return;
        }
        for (dx, dy, a) in [
            (0, 0, 180.),
            (w - d, 0, 270.),
            (w - d, h - d, 0.),
            (0, h - d, 90.),
        ] {
            gd::GdipAddPathArcI(path, x + dx, y + dy, d, d, a, 90.);
        }
        gd::GdipClosePathFigure(path);
        let brush = if start == end {
            let mut b = null_mut();
            gd::GdipCreateSolidFill(0xff000000 | start, &mut b);
            b.cast()
        } else {
            let mut b = null_mut();
            gd::GdipCreateLineBrushI(
                &gd::Point { X: x, Y: y },
                &gd::Point { X: x, Y: y + h },
                0xff000000 | start,
                0xff000000 | end,
                gd::WrapModeTileFlipXY,
                &mut b,
            );
            b.cast()
        };
        gd::GdipFillPath(self.graphics, brush, path);
        gd::GdipDeleteBrush(brush);
        gd::GdipDeletePath(path);
    }

    pub(super) unsafe fn chart(&self, r: RECT, samples: &[u32], color: u32) {
        let max = (*samples.iter().max().unwrap_or(&0)).max(1) as f32;
        let mut points: Vec<gd::PointF> = samples
            .iter()
            .enumerate()
            .map(|(i, value)| gd::PointF {
                X: r.left as f32
                    + (r.right - r.left) as f32 * i as f32 / (samples.len() - 1) as f32,
                Y: r.bottom as f32 - (r.bottom - r.top) as f32 * *value as f32 / max,
            })
            .collect();
        let mut brush = null_mut();
        gd::GdipCreateLineBrushI(
            &gd::Point {
                X: r.left,
                Y: r.top,
            },
            &gd::Point {
                X: r.left,
                Y: r.bottom,
            },
            0x42000000 | color,
            0x05000000 | color,
            gd::WrapModeTileFlipXY,
            &mut brush,
        );
        points.push(gd::PointF {
            X: r.right as f32,
            Y: r.bottom as f32,
        });
        points.push(gd::PointF {
            X: r.left as f32,
            Y: r.bottom as f32,
        });
        gd::GdipFillPolygon(
            self.graphics,
            brush.cast(),
            points.as_ptr(),
            points.len() as i32,
            gd::FillModeWinding,
        );
        gd::GdipDeleteBrush(brush.cast());
        let mut pen = null_mut();
        gd::GdipCreatePen1(
            0xff000000 | color,
            2.0 * self.dpi as f32 / 96.,
            gd::UnitPixel,
            &mut pen,
        );
        gd::GdipSetPenLineJoin(pen, gd::LineJoinRound);
        gd::GdipDrawLines(self.graphics, pen, points.as_ptr(), samples.len() as i32);
        gd::GdipDeletePen(pen);
        let y = points[samples.len() - 1].Y.round() as i32;
        for (size, c) in [(8, 0xfae4da), (5, 0xffffff), (4, color)] {
            let d = self.px(size);
            self.panel(
                RECT {
                    left: r.right - d,
                    top: y - d,
                    right: r.right + d,
                    bottom: y + d,
                },
                size,
                c,
            );
        }
    }

    /// Returns the rendered width in device pixels for inline labels.
    pub(super) unsafe fn text(
        &self,
        mut rect: RECT,
        s: &str,
        size: i32,
        weight: i32,
        color: u32,
        align: u32,
    ) -> i32 {
        let family = if s.starts_with(|c: char| ('\u{e000}'..='\u{f8ff}').contains(&c)) {
            "Segoe MDL2 Assets"
        } else if s.is_ascii() {
            "Segoe UI"
        } else {
            "Microsoft YaHei UI"
        };
        let font = CreateFontW(
            -self.px(size),
            0,
            0,
            0,
            weight,
            0,
            0,
            0,
            DEFAULT_CHARSET as u32,
            0,
            0,
            if s.is_ascii() {
                ANTIALIASED_QUALITY as u32
            } else {
                CLEARTYPE_QUALITY as u32
            },
            0,
            wide(family).as_ptr(),
        );
        let prev = SelectObject(self.dc, font);
        let old_color = SetTextColor(self.dc, rgb(color));
        let old_bg = SetBkMode(self.dc, TRANSPARENT as i32);
        let chars = wide(s);
        let mut extent = SIZE::default();
        GetTextExtentPoint32W(self.dc, chars.as_ptr(), chars.len() as i32 - 1, &mut extent);
        DrawTextW(
            self.dc,
            chars.as_ptr(),
            -1,
            &mut rect,
            DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_END_ELLIPSIS | align,
        );
        SetBkMode(self.dc, old_bg);
        SetTextColor(self.dc, old_color);
        SelectObject(self.dc, prev);
        DeleteObject(font);
        extent.cx
    }
}
impl Drop for Canvas {
    fn drop(&mut self) {
        unsafe {
            gd::GdipDeleteGraphics(self.graphics);
        }
    }
}
