import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pyrogram import raw
from pyrogram.errors import FileReferenceExpired, FloodWait
from pyrogram.file_id import FileId, FileType

from module.engine_v2 import BLOCK, Engine, SlowTransfer
import media_downloader as md


def media(ref=b"fresh", uid="a"):
    fid = FileId(file_type=FileType.DOCUMENT, dc_id=5, media_id=1,
                 access_hash=2, file_reference=ref)
    return SimpleNamespace(file_id=fid.encode(), file_unique_id=uid, file_size=3*BLOCK+1)


def block(idx):
    return bytes([idx+1]) * (BLOCK if idx < 3 else 1)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "final"
        self.engine = Engine(folder.name, threshold=0, limit=2)

    async def test_parallel_global_limit_and_order(self):
        running = peak = 0

        async def invoke(query, **kwargs):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01 if query.offset == 0 else 0)
            running -= 1
            return raw.types.upload.File(type=raw.types.storage.FileUnknown(), mtime=0,
                                         bytes=block(query.offset // BLOCK))

        session = SimpleNamespace(invoke=invoke)
        paths = [self.path.with_suffix("." + str(i)) for i in range(3)]
        with patch("module.engine_v2.get_session", AsyncMock(return_value=session)):
            await asyncio.gather(*(self.engine.download(None, media(), p, i) for i,p in enumerate(paths)))
        self.assertEqual(peak, 2)
        for path in paths:
            self.assertEqual(path.read_bytes(), b"".join(map(block, range(4))))

    async def interrupt(self):
        async def progress(done, total):
            if done >= 2 * BLOCK:
                raise asyncio.CancelledError()
        self.engine.lanes = 1
        self.engine._fetch = AsyncMock(side_effect=lambda *args, **kwargs: block(args[-1]))
        with self.assertRaises(asyncio.CancelledError):
            await self.engine.download(None, media(), self.path, 1, progress)
        self.assertFalse(self.path.exists())

    async def test_restart_rechecks_corruption(self):
        await self.interrupt()
        with next(self.path.parent.glob("*.part")).open("r+b") as f:
            f.write(b"!")
        engine = Engine(self.path.parent)
        engine._fetch = AsyncMock(side_effect=lambda *args, **kwargs: block(args[-1]))
        await engine.download(None, media(b"renewed"), self.path, 1)
        self.assertEqual([a.args[-1] for a in engine._fetch.await_args_list], [0,2,3])
        self.assertEqual(self.path.read_bytes(), b"".join(map(block, range(4))))
        with sqlite3.connect(engine.db) as db:
            self.assertEqual(db.execute("SELECT state FROM jobs").fetchone(), ("done",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM blocks").fetchone(), (0,))
        db.close()

    async def test_different_media_never_reuses_bytes(self):
        await self.interrupt()
        self.engine._fetch.reset_mock()
        await self.engine.download(None, media(uid="b"), self.path, 1)
        self.assertEqual(self.engine._fetch.await_count, 4)

    async def test_bounded_retries(self):
        self.engine.lanes = 1
        self.engine._fetch = AsyncMock(return_value=b"")
        with self.assertRaises(SlowTransfer):
            await self.engine.download(None, media(), self.path, 1)
        self.assertEqual(self.engine._fetch.await_count, 3)
        self.assertFalse(self.path.exists())

    async def test_flood_wait(self):
        session = SimpleNamespace(invoke=AsyncMock(side_effect=FloodWait(4)))
        with patch("module.engine_v2.get_session", AsyncMock(return_value=session)):
            with self.assertRaises(FloodWait):
                await self.engine.download(None, media(), self.path, 1)
        self.assertEqual(session.invoke.await_count, 1)
        self.assertGreater(self.engine.cooldown, 0)

    async def test_real_entry_refresh(self):
        self.engine.lanes = 1
        client = md.HookClient("test", in_memory=True, api_id=123, api_hash="test")
        def message(ref):
            return SimpleNamespace(id=123, document=media(ref))
        stale, fresh = message(b"old"), message(b"new")
        self.engine._fetch = AsyncMock(side_effect=[block(0), FileReferenceExpired(),
                                                   block(1), block(2), block(3)])
        with patch.object(md, "engine", self.engine), patch.object(md, "RETRY_TIME_OUT", 0), \
             patch.object(md, "fetch_message", AsyncMock(side_effect=[stale, fresh])), \
             patch.object(md, "_get_media_meta", AsyncMock(return_value=(str(self.path), "", "bin"))):
            status, _ = await md.download_media(client, stale, ["document"],
                                                 {"document":["all"]}, md.TaskNode(123))
        self.assertEqual(status, md.DownloadStatus.SuccessDownload)
        self.assertEqual([a.args[-1] for a in self.engine._fetch.await_args_list], [0,1,1,2,3])

    async def test_retry_schedule_survives_restart(self):
        self.engine.retry_delay("me", 3, 60)
        restored = Engine(self.path.parent)
        self.assertGreater(restored.retry_delay("me", 3), 50)
        self.assertEqual(restored.retry_delay("other", 3), 0)
        restored.clear_retry("me", 3)
        self.assertEqual(self.engine.retry_delay("me", 3), 0)

    async def test_idle_only_reconnect(self):
        client = md.HookClient("test", in_memory=True, api_id=123, api_hash="test")
        old = SimpleNamespace(results={1: True}, stop=AsyncMock())
        client.media_sessions[5] = old
        self.engine.reset_needed.add((client, 5))
        with patch("module.engine_v2.get_session", AsyncMock()):
            await self.engine._connection(client, 5)
            old.stop.assert_not_called()
            old.results.clear()
            await self.engine._connection(client, 5)
            old.stop.assert_awaited_once()
            self.assertNotIn(5, client.media_sessions)

    async def test_destination_collision(self):
        self.engine._fetch = AsyncMock(side_effect=lambda *args, **kwargs: block(args[-1]))
        async def progress(done, size):
            if done == size:
                self.path.write_bytes(b"other file")
        with self.assertRaises(FileExistsError):
            await self.engine.download(None, media(), self.path, 1, progress)
        self.assertEqual(self.path.read_bytes(), b"other file")

    async def test_dc_timeout_drains_before_reconnect(self):
        session = SimpleNamespace(invoke=AsyncMock(side_effect=asyncio.TimeoutError()))
        with patch("module.engine_v2.get_session", AsyncMock(return_value=session)):
            with self.assertRaises(asyncio.TimeoutError):
                await self.engine._fetch(None, 5, None, 0)
        self.assertEqual(session.invoke.await_args.kwargs["timeout"], 40)
        self.assertIn((None, 5), self.engine.reset_needed)
        self.assertFalse(self.engine.draining)

    async def test_transfer_meter_excludes_resumed_bytes(self):
        await self.interrupt()
        await self.engine.download(None, media(), self.path, 1)
        self.assertEqual(self.engine.transferred, 3*BLOCK+1)
        self.assertEqual(self.engine.recent_speed(), 0)

    async def test_throttle_survives_restart_and_coalesces(self):
        import time
        engine = Engine(self.path.parent, limit=10)
        engine._throttle(14)
        engine._throttle(12)
        self.assertEqual(engine.capacity, 2)
        self.assertEqual(engine.spacing, 1)
        restored = Engine(self.path.parent, limit=10)
        self.assertGreater(restored.cooldown, time.monotonic()+10)
        self.assertEqual(restored.capacity, 2)

    async def test_premium_wait_only_retries_affected_block(self):
        from pyrogram.errors import FloodPremiumWait
        self.engine.lanes = 1
        self.engine._fetch = AsyncMock(side_effect=[block(0), FloodPremiumWait(1),
                                                   block(1), block(2), block(3)])
        await self.engine.download(None, media(), self.path, 1)
        self.assertEqual([a.args[-1] for a in self.engine._fetch.await_args_list], [0,1,1,2,3])

    async def test_saved_protected_document_end_to_end(self):
        client = md.HookClient("test", in_memory=True, api_id=123, api_hash="test")
        document = media()
        document.file_name = "example.bin"
        document.mime_type = "application/octet-stream"
        target = SimpleNamespace(id=90, chat=SimpleNamespace(id=-100123, title="Example"),
                                 has_protected_content=True, document=document,
                                 empty=False, date=None, caption=None, media_group_id=None)
        client.get_messages = AsyncMock(return_value=target)
        self.engine._fetch = AsyncMock(side_effect=lambda *args, **kw: block(args[-1]))
        app = md.Application("", "")
        self.addCleanup(app.loop.close)
        app.save_path = str(self.path.parent)
        app.media_types = ["document"]
        app.file_formats = {"document":["all"]}
        app.file_path_prefix = ["chat_title"]
        app.file_name_prefix = ["message_id","file_name"]
        saved = SimpleNamespace(id=801, text="https://t.me/c/123/90")
        node = md.TaskNode("me")
        with patch.object(md,"app",app), patch.object(md,"engine",self.engine), patch.object(
                md,"upload_telegram_chat",AsyncMock()) as upload:
            await md.download_task(client,saved,node)
            upload.assert_not_awaited()
        self.assertEqual(node.download_status[801], md.DownloadStatus.SuccessDownload)
        files = list((self.path.parent / "Example").glob("*.bin"))
        self.assertEqual(len(files),1)
        self.assertEqual(files[0].read_bytes(),b"".join(map(block,range(4))))
