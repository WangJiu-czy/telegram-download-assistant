"""Edit monitored dialogs while the downloader's single-instance mutex is held."""
import asyncio
import io
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from pyrogram import raw, types, utils
from ruamel.yaml import YAML

from module import desktop_login as login

KINDS = {"CHANNEL": "频道", "SUPERGROUP": "群组", "GROUP": "群组"}


async def dialog_pages(client):
    """List dialog peers without resolving replies, stories or forum topics."""
    peer = raw.types.InputPeerEmpty()
    date = mid = 0
    seen = set()
    while True:
        page = await client.invoke(raw.functions.messages.GetDialogs(
            offset_date=date, offset_id=mid, offset_peer=peer, limit=100,
            hash=0, exclude_pinned=bool(mid)))
        chats = {chat.id: chat for chat in page.chats
                 if isinstance(chat, (raw.types.Chat, raw.types.Channel))}
        dates = {(utils.get_peer_id(m.peer_id), m.id): m.date for m in page.messages
                 if getattr(m, "date", None) and getattr(m, "peer_id", None)}
        items = []
        cursor = None
        for dialog in page.dialogs:
            if not isinstance(dialog, raw.types.Dialog):
                continue
            key = utils.get_peer_id(dialog.peer)
            position = (key, dialog.top_message)
            if not dialog.pinned and position in dates:
                cursor = (*position, dates[position])
            chat = chats.get(getattr(dialog.peer, "channel_id", None)
                             or getattr(dialog.peer, "chat_id", None))
            if chat and not chat.left and not getattr(chat, "migrated_to", None):
                items.append(types.Chat._parse_chat(client, chat))
        yield items
        if (not isinstance(page, raw.types.messages.DialogsSlice)
                or not cursor or cursor in seen):
            break
        seen.add(cursor)
        key, mid, date = cursor
        peer = await client.resolve_peer(key)


def read_config(raw):
    return YAML().load(raw.decode("utf-8-sig"))


def targets(config):
    if config.get("chat"):
        return config["chat"]
    if config.get("chat_id"):
        raise ValueError("请先将旧版 chat_id 配置转换为 chat 列表。")
    return []


async def prepare_config(raw, selected, seconds, client):
    """Existing targets retain filters and progress, new ones start at the latest post."""
    if not 5 <= seconds <= 86400:
        raise ValueError("检查间隔应为 5 至 86400 秒。")
    config = read_config(raw)
    rows = {item["chat_id"]: item for item in
            [*targets(config), *config.get("watch_paused", [])]}
    for key in selected:
        if key in rows:
            continue
        if client is None:
            raise ValueError("新增目标需要连接 Telegram，请先登录并刷新列表。")
        head = 0
        async for message in client.get_chat_history(key, limit=1):
            head = message.id
            break
        rows[key] = {"chat_id": key, "last_read_message_id": head + 1}
    config["chat"] = [rows[key] for key in selected]
    paused = [item for key, item in rows.items() if key not in selected]
    if paused:
        config["watch_paused"] = paused
    else:
        config.pop("watch_paused", None)
    config["watch_new_messages"] = True
    config["watch_interval_seconds"] = seconds
    stream = io.StringIO()
    YAML().dump(config, stream)
    result = stream.getvalue().encode("utf-8")
    if read_config(result) != config:
        raise ValueError("配置校验失败，未保存。")
    return result


def commit_config(path, raw, result):
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as temp:
        name = Path(temp.name)
        temp.write(result)
    try:
        if path.read_bytes() != raw:
            raise ValueError("配置已被其他程序修改，请重新打开设置。")
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


