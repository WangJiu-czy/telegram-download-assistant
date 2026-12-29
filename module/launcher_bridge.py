"""Local Windows launcher control. No sockets, secrets or filenames in telemetry."""
import asyncio
import mmap
import os
import struct
import time
from dataclasses import dataclass

from module import download_stat as stats

CHANNEL = r"Local\TelegramMediaDownloader_Control_v1"
# One command byte, three padding bytes, then 14 little-endian unsigned integers.
FRAME = struct.Struct("<14I")

# Separate single-producer mailbox, shared only with the desktop launcher.
# Byte 0: idle (0), submitted (1), processing (2). UTF-8 status and input
# are NUL terminated. Publish state changes last, clear consumed URLs promptly.
MANUAL_CHANNEL = r"Local\TelegramMediaDownloader_Manual_v1"
INPUT_OFFSET = 512
MAILBOX_SIZE = 8192


@dataclass
class ManualRequest:
    text: str
    status: str = "正在排队，等待解析…"
    done: bool = False


def poll_manual(box, pending, queue, paused):
    if pending is None:
        if box[0] != 1:
            return None
        raw = box[INPUT_OFFSET:].split(b"\0", 1)[0]
        box[INPUT_OFFSET:] = bytes(MAILBOX_SIZE - INPUT_OFFSET)
        pending = ManualRequest(raw.decode("utf-8", errors="replace"))
        queue.links.put_nowait(pending)
    status = "已暂停，继续下载后处理" if paused and not pending.done else pending.status
    box[1:INPUT_OFFSET] = status.encode("utf-8")[:INPUT_OFFSET - 2].ljust(INPUT_OFFSET - 1, b"\0")
    box[0] = 0 if pending.done else 2
    return None if pending.done else pending


def apply_profile(app):
    profiles = {"quiet": (1, 2, 2), "fast": (4, 4, 10)}
    values = profiles.get(os.environ.get("TDL_LAUNCH_PROFILE"))
    if values and app.config.get("download_engine") == "v2":
        app.max_download_task, lanes, limit = values
        return lanes, limit
    return app.config.get("v2_lanes", 4), app.config.get("v2_max_requests", 8)


async def supervise(app, queue, engine, watcher):
    task = asyncio.create_task(watcher)
    try:
        with mmap.mmap(-1, 64, tagname=CHANNEL) as channel, \
                mmap.mmap(-1, MAILBOX_SIZE, tagname=MANUAL_CHANNEL) as box:
            channel[:] = bytes(64)
            box[:] = bytes(MAILBOX_SIZE)
            pending = None
            while not task.done():
                command = channel[0]
                if command:
                    channel[0] = 0
                if command == 3:
                    break
                if command in (1, 2):
                    stats.set_download_state(stats.DownloadState.StopDownload if command == 1
                                             else stats.DownloadState.Downloading)
                paused = stats.get_download_state() is stats.DownloadState.StopDownload
                pending = poll_manual(box, pending, queue, paused)
                speed = engine.recent_speed() if engine else stats.recent_speed()
                now = time.monotonic()
                idle = int(now - engine.last_progress) if engine and engine.active else 0
                wait = max(0, int(engine.cooldown - now)) if engine else 0
                if paused:
                    speed = 0
                FRAME.pack_into(channel, 4, os.getpid(), 2 if paused else 1, speed,
                                len(engine.active) if engine else queue._active_main,
                                queue.main.qsize() + queue.links.qsize(), len(queue.backfill),
                                app.total_download_task, int(app.web_port), app.max_download_task,
                                engine.lanes if engine else 0, int(time.time()),
                                engine.transferred >> 20 if engine else 0, idle, wait)
                await asyncio.wait([task], timeout=0.5)
            if task.done():
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
