//! The window's layout uses 96-DPI coordinates throughout.
use super::paint::Canvas;
use super::*;
pub(super) const W: i32 = 664;
pub(super) const H: i32 = 610;
pub(super) const BG: u32 = 0xf6f5f2;
const WHITE: u32 = 0xffffff;
const INK: u32 = 0x22211e;
const SECONDARY: u32 = 0x5f5d59;
const MUTED: u32 = 0x6a6762;
const LINE: u32 = 0xeae8e3;
const ACCENT: u32 = 0xbd512e;
const TINT: u32 = 0xf6e6dd;
const SEGMENT: u32 = 0xefeee9;
const RED: u32 = 0xb9372e;
pub(super) const EDIT: (i32, i32, i32, i32) = (60, 366, 415, 42);
// Keep IDs stable for keyboard controls and the local integration test.
pub(super) const BUTTONS: [(i32, i32, i32, i32); LABELS.len()] = [
    (496, 14, 144, 38),
    (402, 14, 114, 38),
    (526, 14, 114, 38),
    (328, 488, 94, 34),
    (424, 488, 94, 34),
    (520, 488, 94, 34),
    (186, 557, 144, 38),
    (340, 557, 144, 38),
    (494, 557, 144, 38),
    (502, 362, 116, 50),
    (278, 14, 112, 38),
    (32, 557, 144, 38),
];

fn speed(bytes: u32) -> (String, &'static str) {
    if bytes >= 1048576 {
        (format!("{:.2}", bytes as f64 / 1048576.), "MiB/s")
    } else {
        (format!("{:.0}", bytes as f64 / 1024.), "KiB/s")
    }
}
fn transferred(mib: u32) -> String {
    if mib >= 1024 {
        format!("{:.2} GiB", mib as f64 / 1024.)
    } else {
        format!("{mib} MiB")
    }
}

