"""Read-only Saved Messages benchmark. No queue changes or production output."""
import asyncio
import hashlib
import sys
import tempfile
import time
from pathlib import Path

from pyrogram.file_id import FileId
import media_downloader as md
from module.telegram_session import get_session


async def benchmark(client, mid, count, modes):
    if not await client.connect():
        await client.disconnect()
        raise RuntimeError("Existing login required")
    try:
        client.me = await client.get_me()
        if mid == 0:
            candidates = [m async for m in client.get_chat_history("me", limit=150)
                          if m.video and 32*1048576 <= m.video.file_size <= count*1048576]
            msg = min(candidates, key=lambda m: m.video.file_size)
            mid = msg.id
            print("auto selected", mid, flush=True)
        else:
            msg = await client.get_messages("me", mid)
        media = msg.video or msg.document
        fid = FileId.decode(media.file_id)
        size = min(media.file_size, count * 1048576)
        await get_session(client, fid.dc_id)
        print("dc", fid.dc_id, "sample", size, flush=True)
        hashes = set()
        for mode in modes:
            with tempfile.TemporaryDirectory(dir="temp") as folder:
                path = Path(folder) / "sample"
                if mode == "resume":
                    md.app.save_path = folder
                    path = Path((await md._get_media_meta("me", msg, media, "video" if msg.video else "document"))[0])
                start = time.monotonic()
                if mode == "old":
                    with path.open("wb") as f:
                        async for block in client.get_file(fid, media.file_size, limit=count):
                            f.write(block)
                elif mode == "resume":
                    from module.engine_v2 import Engine
                    assert size == media.file_size
                    async def interrupt(done, total):
                        if done >= 4 * 1048576:
                            raise InterruptedError("simulated interruption")
                    try:
                        await Engine(folder, lanes=1).download(client, media, path, mid, interrupt)
                    except InterruptedError:
                        print("stopped after 4 MiB", flush=True)
                    else:
                        raise AssertionError("interruption not reached")
                    md.engine = Engine(folder)
                    md.app.save_path = folder
                    md.app.hide_file_name = True
                    status, output = await md.download_media(client, msg, md.app.media_types,
                                                             md.app.file_formats, md.TaskNode("me"))
                    assert status == md.DownloadStatus.SuccessDownload, status
                    path = Path(output)
                else:
                    from module.engine_v2 import Engine
                    engine = Engine(folder, lanes=int(mode), threshold=0)
                    await engine.download(client, media, path, mid, sample=size)
                elapsed = time.monotonic() - start
                assert path.stat().st_size == size
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                hashes.add(digest)
                print(mode, round(elapsed, 2), "sec", round(size/elapsed/1024), "KiB/s", digest[:16], flush=True)
                assert len(hashes) == 1
    finally:
        for session in client.media_sessions.values():
            await session.stop()
        await client.disconnect()


if __name__ == "__main__":
    if not md._acquire_single_instance():
        raise SystemExit("Downloader active")
    md.app.load_config()
    c = md.HookClient("media_downloader", api_id=md.app.api_id, api_hash=md.app.api_hash,
                      proxy=md.app.proxy, workdir=md.app.session_file_path, no_updates=True)
    md.app.loop.run_until_complete(asyncio.wait_for(benchmark(
        c, int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]), 600))
