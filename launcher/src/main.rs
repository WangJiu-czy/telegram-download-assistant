#![windows_subsystem = "windows"]
use std::{
    env, fs, io,
    os::windows::process::CommandExt,
    path::Path,
    process::{Child, Command, Stdio},
    ptr::{null, null_mut},
    time::{SystemTime, UNIX_EPOCH},
};
use windows_sys::Win32::{
    Foundation::*,
    Graphics::Gdi::*,
    System::{LibraryLoader::GetModuleHandleW, Memory::*, Threading::*},
    UI::{
        Controls::*,
        HiDpi::*,
        Input::KeyboardAndMouse::*,
        Shell::{DefSubclassProc, SetWindowSubclass, ShellExecuteW},
        WindowsAndMessaging::*,
    },
};

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(Some(0)).collect()
}
const CHANNEL: &str = r"Local\TelegramMediaDownloader_Control_v1";
const MANUAL: &str = r"Local\TelegramMediaDownloader_Manual_v1";
const MAILBOX_SIZE: usize = 8192;
const INPUT_OFFSET: usize = 512;
const LOCK: &str = r"Local\TelegramMediaDownloader_single_instance";
const PROFILE: &str = "launcher/profile.txt";
const MODES: [&str; 3] = ["quiet", "config", "fast"];
const LABELS: [&str; 12] = [
    "启动下载",
    "暂停下载",
    "安全停止",
    "轻量",
    "默认",
    "高速",
    "Web 面板",
    "下载目录",
    "运行日志",
    "解析下载",
    "账号登录",
    "监控设置",
];
mod paint;
mod view;
use view::{BG, H, W};

fn setting(key: &str) -> Option<String> {
    let s = fs::read_to_string("config.yaml").ok()?;
    config_value(&s, key).map(str::to_owned)
}
fn config_value<'a>(s: &'a str, key: &str) -> Option<&'a str> {
    let value = s.lines().find_map(|l| l.strip_prefix(&format!("{key}:")))?;
    Some(value.split(" #").next()?.trim().trim_matches(['\'', '"']))
}
// Read the block list emitted by Application.update_config. Never show chat IDs.
fn watch_summary(config: &str) -> String {
    if !config_value(config, "watch_new_messages").is_some_and(|v| v.eq_ignore_ascii_case("true")) {
        return "未开启监控".into();
    }
    let seconds = config_value(config, "watch_interval_seconds")
        .and_then(|v| v.parse::<i32>().ok())
        .unwrap_or(15)
        .max(5);
    if config_value(config, "chat") == Some("[]") {
        return "未选择监控目标".into();
    }
    let mut chats = config
        .lines()
        .skip_while(|line| !line.starts_with("chat:"))
        .skip(1)
        .take_while(|line| line.is_empty() || line.starts_with([' ', '-', '#']))
        .filter_map(|line| {
            let key = line.trim_start().trim_start_matches("- ").trim_start();
            config_value(key, "chat_id")
        });
    let first = chats.next();
    let target = match (first, chats.count()) {
        (Some("me" | "self"), 0) => "收藏夹".into(),
        (Some(_), more) => format!("{} 个会话", more + 1),
        _ => return "监控目标见配置".into(),
    };
    format!("监控{target} · 每 {seconds} 秒")
}
fn watch_config() -> String {
    fs::read_to_string("config.yaml")
        .map(|s| watch_summary(&s))
        .unwrap_or_default()
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn watch_label_counts_active_targets_only() {
        let config = "chat:\n- chat_id: me\n  last_read_message_id: 5\nwatch_new_messages: true\nwatch_interval_seconds: 15\nwatch_paused:\n- chat_id: -42";
        assert_eq!(watch_summary(config), "监控收藏夹 · 每 15 秒");
        assert_eq!(
            watch_summary(&config.replace("chat_id: me", "chat_id: me\n- chat_id: -21")),
            "监控2 个会话 · 每 15 秒"
        );
        assert_eq!(
            watch_summary("chat: []\nwatch_new_messages: true"),
            "未选择监控目标"
        );
    }
}
fn mode() -> usize {
    let s = fs::read_to_string(PROFILE).unwrap_or_default();
    MODES.iter().position(|m| *m == s.trim()).unwrap_or(1)
}
fn running() -> bool {
    unsafe {
        let mutex = OpenMutexW(0x100000, 0, wide(LOCK).as_ptr());
        if mutex.is_null() {
            return false;
        }
        CloseHandle(mutex);
        true
    }
}
fn with_mapping<T>(name: &str, size: usize, action: impl FnOnce(*mut u8) -> T) -> Option<T> {
    unsafe {
        let access = FILE_MAP_READ | FILE_MAP_WRITE;
        let handle = OpenFileMappingW(access, 0, wide(name).as_ptr());
        if handle.is_null() {
            return None;
        }
        let view = MapViewOfFile(handle, access, 0, 0, size);
        CloseHandle(handle);
        if view.Value.is_null() {
            return None;
        }
        let result = action(view.Value.cast::<u8>());
        UnmapViewOfFile(view);
        Some(result)
    }
}
fn channel(cmd: u8) -> Option<[u32; 14]> {
    with_mapping(CHANNEL, 64, |base| unsafe {
        let frame = std::ptr::read_volatile(base.add(4).cast::<[u32; 14]>());
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
        let valid = frame[0] != 0 && now.abs_diff(frame[10] as u64) < 10;
        if valid && cmd != 0 {
            std::ptr::write_volatile(base, cmd);
        }
        valid.then_some(frame)
    })?
}