impl App {
    pub(super) fn rect(&self, x: i32, y: i32, w: i32, h: i32) -> RECT {
        RECT {
            left: self.px(x),
            top: self.px(y),
            right: self.px(x + w),
            bottom: self.px(y + h),
        }
    }
    fn state(&self) -> (&'static str, u32, u32) {
        let f = self.frame.unwrap_or_default();
        match (self.stopping, f[1], self.busy) {
            (true, _, _) => ("停止中", 0x975500, 0xffedd3),
            (_, _, _) if self.action == Action::Settings => ("设置中", ACCENT, TINT),
            (_, _, _) if self.action == Action::Login => ("登录中", ACCENT, TINT),
            (_, 2, _) => ("已暂停", 0x975500, 0xffedd3),
            (_, 1, _) if f[13] > 0 => ("限速中", 0x975500, 0xffedd3),
            (_, 1, _) if f[12] >= 10 => ("等待中", 0x975500, 0xffedd3),
            (_, 1, _) => ("运行中", 0x23734a, 0xe1f2e6),
            (_, _, true) => ("连接中", ACCENT, TINT),
            _ => ("未启动", SECONDARY, 0xeae8e3),
        }
    }
    unsafe fn card(&self, c: &Canvas, y: i32, height: i32, tint: u32) {
        c.panel(self.rect(23, y + 1, 618, height + 2), 20, 0xeeede9);
        c.panel(self.rect(23, y, 618, height + 1), 20, 0xe6e4df);
        c.gradient(self.rect(24, y, 616, height), 19, tint, WHITE);
    }
    pub(super) unsafe fn draw(&self, dc: HDC) {
        let c = Canvas::new(dc, self.dpi);
        let f = self.frame.unwrap_or_default();
        let r = |x, y, w, h| self.rect(x, y, w, h);
        c.fill(r(0, 0, W, H), BG);
        let logo = LoadImageW(
            GetModuleHandleW(null()),
            101 as *const u16,
            IMAGE_ICON,
            self.px(38),
            self.px(38),
            LR_SHARED,
        );
        DrawIconEx(
            dc,
            self.px(26),
            self.px(14),
            logo,
            self.px(38),
            self.px(38),
            0,
            null_mut(),
            DI_NORMAL,
        );
        c.text(r(77, 10, 112, 44), "下载中心", 24, 600, INK, DT_LEFT);
        let (label, fg, tint) = self.state();
        c.panel(r(188, 20, 76, 26), 13, tint);
        c.panel(r(200, 30, 7, 7), 4, fg);
        c.text(r(213, 19, 49, 27), label, 13, 500, fg, DT_LEFT);

        self.card(&c, 70, 218, 0xfffcf8);
        self.overview(&c, &f);
        self.card(&c, 304, 146, WHITE);
        self.manual(&c, &f);
        self.card(&c, 466, 78, WHITE);
        self.mode_picker(&c, &f);
    }
    unsafe fn overview(&self, c: &Canvas, f: &[u32; 14]) {
        let r = |x, y, w, h| self.rect(x, y, w, h);
        c.text(r(48, 85, 70, 24), "实时速度", 14, 500, SECONDARY, DT_LEFT);
        c.text(r(118, 85, 164, 24), &self.watch, 12, 400, MUTED, DT_LEFT);
        let (value, unit) = speed(f[2]);
        let size = if value.len() > 5 { 44 } else { 52 };
        let number = r(46, 102, 208, 66);
        let width = c.text(number, &value, size, 600, INK, DT_LEFT);
        let mut suffix = r(0, 129, 289, 31);
        suffix.left = number.left + width + self.px(10);
        c.text(suffix, unit, 17, 500, SECONDARY, DT_LEFT);
        let detail = if !self.notice.is_empty() {
            self.notice.clone()
        } else if self.action == Action::Settings {
            "正在编辑监控设置…".into()
        } else if self.action == Action::Login {
            "正在验证 Telegram 账号…".into()
        } else if self.verified && !self.busy {
            "账号已验证，可启动下载".into()
        } else if self.stopping {
            "正在安全停止…".into()
        } else if f[1] == 2 {
            format!("已暂停 · 已传输 {}", transferred(f[11]))
        } else if f[13] > 0 {
            format!("Telegram 限速 · 还需 {} 秒", f[13])
        } else if f[12] >= 10 {
            format!("已等待 {} 秒 · 已传 {}", f[12], transferred(f[11]))
        } else if self.busy && f[0] == 0 {
            "正在连接 Telegram…".into()
        } else {
            format!("本次已传输  {}", transferred(f[11]))
        };
        c.text(
            r(48, 165, 240, 22),
            &detail,
            13,
            400,
            if self.notice.is_empty() {
                SECONDARY
            } else {
                RED
            },
            DT_LEFT,
        );
        let peak = self.history.iter().copied().max().unwrap_or_default();
        let (max, suffix) = speed(peak);
        c.text(
            r(296, 86, 175, 22),
            "最近 48 秒",
            12,
            400,
            SECONDARY,
            DT_LEFT,
        );
        c.text(
            r(422, 86, 192, 22),
            &format!("峰值  {max} {suffix}"),
            12,
            400,
            SECONDARY,
            DT_RIGHT,
        );
        for y in [118, 148, 178] {
            c.fill(r(296, y, 314, 1), LINE);
        }
        c.chart(r(296, 118, 314, 60), &self.history, 0xd97757);
        c.fill(r(48, 202, 568, 1), LINE);
        for (i, (label, n)) in [
            ("下载中", f[3]),
            ("排队中", f[4]),
            ("等待补下", f[5]),
            ("本次完成", f[6]),
        ]
        .iter()
        .enumerate()
        {
            let x = 36 + i as i32 * 148;
            if i != 0 {
                c.fill(r(x, 223, 1, 43), LINE);
            }
            c.text(
                r(x, 209, 148, 38),
                &n.to_string(),
                if *n > 999999 { 19 } else { 25 },
                600,
                if i == 0 && *n > 0 { ACCENT } else { INK },
                DT_CENTER,
            );
            c.text(r(x, 246, 148, 23), label, 14, 400, SECONDARY, DT_CENTER);
        }
    }