class WatchDialog:
    def __init__(self, app):
        import tkinter as tk
        from tkinter import ttk
        self.app = app
        self.path = Path(app.config_file)
        self.raw = self.path.read_bytes()
        config = read_config(self.raw)
        active = targets(config)
        self.selected = dict.fromkeys(row["chat_id"] for row in active)
        self.rows = {"self" if "self" in self.selected else "me": ("个人", "收藏夹")}
        for row in [*active, *config.get("watch_paused", [])]:
            key = row["chat_id"]
            if key in ("me", "self"):
                self.rows = {key: ("个人", "收藏夹"), **{
                    k: v for k, v in self.rows.items() if k not in ("me", "self")}}
            else:
                self.rows[key] = ("已配置", str(key))
        self.client = None
        self.task = None
        self.closed = self.saved = self.saving = False
        root = self.root = tk.Tk()
        root.withdraw()
        root.title("Telegram 监控设置")
        root.configure(bg="#ffffff", padx=22, pady=16)
        root.option_add("*Font", ("Microsoft YaHei UI", 10))
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        root.bind("<Escape>", self.cancel)
        if Path("launcher/claude.ico").exists():
            root.iconbitmap("launcher/claude.ico")

        def bar():
            frame = tk.Frame(root, bg="white")
            frame.pack(fill="x", pady=4)
            return frame

        def button(parent, label, callback, primary=False):
            widget = tk.Button(parent, text=label, command=callback, relief="flat",
                               fg="white" if primary else "#22211e", padx=14, pady=5,
                               bg="#bd512e" if primary else "#efeee9", cursor="hand2")
            widget.pack(side="right", padx=(8, 0))
            return widget

        top = bar()
        tk.Label(top, text="监控目标", font=("Microsoft YaHei UI", 16, "bold"),
                 bg="white", fg="#22211e").pack(side="left")
        self.count = tk.Label(top, bg="white", fg="#a44827")
        self.count.pack(side="left", padx=12)
        self.only = tk.BooleanVar()
        tk.Checkbutton(top, text="只看已选", bg="white", variable=self.only,
                       command=self.render).pack(side="right")
        tk.Label(root, text="新目标从保存后的消息开始。取消勾选会保留进度，再次勾选时继续。",
                 bg="white", fg="#5f5d59", anchor="w").pack(fill="x", pady=(0, 8))
        search = bar()
        self.refresh = button(search, "刷新列表", lambda: self.begin(self.load))
        self.add = button(search, "添加频道", lambda: self.begin(self.resolve))
        self.query = tk.StringVar()
        self.query.trace_add("write", lambda *_: self.render())
        entry = ttk.Entry(search, textvariable=self.query)
        entry.pack(side="left", fill="x", expand=True, ipady=4)
        entry.bind("<Return>", lambda _: self.begin(self.resolve))
        tk.Label(root, text="搜索名称，或输入 @频道用户名、频道 ID 后点击添加频道",
                 bg="white", fg="#6a6762", anchor="w").pack(fill="x", pady=(0, 8))
        body = tk.Frame(root)
        body.pack(fill="both", expand=True)
        style = ttk.Style()
        style.configure("Treeview", font=("Microsoft YaHei UI", 10),
                        rowheight=max(28, int(root.winfo_fpixels("0.30i"))))
        self.list = ttk.Treeview(body, columns=("check", "type", "title"),
                                 show="headings", selectmode="browse", height=9)
        for key, name, width in (("check", "监控", 68), ("type", "类别", 84), ("title", "名称", 390)):
            self.list.heading(key, text=name)
            self.list.column(key, width=width, stretch=key == "title",
                             anchor="w" if key == "title" else "center")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.list.yview)
        self.list.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.list.pack(fill="both", expand=True)
        self.list.tag_configure("on", foreground="#994124", background="#fff4ec")
        self.list.bind("<ButtonRelease-1>", lambda e: self.toggle(self.list.identify_row(e.y)))
        self.list.bind("<space>", lambda _: self.toggle(self.list.focus()))
        self.status = tk.Label(root, bg="white", fg="#5f5d59", anchor="w")
        self.status.pack(fill="x", pady=6)
        footer = bar()
        self.save = button(footer, "保存设置", lambda: self.begin(self.apply), True)
        button(footer, "取消", self.cancel)
        tk.Label(footer, text="检查间隔（秒）", bg="white").pack(side="left")
        self.seconds = tk.StringVar(value=str(config.get("watch_interval_seconds", 15)))
        self.interval = ttk.Spinbox(footer, textvariable=self.seconds, from_=5, to=86400, width=7)
        self.interval.pack(side="left", ipady=3)
        self.render()
        root.update_idletasks()
        width, height = root.winfo_reqwidth(), root.winfo_reqheight()
        height = min(height, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}+{max(0,(root.winfo_screenwidth()-width)//2)}"
                      f"+{max(0,(root.winfo_screenheight()-height)//2)}")
        root.minsize(500, 370)
        root.deiconify()
        root.lift()

    def render(self):
        query = self.query.get().strip().casefold()
        self.list.delete(*self.list.get_children())
        self.visible = {}
        for key, (kind, title) in self.rows.items():
            if self.only.get() and key not in self.selected:
                continue
            if query and query not in f"{title} {key}".casefold():
                continue
            iid = self.list.insert("", "end")
            self.visible[iid] = key
            self.paint(iid, key)
        self.count.configure(text=f"已选 {len(self.selected)} 项")

    def paint(self, iid, key):
        checked = key in self.selected
        self.list.item(iid, values=("✓" if checked else "□", *self.rows[key]),
                       tags=("on",) if checked else ())

    def toggle(self, iid):
        if iid not in self.visible or self.saving:
            return
        key = self.visible[iid]
        if key in self.selected:
            self.selected.pop(key)
        else:
            self.selected[key] = None
        if self.only.get():
            self.render()
        else:
            self.paint(iid, key)
            self.count.configure(text=f"已选 {len(self.selected)} 项")

    def cancel(self, event=None):
        self.closed = True

    def begin(self, operation):
        if self.task is not None:
            return
        self.saving = operation == self.apply
        self.status.configure(text="正在核对消息进度…" if self.saving else "正在读取频道和群组…",
                              fg="#5f5d59")
        for widget in (self.refresh, self.save, self.add, self.interval):
            widget.configure(state="disabled")
        self.task = asyncio.create_task(self.perform(operation))

    async def perform(self, operation):
        try:
            await asyncio.wait_for(operation(), 120)
        except Exception as exc:
            msg = str(exc) if type(exc) is SettingsError else "操作未完成，请检查网络、账号及频道访问权限。"
            self.status.configure(text=msg, fg="#b9372e")
        finally:
            for widget in (self.refresh, self.save, self.add, self.interval):
                widget.configure(state="normal")
            self.saving = False
            self.task = None

    async def connect(self):
        if self.client is not None:
            return
        folder = Path(self.app.session_file_path)
        if not (folder / login.SESSION_FILE).is_file():
            raise SettingsError("请先在主窗口点击「账号登录」，再读取频道。")
        try:
            self.client = await login.open_saved(self.app, folder)
        except login.EXPIRED:
            raise SettingsError("会话已失效，请先在主窗口重新登录。") from None

    def record(self, chat):
        kind = KINDS.get(chat.type.name)
        if kind is None:
            return None
        username = f"@{chat.username}" if chat.username else ""
        key = next((k for k in self.rows if str(k) == str(chat.id) or
                    (username and str(k).lower() == username.lower())), chat.id)
        self.rows[key] = (kind, f"{chat.title or chat.id}   {username}".rstrip())
        return key

    async def load(self):
        await self.connect()
        async for chats in dialog_pages(self.client):
            for chat in chats:
                self.record(chat)
            self.render()
            self.status.configure(text=f"正在读取频道和群组，已有 {len(self.rows)} 个可选目标…")
        self.status.configure(text=f"已加载 {len(self.rows)} 个可选目标，单击列表行勾选或取消。")

    async def resolve(self):
        text = self.query.get().strip()
        if not re.fullmatch(r"@[A-Za-z0-9_]+|-[0-9]+", text):
            raise SettingsError("请输入 @频道用户名或负数频道 ID。")
        await self.connect()
        key = self.record(await self.client.get_chat(int(text) if text.startswith("-") else text))
        if key is None:
            raise SettingsError("请选择频道或群组。")
        self.selected[key] = None
        self.only.set(True)
        self.query.set("")
        self.status.configure(text="已勾选目标，保存后生效。")

    async def apply(self):
        from tkinter import messagebox
        if not self.selected and not messagebox.askyesno(
                "关闭自动监控", "未选择目标。保存后只保留手动下载，确认继续？", parent=self.root):
            return
        if not self.seconds.get().isascii() or not self.seconds.get().isdigit():
            raise SettingsError("检查间隔应为整数。")
        try:
            result = await prepare_config(self.raw, list(self.selected), int(self.seconds.get()), self.client)
            if not self.closed:
                commit_config(self.path, self.raw, result)
                self.saved = self.closed = True
        except ValueError as exc:
            if type(exc) is ValueError:
                raise SettingsError(str(exc)) from None
            raise

    async def run(self):
        self.begin(self.load)
        try:
            while not self.closed:
                self.root.update()
                await asyncio.sleep(0.04)
        finally:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            self.root.destroy()
            if self.client:
                await self.client.stop()
        return 0 if self.saved else login.CANCELLED


class SettingsError(ValueError):
    pass


def run_settings(app):
    try:
        app.load_config()
        return app.loop.run_until_complete(WatchDialog(app).run())
    except Exception as exc:
        print("Watch settings:", type(exc).__name__)
        return login.CONFIG_ERROR
