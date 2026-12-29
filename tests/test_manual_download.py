"""Exercise the launcher queue without opening a Telegram session."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from pyrogram.errors import ChannelPrivate, FloodWait, PeerIdInvalid
from pyrogram.file_id import FileId, FileType

import media_downloader as d
from module.launcher_bridge import INPUT_OFFSET, MAILBOX_SIZE, ManualRequest, poll_manual


def message(mid):
    return Obj(chat=Obj(id=-100123, title="Test", has_protected_content=True),
               id=mid, empty=False, media_group_id=123, has_protected_content=True,
               video=True, date=None, caption=None, photo=None)


class ManualDownload(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = Mock(is_running=True, media_types=["video"], total_download_task=0,
                        file_formats={"video": ["all"]}, hide_file_name=False)
        self.queue = d.DownloadQueue()
        ctx = patch.multiple(d, app=self.app, queue=self.queue)
        ctx.start()
        self.addCleanup(ctx.stop)

    async def test_reject_invalid_batch_before_access(self):
        client = AsyncMock()
        for invalid in ["t.me/+invite", "t.me/c/123", "t.me/abc/7?comment=1",
                        "https://invalid.example/t.me/abc/7", "tg://privatepost?post=5",
                        "t.me/abc/2147483648", "t.me/abc/7/wrong", "t.me/abc/8\n" * 50]:
            req = ManualRequest("t.me/example/9\n" + invalid)
            await d.download_manual(client, req)
            self.assertTrue("无效" in req.status or "50" in req.status)
        client.get_messages.assert_not_awaited()

    async def test_protected_album_duplicate_links_and_partial_failure(self):
        album = [message(8), message(9)]
        client = Obj(get_messages=AsyncMock(side_effect=album),
                     get_media_group=AsyncMock(return_value=album))
        req = ManualRequest("t.me/c/123/5/8\r\ntg://privatepost?channel=123&post=8\n"
                            "https://t.me/test_name/9?single")
        with patch.object(d, "download_media", AsyncMock(side_effect=[
                (d.DownloadStatus.SuccessDownload, None),
                (d.DownloadStatus.FailedDownload, None)])) as transfer:
            await d.download_manual(client, req)
        self.assertEqual(transfer.await_count, 2)
        self.assertTrue(transfer.await_args.args[-1].has_protected_content)
        client.get_media_group.assert_awaited_once_with(-100123, 8)
        self.assertIn("已下载 1", req.status)
        self.assertIn("下载失败 1", req.status)
        self.app.set_download_id.assert_not_called()
        self.assertEqual(self.app.total_download_task, 1)

    async def test_private_dialog_fallback_and_single(self):
        async def dialogs():
            yield Obj(chat=Obj(id=-100123))

        client = Obj(get_messages=AsyncMock(side_effect=[PeerIdInvalid(), message(8)]),
                     get_dialogs=dialogs, get_media_group=AsyncMock())
        req = ManualRequest("https://t.me/c/123/8?single")
        with patch.object(d, "download_media", AsyncMock(
                return_value=(d.DownloadStatus.SkipDownload, None))):
            await d.download_manual(client, req)
        self.assertIn("已存在", req.status)
        client.get_media_group.assert_not_awaited()
        self.assertEqual(client.get_messages.await_count, 2)

    async def test_no_access_empty_and_no_matching_media(self):
        photo = message(5)
        photo.video = None
        photo.media_group_id = None
        client = Obj(get_messages=AsyncMock(side_effect=[ChannelPrivate(), Obj(empty=True), photo]))
        req = ManualRequest("t.me/c/123/8 t.me/c/123/7 t.me/c/123/5")
        await d.download_manual(client, req)
        for reason in ("无权访问", "已删除", "无匹配媒体"):
            self.assertIn(reason, req.status)

    async def test_flood_does_not_silently_drop_remaining_links(self):
        client = Obj(get_messages=AsyncMock(side_effect=FloodWait(27)))
        req = ManualRequest("t.me/c/123/8 t.me/c/123/9")
        await d.download_manual(client, req)
        self.assertIn("27 秒后重新提交", req.status)

    async def test_dc_reconnect_alternates_media_only(self):
        client = d.HookClient("manual-test", in_memory=True, api_id=123, api_hash="test")
        proxy = {"scheme": "socks5", "hostname": "127.0.0.1", "port": 7890}
        def connect(media, dc_id=4):
            return client.connection_factory(dc_id=dc_id, test_mode=False, ipv6=False,
                                             proxy=proxy, media=media)
        normal = connect(False)
        first = connect(True)
        self.assertNotEqual(first.address, normal.address)
        self.assertEqual(connect(False).address, normal.address)
        second = connect(True)
        self.assertEqual(second.address, normal.address)
        self.assertIs(second.proxy, proxy)
        self.assertEqual(connect(True).address, first.address)
        self.assertEqual(connect(True, 5).address, connect(True, 5).address)

    async def test_manual_stall_refreshes_and_resumes_with_progress(self):
        req = ManualRequest("t.me/c/123/88?single")
        target = message(88)
        target.video = Obj(file_size=2*d.BLOCK, file_unique_id="demo")
        client = d.HookClient("manual-test", in_memory=True, api_id=123, api_hash="test")
        client.get_messages = AsyncMock(return_value=target)
        progress_text = []
        async def transfer(client, media, path, mid, progress):
            await progress(d.BLOCK, 2*d.BLOCK)
            progress_text.append(req.status)
            if len(progress_text) == 1:
                raise d.SlowTransfer("timeout")
            await progress(2*d.BLOCK, 2*d.BLOCK)
        with patch.object(d, "engine", Obj(download=transfer)), patch.object(d, "RETRY_TIME_OUT", 0), \
             patch.object(d, "_get_media_meta", AsyncMock(return_value=("demo.mp4", "", "mp4"))), \
             patch.object(d, "_is_exist", return_value=False), patch.object(d, "update_download_status", AsyncMock()):
            await d.download_manual(client, req)
        self.assertEqual(len(progress_text), 2)
        self.assertIn("50.0%", progress_text[1])
        self.assertIn("已下载 1", req.status)

    async def test_mailbox_to_v2_file_and_repeat(self):
        box = bytearray(MAILBOX_SIZE)
        payload = b"local-telegram-test"
        target = message(88)
        target.video = Obj(file_id=FileId(file_type=FileType.VIDEO, dc_id=5, media_id=1,
                                          access_hash=2, file_reference=b"test").encode(),
                           file_unique_id="test", file_size=len(payload), file_name="demo.mp4",
                           mime_type="video/mp4")
        client = d.HookClient("manual-test", in_memory=True, api_id=123, api_hash="test")
        client.get_messages = AsyncMock(return_value=target)
        client.get_media_group = AsyncMock()
        worker = asyncio.create_task(d.worker(client, links_only=True))
        try:
            with tempfile.TemporaryDirectory() as directory:
                engine = d.Engine(directory)
                engine._fetch = AsyncMock(return_value=payload)
                self.app.get_file_name.return_value = "demo"
                self.app.get_file_save_path.return_value = self.app.temp_save_path = directory
                with patch.object(d, "engine", engine), patch.object(d, "update_download_status", AsyncMock()):
                    for expected in ("已下载 1", "已存在或过滤 1"):
                        box[0] = 1
                        link = b"https://t.me/c/123/88?single"
                        box[INPUT_OFFSET:INPUT_OFFSET + len(link)] = link
                        req = poll_manual(box, None, self.queue, False)
                        self.assertEqual(box[0], 2)
                        self.assertNotIn(link, box)
                        self.assertIs(poll_manual(box, req, self.queue, False), req)
                        self.assertEqual(self.queue.links.qsize(), 1)
                        await asyncio.wait_for(self.queue.links.join(), 4)
                        self.assertIsNone(poll_manual(box, req, self.queue, False))
                        self.assertEqual(box[0], 0)
                        self.assertIn(expected.encode(), box)
                self.assertEqual((Path(directory) / "demo.mp4").read_bytes(), payload)
                engine._fetch.assert_awaited_once()
                client.get_media_group.assert_not_awaited()
                self.app.update_config.assert_not_called()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