// Match module/launcher_bridge.py. One launcher writes requests, one worker
// consumes them. The downloader owns the mapping even with the UI closed.
fn manual_channel(input: Option<&str>) -> Option<(bool, String)> {
    with_mapping(MANUAL, MAILBOX_SIZE, |base| unsafe {
        let state = std::ptr::read_volatile(base);
        if state == 0 {
            if let Some(text) = input.filter(|s| s.len() < MAILBOX_SIZE - INPUT_OFFSET) {
                let dest = base.add(INPUT_OFFSET);
                std::ptr::copy_nonoverlapping(text.as_ptr(), dest, text.len());
                dest.add(text.len()).write(0);
                std::ptr::write_volatile(base, 1);
                return (true, "正在提交…".into());
            }
        }
        if state == 1 {
            return (true, "正在提交…".into());
        }
        let mut bytes = [0u8; INPUT_OFFSET - 1];
        std::ptr::copy_nonoverlapping(base.add(1), bytes.as_mut_ptr(), bytes.len());
        let end = bytes.iter().position(|&b| b == 0).unwrap_or(bytes.len());
        (
            state != 0,
            String::from_utf8_lossy(&bytes[..end]).into_owned(),
        )
    })
}
#[derive(Clone, Copy, PartialEq)]
enum Action {
    Download,
    Login,
    Settings,
}

