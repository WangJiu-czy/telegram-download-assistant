"""Local Telegram account verification for the Windows launcher."""
import asyncio
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from pyrogram import errors, types

from module.pyrogram_extension import HookClient

# Exit codes are consumed by launcher/src/main.rs. Never pass credentials via IPC.
CANCELLED, CONFIG_ERROR, NETWORK_ERROR, LOGIN_ERROR = 11, 12, 13, 14
SESSION_NAME = "media_downloader"
SESSION_FILE = SESSION_NAME + ".session"


class LoginRequired(Exception):
    """Incomplete local session."""


class LoginCancelled(Exception):
    """The user dismissed the local prompt."""


class DesktopClient(HookClient):
    async def authorize(self):
        # HookClient.start() disconnects on this exception. Never read stdin.
        raise LoginRequired()


EXPIRED = (LoginRequired, errors.AuthKeyUnregistered, errors.AuthKeyInvalid,
           errors.SessionExpired, errors.SessionRevoked, errors.AuthKeyDuplicated)


def make_client(app, folder):
    return DesktopClient(SESSION_NAME, api_id=app.api_id, api_hash=app.api_hash,
                         proxy=app.proxy, workdir=folder, start_timeout=app.start_timeout,
                         no_updates=True)


async def close_client(client):
    if client.is_initialized:
        await client.stop()
    elif client.is_connected:
        await client.disconnect()
    elif client.is_connected is None:
        # connect() can fail after SQLite opens but before is_connected is set.
        if getattr(client.session, "connection", None) is not None:
            await client.session.stop()
        if getattr(client.storage, "conn", None) is not None:
            await client.storage.close()


async def open_saved(app, folder):
    client = make_client(app, folder)
    try:
        return await asyncio.wait_for(client.start(), 65)
    except BaseException:
        await close_client(client)
        raise


async def desktop_session(app, login_only):
    """Reuse an authorized session. Stage replacements until Telegram verifies them."""
    folder = Path(app.session_file_path)
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / SESSION_FILE
    if path.is_file():
        try:
            client = await open_saved(app, folder)
        except EXPIRED:
            pass
        else:
            if login_only:
                await client.stop()
                return None
            return client

    with TemporaryDirectory(prefix="login-", dir=folder) as staging:
        client = make_client(app, staging)
        try:
            await show_login(client, path.exists())
            await asyncio.wait_for(client.get_me(), 30)
            await client.storage.save()
        finally:
            await close_client(client)
        os.replace(Path(staging) / SESSION_FILE, path)
    if not login_only:
        return await open_saved(app, folder)
    return None


DELIVERY = {
    "APP": "Telegram 应用", "SMS": "手机短信", "CALL": "语音电话",
    "FLASH_CALL": "闪拨电话", "MISSED_CALL": "未接来电", "EMAIL_CODE": "邮箱",
    "FRAGMENT_SMS": "Fragment", "SMS_PHRASE": "手机短信", "SMS_WORD": "手机短信",
}


async def authenticate(client, prompt, expired):
    """Request a code only after the user explicitly submits a phone number."""
    error = "原会话已失效，请重新登录。" if expired else ""
    while True:
        number = await prompt("手机号", "请输入包含国家或地区代码的手机号，例如 +86…",
                              "发送验证码", error)
        number = re.sub(r"[\s()-]", "", number)
        if not re.fullmatch(r"\+?[1-9][0-9]{5,14}", number):
            error = "请检查号码及国家或地区代码。"
            continue
        if not client.is_connected:
            await asyncio.wait_for(client.connect(), 65)
        try:
            sent = await asyncio.wait_for(client.send_code(number), 60)
        except errors.PhoneNumberInvalid:
            error = "Telegram 无法识别此号码，请检查后重试。"
            continue

        via = DELIVERY.get(sent.type.name, "Telegram 指定的渠道")
        error = ""
        while True:
            code = await prompt("验证码", f"请查看{via}，输入收到的验证码。", "验证登录", error)
            try:
                user = await asyncio.wait_for(
                    client.sign_in(number, sent.phone_code_hash, code.strip()), 45)
            except (errors.PhoneCodeInvalid, errors.PhoneCodeEmpty):
                error = "验证码有误，请重新输入。"
                continue
            except (errors.PhoneCodeExpired, errors.PhoneHashExpired, errors.PhoneCodeHashEmpty):
                error = "验证码已过期，请重新获取。"
                break
            except errors.SessionPasswordNeeded:
                error = ""
                while True:
                    password = await prompt("两步验证密码", "该账号已开启 Telegram 两步验证。",
                                            "登录", error)
                    try:
                        return await asyncio.wait_for(client.check_password(password), 45)
                    except errors.PasswordHashInvalid:
                        error = "密码有误，请重新输入。"
            if isinstance(user, types.User):
                return user
            error = "此号码尚未注册，请先在 Telegram 官方应用注册。"
            break


