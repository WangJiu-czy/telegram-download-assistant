"""Run against a temporary simulated downloader, never use a real Telegram session."""
import ctypes as c
import mmap, pathlib, shutil, struct, subprocess, tempfile, time, sys, os
from ctypes import wintypes as w
from pathlib import Path

u=c.windll.user32
k=c.windll.kernel32
u.FindWindowW.restype=w.HWND
u.GetDlgItem.restype=w.HWND
u.SendMessageW.argtypes=[w.HWND,w.UINT,w.WPARAM,w.LPARAM]
u.GetDlgItem.argtypes=[w.HWND,c.c_int]
k.OpenFileMappingW.restype=w.HANDLE
k.OpenMutexW.restype=w.HANDLE
root=Path(__file__).resolve().parents[1]
name="TDL_Rust_Launcher_v1"
channel=r"Local\TelegramMediaDownloader_Control_v1"
manual=r"Local\TelegramMediaDownloader_Manual_v1"
def wait(fn,timeout=35):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        value=fn()
        if value:
            return value
        time.sleep(.15)
    raise TimeoutError(fn)
def run(folder):
    def launch():
        global p,h
        settings=subprocess.STARTUPINFO()
        settings.dwFlags=subprocess.STARTF_USESHOWWINDOW
        settings.wShowWindow=0
        p=subprocess.Popen([folder/"test.exe"],startupinfo=settings)
        h=wait(lambda:u.FindWindowW(name,None))
        pid=w.DWORD()
        u.GetWindowThreadProcessId(h,c.byref(pid))
        assert pid.value==p.pid
    def click(i):
        b=u.GetDlgItem(h,100+i)
        assert b and u.IsWindowEnabled(b), i
        u.SendMessageW(b,0xf5,0,0)
    def state():
        handle=k.OpenFileMappingW(4,0,channel)
        if not handle:return None
        k.CloseHandle(w.HANDLE(handle))
        with mmap.mmap(-1,64,tagname=channel) as m:
            return struct.unpack_from("<11I",m,4)
    def submit(text):
        edit=u.GetDlgItem(h,110)
        value=c.create_unicode_buffer(text)
        assert edit and u.SendMessageW(edit,12,0,c.addressof(value))
        click(9)
        assert not u.IsWindowEnabled(u.GetDlgItem(h,109))
    def result():
        with mmap.mmap(-1,8192,tagname=manual) as m:
            if m[0]==0:
                assert not any(m[512:])
                return m[1:512].split(b"\0",1)[0].decode()
    launch()
    try:
        account=u.GetDlgItem(h,111)
        settings=u.GetDlgItem(h,112)
        assert account and settings
        def account_text():
            buf=c.create_unicode_buffer(48)
            u.SendMessageW(account,13,len(buf),c.addressof(buf))
            return buf.value
        assert account_text()=="账号登录"
        u.SendMessageW(account,0xf5,0,0)
        wait(lambda:account_text()=="已登录")
        assert (folder/"login-only").exists() and not state()
        u.SendMessageW(settings,0xf5,0,0)
        wait(lambda:(folder/"watch-only").exists())
        wait(lambda:u.IsWindowEnabled(u.GetDlgItem(h,100)))
        assert not state()
        print("login and settings without a session or download",flush=True)
        click(5)
        assert (folder/"launcher/profile.txt").read_text()=="fast"
        submit("https://t.me/c/123/88?single\r\nt.me/test_name/9")
        frame=wait(lambda:state() or False)
        assert frame[8:10]==(4,4),frame
        print("start",frame,flush=True)
        wait(lambda:result()=="已下载 2")
        wait(lambda:u.IsWindowEnabled(u.GetDlgItem(h,109)))
        submit("t.me/+invalid")
        wait(lambda:"无效" in (result() or ""))
        print("manual auto-start, batch, invalid link",flush=True)
        wait(lambda:u.IsWindowEnabled(u.GetDlgItem(h,101)))
        click(1)
        wait(lambda:state()[1]==2)
        wait(lambda:not u.IsWindowEnabled(u.GetDlgItem(h,109)))
        print("paused",flush=True)
        u.SendMessageW(h,16,0,0)
        p.wait(5)
        assert state()[1]==2
        launch()
        click(1)
        wait(lambda:state()[1]==1)
        wait(lambda:u.IsWindowEnabled(u.GetDlgItem(h,109)))
        print("reattach + resume",flush=True)
        (folder/"watch-only").unlink()
        settings=u.GetDlgItem(h,112)
        assert u.IsWindowEnabled(settings)
        u.PostMessageW(settings,0xf5,0,0)
        def confirm():
            win=u.GetLastActivePopup(h)
            return win and win!=h and u.GetDlgItem(win,6)
        yes=wait(confirm)
        u.SendMessageW(yes,0xf5,0,0)
        wait(lambda:(folder/"watch-only").exists())
        wait(lambda:(folder/"resumed").exists())
        wait(lambda:state() and state()[1]==1 and u.IsWindowEnabled(u.GetDlgItem(h,102)))
        print("safe stop + settings + automatic restart",flush=True)
        click(2)
        wait(lambda:(folder/"stopped-again").exists())
        wait(lambda:not state())
        print("clean stop",flush=True)
    finally:
        if p.poll() is None:
            u.SendMessageW(h,16,0,0)
            p.wait(5)
        if (folder/"log/launcher.log").exists():print((folder/"log/launcher.log").read_text(encoding="utf8")[-500:])
        if state():
            with mmap.mmap(-1,64,tagname=channel) as m:m[0]=3
        time.sleep(1)