    unsafe fn manual(&self, c: &Canvas, f: &[u32; 14]) {
        let r = |x, y, w, h| self.rect(x, y, w, h);
        c.text(r(46, 318, 22, 25), "\u{e71b}", 17, 400, ACCENT, DT_CENTER);
        c.text(r(76, 317, 120, 26), "手动下载", 16, 600, INK, DT_LEFT);
        c.text(
            r(228, 318, 390, 25),
            "每行一条链接   ·   Ctrl + Enter 提交",
            13,
            400,
            MUTED,
            DT_RIGHT,
        );
        let focused = GetFocus() == self.input;
        if focused {
            c.panel(r(43, 352, 448, 70), 15, 0xf8dfd2);
        }
        c.panel(
            r(46, 355, 442, 64),
            12,
            if focused { ACCENT } else { 0xd9d6cf },
        );
        c.panel(r(47, 356, 440, 62), 11, WHITE);
        let hint = if !self.manual_status.is_empty() {
            &self.manual_status
        } else if f[1] == 2 {
            "请先继续下载，再提交链接"
        } else if !self.busy {
            "提交后会自动启动下载器"
        } else {
            "支持公开和私有消息链接，默认下载整个相册"
        };
        c.text(
            r(48, 421, 570, 23),
            hint,
            13,
            400,
            if self.manual_busy { ACCENT } else { MUTED },
            DT_LEFT,
        );
    }
    unsafe fn mode_picker(&self, c: &Canvas, f: &[u32; 14]) {
        let r = |x, y, w, h| self.rect(x, y, w, h);
        let details = if f[0] != 0 {
            if f[9] > 0 {
                format!("同时下载 {} 个文件 · 每个最多 {} 路", f[8], f[9])
            } else {
                "旧版引擎".into()
            }
        } else {
            match self.profile {
                0 => "同时下载 1 个文件 · 每个最多 2 路".into(),
                2 => "同时下载 4 个文件 · 每个最多 4 路".into(),
                _ => "使用配置文件中的并发设置".into(),
            }
        };
        c.text(r(48, 478, 202, 26), "下载模式", 16, 600, INK, DT_LEFT);
        c.text(r(48, 505, 284, 25), &details, 13, 400, SECONDARY, DT_LEFT);
        c.panel(r(324, 484, 294, 42), 13, SEGMENT);
    }