def error_text(exc):
    if isinstance(exc, errors.FloodWait):
        return f"操作过于频繁，请等待 {exc.value} 秒再试。"
    if isinstance(exc, (errors.PhoneNumberFlood, errors.PhonePasswordFlood)):
        return "操作过于频繁，请稍后再试。"
    if isinstance(exc, errors.PhoneNumberBanned):
        return "Telegram 已限制此号码，请在官方应用检查账号。"
    if isinstance(exc, (errors.ApiIdInvalid, errors.ApiIdPublishedFlood)):
        return "请检查 config.yaml 中的 api_id 和 api_hash。"
    if isinstance(exc, (OSError, asyncio.TimeoutError)):
        return "无法连接 Telegram，请检查网络和代理后重试。"
    return "登录未完成，请检查账号及 Telegram 客户端提示后重试。"


class LoginDialog:
    """Tk and Pyrogram run on the same thread. Inputs stay in this process."""
    def __init__(self):
        import tkinter as tk

        root = self.root = tk.Tk()
        root.withdraw()
        root.title("Telegram 账号登录")
        root.resizable(False, False)
        root.configure(bg="#ffffff", padx=26, pady=20)
        icon = Path("launcher/claude.ico")
        if icon.exists():
            root.iconbitmap(str(icon))
        self.cancelled = False
        self.answer = None
        root.protocol("WM_DELETE_WINDOW", self.cancel)
        root.bind("<Escape>", self.cancel)
        root.bind("<Return>", self.submit)

        def label(size, color, weight="normal"):
            item = tk.Label(root, anchor="w", justify="left", bg="white", fg=color,
                            font=("Microsoft YaHei UI", size, weight))
            item.pack(fill="x")
            return item

        self.heading = label(16, "#22211e", "bold")
        self.hint = label(10, "#5f5d59")
        self.entry = tk.Entry(root, font=("Microsoft YaHei UI", 14), width=31,
                              highlightthickness=1, highlightcolor="#bd512e",
                              highlightbackground="#d9d6cf", relief="flat")
        self.entry.pack(fill="x", ipady=7, pady=(16, 6))
        self.message = label(10, "#b9372e")
        actions = tk.Frame(root, bg="white")
        actions.pack(fill="x", pady=(16, 0))
        style = dict(font=("Microsoft YaHei UI", 10), width=12, pady=6,
                     relief="flat", cursor="hand2")
        self.next = tk.Button(actions, command=self.submit, bg="#bd512e",
                              fg="white", activebackground="#a44827",
                              activeforeground="white", **style)
        self.next.pack(side="right")
        tk.Button(actions, text="取消", command=self.cancel, bg="#f1efeb",
                  fg="#22211e", **style).pack(side="right", padx=10)

    def cancel(self, event=None):
        self.cancelled = True

    def submit(self, event=None):
        if self.answer is None or self.answer.done():
            return
        value = self.entry.get()
        if not value.strip():
            self.message.configure(text="请填写后继续。")
            return
        self.entry.delete(0, "end")
        self.entry.configure(state="disabled")
        self.next.configure(state="disabled", text="请稍候…")
        self.message.configure(text="正在连接 Telegram…", fg="#5f5d59")
        self.answer.set_result(value)

    async def prompt(self, field, hint, action, error):
        self.heading.configure(text=field)
        self.hint.configure(text=hint)
        self.message.configure(text=error, fg="#b9372e")
        self.entry.configure(state="normal", show="" if field == "手机号" else "●")
        self.next.configure(text=action, state="normal")
        self.answer = asyncio.get_running_loop().create_future()
        if self.root.state() == "withdrawn":
            self.root.update_idletasks()
            x = (self.root.winfo_screenwidth() - self.root.winfo_reqwidth()) // 2
            y = (self.root.winfo_screenheight() - self.root.winfo_reqheight()) // 2
            self.root.geometry(f"+{max(0, x)}+{max(0, y)}")
            self.root.deiconify()
            self.root.lift()
        self.entry.focus_set()
        return await self.answer


async def show_login(client, expired):
    from tkinter import messagebox

    dialog = LoginDialog()
    task = asyncio.create_task(authenticate(client, dialog.prompt, expired))
    try:
        while not task.done():
            dialog.root.update()
            if dialog.cancelled:
                raise LoginCancelled()
            await asyncio.sleep(0.025)
        try:
            task.result()
        except Exception as exc:
            messagebox.showerror("Telegram 登录", error_text(exc), parent=dialog.root)
            raise
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        dialog.root.destroy()