if __name__=="__main__":
    if u.FindWindowW(name,None) or k.OpenMutexW(0x100000,0,r"Local\TelegramMediaDownloader_single_instance") or k.OpenFileMappingW(4,0,channel):
        raise SystemExit("Close launcher and downloader before testing")
    with tempfile.TemporaryDirectory(dir=root/"temp") as tmp:
        folder=Path(tmp)
        for sub in ["launcher","sessions",".venv/Scripts"]:(folder/sub).mkdir(parents=True)
        for sub in [".venv/Scripts/python.exe",".venv/pyvenv.cfg"]:shutil.copy(root/sub,folder/sub)
        (folder/"config.yaml").touch()
        shutil.copy(root/"launcher/target/release/tg-launcher.exe",folder/"test.exe")
        (folder/"media_downloader.py").write_text(f"""
import asyncio,sys
sys.path[:0]=[{str(root)!r},{str(root/'.venv/Lib/site-packages')!r}]
from pathlib import Path
if sys.argv[1:] == ["--login"]:
    Path("login-only").touch()
    sys.exit(0)
if sys.argv[1:] == ["--watch"]:
    Path("watch-only").touch()
    sys.exit(11)
assert sys.argv[1:] == ["--desktop"]
from types import SimpleNamespace
from module.launcher_bridge import supervise,apply_profile
from unittest.mock import AsyncMock
import media_downloader as d
app=SimpleNamespace(config={{'download_engine':'v2'}},web_port=5000,total_download_task=7)
lanes,limit=apply_profile(app)
assert limit==10 and app.config=={{'download_engine':'v2'}}
async def main():
    resumed = Path('stopped').exists()
    if resumed: Path('resumed').touch()
    d.queue=d.DownloadQueue()
    d.app.media_types=['video']
    d.download_media=AsyncMock(return_value=(d.DownloadStatus.SuccessDownload,None))
    def get_message(peer,mid):
        assert (peer,mid) in [(-100123,88),('test_name',9)]
        return SimpleNamespace(chat=SimpleNamespace(id=-100123),id=mid,empty=False,
                               video=True,media_group_id=None,has_protected_content=True)
    client=SimpleNamespace(get_messages=AsyncMock(side_effect=get_message))
    worker=asyncio.create_task(d.worker(client,links_only=True))
    await supervise(app,d.queue,SimpleNamespace(active={{1,2}},lanes=lanes,transferred=0,last_progress=0,cooldown=0,recent_speed=lambda:0),asyncio.sleep(90))
    worker.cancel()
    await asyncio.gather(worker,return_exceptions=True)
    assert d.download_media.await_count==(0 if resumed else 2)
    Path('stopped-again' if resumed else 'stopped').touch()
asyncio.run(main())
""",encoding="utf8")
        run(folder)