    pub(super) unsafe fn button(&self, d: &DRAWITEMSTRUCT) {
        let i = if d.CtlID >= 111 {
            (d.CtlID - 101) as usize
        } else {
            (d.CtlID - 100) as usize
        };
        let c = Canvas::new(d.hDC, self.dpi);
        let mode = (3..=5).contains(&i);
        let selected = mode && i == self.profile + 3;
        let disabled = d.itemState & ODS_DISABLED != 0;
        let mut pt = POINT::default();
        GetCursorPos(&mut pt);
        ScreenToClient(d.hwndItem, &mut pt);
        let hover = !disabled && PtInRect(&d.rcItem, pt) != 0;
        let pressed = d.itemState & ODS_SELECTED != 0;
        let resume = i == 1 && self.frame.is_some_and(|f| f[1] == 2);
        let backdrop = if mode {
            SEGMENT
        } else if i == 9 {
            WHITE
        } else {
            BG
        };
        c.fill(d.rcItem, backdrop);
        let (bg, fg) = if selected {
            (WHITE, INK)
        } else if disabled {
            (if i <= 2 || i == 9 { 0xeeedea } else { backdrop }, 0x898680)
        } else if i == 9 {
            (
                if pressed {
                    0x9f4122
                } else if hover {
                    0xce5d35
                } else {
                    ACCENT
                },
                WHITE,
            )
        } else if i == 1 || i == 0 {
            (
                if pressed {
                    0xeed4c6
                } else if hover {
                    0xf4e0d3
                } else {
                    TINT
                },
                0xa44827,
            )
        } else if i == 2 {
            (
                if pressed {
                    0xffded8
                } else if hover {
                    0xffece8
                } else {
                    WHITE
                },
                RED,
            )
        } else {
            (
                if pressed {
                    0xe4e1db
                } else if hover {
                    if mode {
                        0xf9f8f6
                    } else {
                        0xebe9e3
                    }
                } else {
                    backdrop
                },
                if hover { ACCENT } else { SECONDARY },
            )
        };
        let rect = d.rcItem;
        let radius = if mode {
            10
        } else if i == 9 {
            13
        } else {
            18
        };
        let focus = d.itemState & ODS_FOCUS != 0 && d.itemState & ODS_NOFOCUSRECT == 0;
        let mut face = rect;
        if focus {
            c.panel(rect, radius, 0xe79b7a);
            InflateRect(&mut face, -self.px(2), -self.px(2));
        }
        if fg == WHITE && !disabled && !pressed {
            c.gradient(face, radius, if hover { 0xd9653d } else { 0xc65a36 }, bg);
        } else if selected && !focus {
            c.panel(face, radius, 0xd9d6cf);
            face.bottom -= self.px(1);
            c.panel(face, radius, WHITE);
        } else if bg != backdrop {
            c.panel(face, radius, bg);
        }
        let label = if i == 10 {
            self.account_label()
        } else if resume {
            "继续下载"
        } else {
            LABELS[i]
        };
        let size = if i == 9 { 15 } else { 14 };
        let mut tr = rect;
        if pressed {
            OffsetRect(&mut tr, 0, self.px(1));
        }
        if !mode {
            let icon = match i {
                0 => "\u{e768}",
                1 if resume => "\u{e768}",
                11 => "\u{e713}",
                6 => "\u{e774}",
                10 => "\u{e77b}",
                _ => "\u{e896}",
            };
            let mut ir = tr;
            ir.right -= self.px(if i == 9 { 68 } else { 64 });
            let cx = (ir.left + ir.right) / 2;
            let cy = (ir.top + ir.bottom) / 2;
            let bar = |x: i32, y: i32, w: i32, h: i32| {
                let left = cx + self.px(x.abs()) * x.signum();
                let top = cy + self.px(y.abs()) * y.signum();
                RECT {
                    left,
                    top,
                    right: left + self.px(w),
                    bottom: top + self.px(h),
                }
            };
            match i {
                1 if !resume => {
                    c.panel(bar(-5, -6, 3, 12), 1, fg);
                    c.panel(bar(2, -6, 3, 12), 1, fg);
                }
                2 => c.panel(bar(-5, -5, 11, 11), 3, fg),
                7 => {
                    c.panel(bar(-8, -6, 8, 6), 2, fg);
                    c.panel(bar(-8, -4, 16, 11), 2, fg);
                    c.panel(bar(-7, -3, 14, 9), 1, bg);
                }
                8 => {
                    c.panel(bar(-7, -8, 14, 16), 3, fg);
                    c.panel(bar(-6, -7, 12, 14), 2, bg);
                    for y in [-4, -1, 2] {
                        c.fill(bar(-3, y, if y == 2 { 4 } else { 7 }, 1), fg);
                    }
                }
                _ => {
                    c.text(ir, icon, if i <= 2 { 14 } else { 16 }, 400, fg, DT_CENTER);
                }
            }
            tr.left += self.px(24);
        }
        c.text(
            tr,
            label,
            size,
            if selected || i == 9 { 600 } else { 400 },
            fg,
            DT_CENTER,
        );
    }
}

// Native multiline EDIT has no cue banner. Paint a hint without putting it
// in the edit buffer, so selection, paste, undo and submission remain native.
pub(super) unsafe extern "system" fn edit_proc(
    h: HWND,
    msg: u32,
    w: WPARAM,
    l: LPARAM,
    _id: usize,
    dpi: usize,
) -> LRESULT {
    let result = DefSubclassProc(h, msg, w, l);
    if matches!(msg, WM_SETFOCUS | WM_KILLFOCUS) {
        InvalidateRect(GetParent(h), null(), 0);
        InvalidateRect(h, null(), 1);
    }
    if matches!(msg, WM_PAINT | WM_PRINTCLIENT) && GetFocus() != h && GetWindowTextLengthW(h) == 0 {
        let dc = if msg == WM_PAINT { GetDC(h) } else { w as HDC };
        if !dc.is_null() {
            let mut r = RECT::default();
            GetClientRect(h, &mut r);
            Canvas::new(dc, dpi as i32).text(
                r,
                "粘贴 Telegram 消息链接…",
                14,
                400,
                0x85817b,
                DT_LEFT,
            );
            if msg == WM_PAINT {
                ReleaseDC(h, dc);
            }
        }
    }
    result
}