fn start(index: usize, action: Action) -> io::Result<Child> {
    for p in [
        r".venv\Scripts\python.exe",
        "media_downloader.py",
        "config.yaml",
    ] {
        if !Path::new(p).is_file() {
            return Err(io::Error::other(format!("缺少 {p}，请检查安装与配置。")));
        }
    }
    fs::create_dir_all("log")?;
    let log = fs::OpenOptions::new()
        .append(true)
        .create(true)
        .open("log/launcher.log")?;
    Command::new(r".venv\Scripts\python.exe")
        .args([
            "-u",
            "media_downloader.py",
            match action {
                Action::Download => "--desktop",
                Action::Login => "--login",
                Action::Settings => "--watch",
            },
        ])
        .env("PYTHONIOENCODING", "utf-8")
        .env("TDL_LAUNCH_PROFILE", MODES[index])
        .creation_flags(0x08000000)
        .stdin(Stdio::null())
        .stdout(log.try_clone()?)
        .stderr(log)
        .spawn()
}
unsafe fn alert(h: HWND, s: &str) {
    MessageBoxW(
        h,
        wide(s).as_ptr(),
        wide("Telegram 下载助手").as_ptr(),
        MB_OK | MB_ICONINFORMATION,
    );
}
unsafe fn open(h: HWND, path: &str) {
    if ShellExecuteW(
        h,
        wide("open").as_ptr(),
        wide(path).as_ptr(),
        null(),
        null(),
        SW_SHOWNORMAL,
    ) as isize
        <= 32
    {
        alert(h, "无法打开，请检查路径或默认应用。")
    }
}
struct App {
    child: Option<Child>,
    action: Action,
    after_stop: Option<Action>,
    resume: bool,
    verified: bool,
    watch: String,
    frame: Option<[u32; 14]>,
    busy: bool,
    stopping: bool,
    profile: usize,
    history: [u32; 48],
    notice: String,
    buttons: [HWND; LABELS.len()],
    input: HWND,
    input_font: HFONT,
    manual_status: String,
    manual_busy: bool,
    pending: Option<String>,
    dpi: i32,
}
impl App {
    fn new() -> Self {
        Self {
            child: None,
            action: Action::Download,
            after_stop: None,
            resume: false,
            verified: false,
            watch: watch_config(),
            frame: None,
            busy: false,
            stopping: false,
            profile: mode(),
            history: [0; 48],
            notice: String::new(),
            buttons: [null_mut(); LABELS.len()],
            input: null_mut(),
            input_font: null_mut(),
            manual_status: String::new(),
            manual_busy: false,
            pending: None,
            dpi: unsafe { GetDpiForSystem() as i32 },
        }
    }
    fn px(&self, n: i32) -> i32 {
        (n * self.dpi + 48) / 96
    }
    fn account_label(&self) -> &'static str {
        if self.frame.is_some() || self.verified {
            "已登录"
        } else if self.action == Action::Login {
            "登录中…"
        } else {
            LABELS[10]
        }
    }
    fn launch(&mut self, action: Action) -> io::Result<()> {
        self.child = Some(start(self.profile, action)?);
        self.action = action;
        self.watch = watch_config();
        self.verified = false;
        self.notice.clear();
        if action == Action::Download {
            self.history.fill(0);
        }
        Ok(())
    }
    fn sync_manual(&mut self) {
        if !self.busy || self.stopping {
            self.pending = None;
            self.manual_busy = false;
            self.manual_status.clear();
        } else if self.frame.is_some() {
            let input = self.pending.take();
            if let Some((busy, status)) = manual_channel(input.as_deref()) {
                self.manual_busy = busy;
                self.manual_status = status;
            } else {
                self.manual_busy = true;
                self.manual_status = "手动下载不可用，请安全停止后重新启动下载器".into();
            }
        } else if self.pending.is_some() {
            self.manual_status = "正在连接，连接成功后自动提交，请保持此窗口打开…".into();
        }
    }
    fn can_submit(&self) -> bool {
        !self.stopping
            && !self.manual_busy
            && self.pending.is_none()
            && (!self.busy || self.frame.is_some_and(|f| f[1] == 1))
    }
    unsafe fn tick(&mut self, h: HWND, sample: bool) {
        let visible_frame = |f: Option<[u32; 14]>| {
            f.map(|mut fields| {
                fields[10] = 0; // The backend heartbeat is not shown in the UI.
                fields
            })
        };
        let previous = (
            self.action,
            self.busy,
            self.stopping,
            self.manual_busy,
            visible_frame(self.frame),
        );
        let old_graph = self.history;
        let old_status = self.manual_status.clone();
        if let Some(child) = self.child.as_mut() {
            if let Ok(Some(status)) = child.try_wait() {
                self.child = None;
                if !self.stopping {
                    match status.code() {
                        Some(0 | 11) if self.action == Action::Settings => (),
                        Some(0) if self.action == Action::Login => self.verified = true,
                        Some(10) => (),
                        Some(11) => self.notice = "已取消登录，可重新尝试".into(),
                        Some(12) => self.notice = "请检查 config.yaml 的 API 配置".into(),
                        Some(13) => self.notice = "登录失败，请检查网络或代理".into(),
                        Some(14) => self.notice = "登录未完成，请重新登录".into(),
                        _ => self.notice = "进程已退出，请查看运行日志".into(),
                    }
                }
                if self.action == Action::Settings {
                    self.watch = watch_config();
                    if self.resume && matches!(status.code(), Some(0 | 11)) {
                        self.after_stop = Some(Action::Download);
                    }
                    self.resume = false;
                }
                self.action = Action::Download;
            }
        }
        self.busy = self.child.is_some() || running();
        self.frame = channel(0);
        if self.frame.is_some() {
            self.busy = true;
            self.verified = false;
            self.notice.clear()
        }
        if !self.busy {
            self.stopping = false;
            if let Some(action) = self.after_stop.take() {
                if let Err(e) = self.launch(action) {
                    self.resume = false;
                    alert(h, &e.to_string());
                }
                self.busy = self.child.is_some();
            }
        }
        self.sync_manual();
        if sample {
            self.history.rotate_left(1);
        }
        self.history[47] = self.frame.unwrap_or_default()[2];
        if sample
            && previous
                == (
                    self.action,
                    self.busy,
                    self.stopping,
                    self.manual_busy,
                    visible_frame(self.frame),
                )
            && old_graph == self.history
            && old_status == self.manual_status
        {
            return;
        }
        for (i, &button) in self.buttons.iter().enumerate() {
            if i == 10 {
                SetWindowTextW(button, wide(self.account_label()).as_ptr());
            }
            if i < 3 {
                let show = if i == 0 { !self.busy } else { self.busy };
                ShowWindow(button, if show { SW_SHOWNA } else { SW_HIDE });
            }
            if i == 1 {
                SetWindowTextW(
                    button,
                    wide(if self.frame.is_some_and(|f| f[1] == 2) {
                        "继续下载"
                    } else {
                        "暂停下载"
                    })
                    .as_ptr(),
                );
            }

            let enabled = match i {
                0 | 3..=5 => !self.busy,
                1 | 2 => self.frame.is_some() && !self.stopping,
                6 => self.frame.is_some(),
                9 => self.can_submit(),
                10 => !self.busy || self.frame.is_some(),
                11 => {
                    !self.busy
                        || (self.frame.is_some()
                            && !self.stopping
                            && !self.manual_busy
                            && self.pending.is_none())
                }
                _ => true,
            };
            EnableWindow(button, enabled as i32);
            InvalidateRect(button, null(), 0);
        }
        InvalidateRect(h, null(), 0);
    }
    unsafe fn click(&mut self, h: HWND, i: usize) {
        let f = self.frame.unwrap_or_default();
        match i {
            11 if !self.busy && !running() => {
                if let Err(e) = self.launch(Action::Settings) {
                    alert(h, &e.to_string());
                }
            }
            11 if self.frame.is_some()
                && !self.stopping
                && !self.manual_busy
                && self.pending.is_none() =>
            {
                let resume = f[1] == 1;
                let prompt = if resume {
                    "需要先安全停止下载器，正在下载的文件会中断。请保持主窗口打开，关闭设置后会自动重新启动。是否继续？"
                } else {
                    "修改监控目标需要先安全停止下载器。当前已暂停，关闭设置后请手动启动。是否继续？"
                };
                if MessageBoxW(
                    h,
                    wide(prompt).as_ptr(),
                    wide("监控设置").as_ptr(),
                    MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2,
                ) == IDYES
                    && channel(3).is_some()
                {
                    self.stopping = true;
                    self.after_stop = Some(Action::Settings);
                    self.resume = resume;
                }
            }
            10 if self.frame.is_some() => {
                alert(h, &format!("已登录 Telegram，正在使用本机保存的会话。\n{}\n\n个人账号可直接下载，无需申请 Bot。", self.watch));
            }
            0 | 10 if !self.busy && !running() => {
                if let Err(e) = self.launch(if i == 10 {
                    Action::Login
                } else {
                    Action::Download
                }) {
                    alert(h, &e.to_string());
                }
            }
            1 if !self.stopping => {
                channel(if f[1] == 2 { 2 } else { 1 });
            }
            2 => {
                self.stopping = channel(3).is_some();
            }
            3..=5 if !self.busy => {
                if fs::write(PROFILE, MODES[i - 3]).is_ok() {
                    self.profile = i - 3
                } else {
                    alert(h, "未能保存并发预设。")
                }
            }
            6 if f[7] > 0 => open(h, &format!("http://127.0.0.1:{}/", f[7])),
            7 => {
                if let Some(p) = setting("save_path") {
                    if Path::new(&p).is_dir() {
                        open(h, &p)
                    } else {
                        alert(h, "下载目录尚未创建。")
                    }
                } else {
                    alert(h, "未找到 save_path")
                }
            }
            8 => {
                let p = if !self.notice.is_empty() || !Path::new("log/tdl.log").exists() {
                    "log/launcher.log"
                } else {
                    "log/tdl.log"
                };
                if Path::new(p).exists() {
                    let _ = Command::new("notepad.exe").arg(p).spawn();
                } else {
                    open(h, "log")
                }
            }
            9 if self.can_submit() => {
                let mut buf = vec![0u16; GetWindowTextLengthW(self.input) as usize + 1];
                let n = GetWindowTextW(self.input, buf.as_mut_ptr(), buf.len() as i32);
                let text = String::from_utf16_lossy(&buf[..n as usize]);
                let text = text.trim();
                if text.is_empty() || text.len() >= MAILBOX_SIZE - INPUT_OFFSET {
                    alert(h, "请粘贴消息链接，单次输入需小于 7.5 KB。");
                    return;
                }
                if !self.busy && !running() {
                    if let Err(e) = self.launch(Action::Download) {
                        alert(h, &e.to_string());
                        return;
                    }
                }
                self.pending = Some(text.into());
            }
            _ => return,
        }
        self.tick(h, false)
    }
}
#[link(name = "dwmapi")]
extern "system" {
    fn DwmSetWindowAttribute(hwnd: HWND, attr: u32, value: *const u32, size: u32) -> i32;
}
fn rgb(c: u32) -> u32 {
    c.swap_bytes() >> 8
}
thread_local! {static APP:std::cell::RefCell<App>=std::cell::RefCell::new(App::new());}
unsafe extern "system" fn button_proc(
    h: HWND,
    msg: u32,
    w: WPARAM,
    l: LPARAM,
    _id: usize,
    _data: usize,
) -> LRESULT {
    if msg == WM_MOUSEMOVE {
        let mut track = TRACKMOUSEEVENT {
            cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
            dwFlags: TME_LEAVE,
            hwndTrack: h,
            dwHoverTime: 0,
        };
        TrackMouseEvent(&mut track);
        InvalidateRect(h, null(), 0);
    } else if msg == 0x2a3 {
        // WM_MOUSELEAVE
        InvalidateRect(h, null(), 0);
    } else if msg == WM_SETCURSOR && IsWindowEnabled(h) != 0 {
        SetCursor(LoadCursorW(null_mut(), IDC_HAND));
        return 1;
    }
    DefSubclassProc(h, msg, w, l)
}
unsafe extern "system" fn proc(h: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    match msg {
        WM_CREATE => {
            APP.with_borrow_mut(|a| {
                let (x, y, width, height) = view::EDIT;
                a.input = CreateWindowExW(
                    0,
                    wide("EDIT").as_ptr(),
                    null(),
                    WS_CHILD
                        | WS_VISIBLE
                        | WS_TABSTOP
                        | WS_VSCROLL
                        | (ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN) as u32,
                    a.px(x),
                    a.px(y),
                    a.px(width),
                    a.px(height),
                    h,
                    110 as HMENU,
                    GetModuleHandleW(null()),
                    null(),
                );
                a.input_font = CreateFontW(
                    -a.px(14),
                    0,
                    0,
                    0,
                    400,
                    0,
                    0,
                    0,
                    1,
                    0,
                    0,
                    5,
                    0,
                    wide("Microsoft YaHei UI").as_ptr(),
                );
                SendMessageW(a.input, WM_SETFONT, a.input_font as usize, 1);
                SetWindowSubclass(a.input, Some(view::edit_proc), 1, a.dpi as usize);
                ShowScrollBar(a.input, SB_VERT, 0);
                for i in 0..LABELS.len() {
                    let (x, y, width, height) = view::BUTTONS[i];
                    a.buttons[i] = CreateWindowExW(
                        0,
                        wide("BUTTON").as_ptr(),
                        wide(LABELS[i]).as_ptr(),
                        WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW as u32,
                        a.px(x),
                        a.px(y),
                        a.px(width),
                        a.px(height),
                        h,
                        (if i >= 10 { 101 + i } else { 100 + i }) as HMENU,
                        GetModuleHandleW(null()),
                        null(),
                    );
                    SetWindowSubclass(a.buttons[i], Some(button_proc), 1, 0);
                }
                a.tick(h, false);
            });
            SetTimer(h, 1, 1000, None);
            0
        }
        WM_TIMER | WM_COMMAND => {
            APP.with(|s| {
                if let Ok(mut a) = s.try_borrow_mut() {
                    if msg == WM_TIMER {
                        a.tick(h, true)
                    } else if w & 65535 == 110 && w >> 16 == EN_CHANGE as usize {
                        let lines = SendMessageW(a.input, EM_GETLINECOUNT, 0, 0);
                        ShowScrollBar(a.input, SB_VERT, (lines > 2) as i32);
                        InvalidateRect(a.input, null(), 1);
                    } else if (111..=112).contains(&w) {
                        a.click(h, w - 101)
                    } else if (100..110).contains(&(w & 65535)) && w >> 16 == 0 {
                        a.click(h, (w & 65535) - 100)
                    }
                }
            });
            0
        }
        WM_ERASEBKGND => 1,
        WM_DRAWITEM => {
            APP.with(|s| {
                if let Ok(a) = s.try_borrow() {
                    a.button(&*(l as *const DRAWITEMSTRUCT))
                }
            });
            1
        }
        WM_PRINTCLIENT => {
            APP.with(|s| {
                if let Ok(a) = s.try_borrow() {
                    a.draw(w as HDC);
                }
            });
            0
        }
        WM_PAINT => {
            let mut ps = std::mem::zeroed();
            let dc = BeginPaint(h, &mut ps);
            APP.with(|s| {
                if let Ok(a) = s.try_borrow() {
                    let mem = CreateCompatibleDC(dc);
                    let (width, height) = (a.px(W), a.px(H));
                    let bitmap = CreateCompatibleBitmap(dc, width, height);
                    let old = SelectObject(mem, bitmap);
                    a.draw(mem);
                    BitBlt(dc, 0, 0, width, height, mem, 0, 0, SRCCOPY);
                    SelectObject(mem, old);
                    DeleteObject(bitmap);
                    DeleteDC(mem);
                }
            });
            EndPaint(h, &ps);
            0
        }
        WM_CLOSE
            if APP.with(|s| {
                s.try_borrow()
                    .is_ok_and(|a| a.resume || a.after_stop.is_some())
            }) =>
        {
            alert(h, "请先完成或取消监控设置，等待下载器恢复后再关闭主窗口。");
            0
        }
        WM_DESTROY => {
            APP.with_borrow(|a| {
                DeleteObject(a.input_font);
            });
            PostQuitMessage(0);
            0
        }
        _ => DefWindowProcW(h, msg, w, l),
    }
}
fn main() {
    unsafe {
        let Some(_graphics) = paint::Runtime::start() else {
            alert(null_mut(), "无法初始化 Windows 图形组件。");
            return;
        };
        SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_SYSTEM_AWARE);
        let exe = env::current_exe().unwrap();
        let root = exe.parent().unwrap();
        if env::set_current_dir(root).is_err() {
            return;
        }
        let name = wide("TDL_Rust_Launcher_v1");
        let existing = FindWindowW(name.as_ptr(), null());
        if !existing.is_null() {
            ShowWindow(existing, SW_RESTORE);
            SetForegroundWindow(existing);
            return;
        }
        let inst = GetModuleHandleW(null());
        let class = WNDCLASSW {
            lpfnWndProc: Some(proc),
            hInstance: inst,
            lpszClassName: name.as_ptr(),
            hCursor: LoadCursorW(null_mut(), IDC_ARROW),
            hIcon: LoadIconW(inst, 101 as *const u16),
            ..Default::default()
        };
        RegisterClassW(&class);
        let style = WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN;
        // Respect the usable desktop, including the taskbar at high scaling.
        let mut work = RECT::default();
        if SystemParametersInfoW(SPI_GETWORKAREA, 0, (&raw mut work).cast(), 0) == 0 {
            work.right = GetSystemMetrics(SM_CXSCREEN);
            work.bottom = GetSystemMetrics(SM_CYSCREEN);
        }
        let mut frame = RECT::default();
        AdjustWindowRect(&mut frame, style, 0);
        let available_width = work.right - work.left - frame.right + frame.left;
        let available_height = work.bottom - work.top - frame.bottom + frame.top;
        let mut r = APP.with_borrow_mut(|a| {
            a.dpi = a
                .dpi
                .min(available_width * 96 / W)
                .min(available_height * 96 / H)
                .max(72);
            a.rect(0, 0, W, H)
        });
        AdjustWindowRect(&mut r, style, 0);
        let (width, height) = (r.right - r.left, r.bottom - r.top);
        let h = CreateWindowExW(
            0,
            name.as_ptr(),
            wide("Telegram 下载助手").as_ptr(),
            style,
            work.left + (work.right - work.left - width) / 2,
            work.top + (work.bottom - work.top - height) / 2,
            width,
            height,
            null_mut(),
            null_mut(),
            inst,
            null(),
        );
        if h.is_null() {
            return;
        }
        for (kind, metric) in [(ICON_SMALL, SM_CXSMICON), (ICON_BIG, SM_CXICON)] {
            let size = GetSystemMetrics(metric);
            let icon = LoadImageW(inst, 101 as *const u16, IMAGE_ICON, size, size, LR_SHARED);
            if !icon.is_null() {
                SendMessageW(h, WM_SETICON, kind as usize, icon as isize);
            }
        }
        DwmSetWindowAttribute(h, 33, &2, 4);
        DwmSetWindowAttribute(h, 20, &0, 4);
        DwmSetWindowAttribute(h, 35, &rgb(BG), 4);
        ShowWindow(h, SW_SHOW);
        let mut msg = std::mem::zeroed();
        while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
            if msg.message == WM_KEYDOWN
                && msg.hwnd == GetDlgItem(h, 110)
                && GetKeyState(VK_CONTROL as i32) < 0
            {
                if msg.wParam == VK_RETURN as usize {
                    SendMessageW(h, WM_COMMAND, 109, 0);
                    continue;
                }
                if msg.wParam == VK_A as usize {
                    SendMessageW(msg.hwnd, EM_SETSEL, 0, -1);
                    continue;
                }
            }
            if IsDialogMessageW(h, &msg) == 0 {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
    }
}
