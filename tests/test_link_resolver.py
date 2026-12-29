"""Link batching with real ordering, refresh and worker accounting."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from pyrogram.errors import FloodWait, MessageIdInvalid, PeerIdInvalid

import media_downloader as d
from module.link_resolver import LinkResolver, WINDOW


def msg(mid, chat=-100123, group=None):
    return Obj(
        chat=Obj(id=chat),
        id=mid,
        media_group_id=group,
        empty=False,
        video=Obj(file_size=7, file_unique_id=str(mid)),
    )


def request(*ids):
    return d.ManualRequest("\n".join(f"t.me/c/123/{mid}" for mid in ids))


class LinkResolution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.queue = d.DownloadQueue()
        self.app = Mock(
            media_types=["video"],
            file_formats={"video": ["all"]},
            total_download_task=0,
            is_running=True,
            chat_download_config={},
        )
        context = patch.multiple(d, app=self.app, queue=self.queue)
        context.start()
        self.addCleanup(context.stop)

    async def test_batch_maps_ids_not_positions_and_limits_live_window(self):
        calls = []

        async def read(peer, ids, replies):
            calls.append((peer, ids))
            self.assertEqual(replies, 0)
            return [msg(i, peer) for i in reversed(ids)]

        posts = [(-100123 - i % 2, i, False) for i in range(1, 51)]
        resolver = LinkResolver(Obj(get_messages=read), posts)
        for i, (chat, mid, _) in enumerate(posts):
            item = await resolver.get(i)
            self.assertEqual((item.chat.id, item.id), (chat, mid))
        self.assertEqual(len(calls), 10)
        self.assertTrue(all(len(ids) <= WINDOW for _, ids in calls))

    async def test_missing_empty_and_foreign_items_are_refetched_individually(self):
        read = AsyncMock(
            side_effect=[
                [msg(4), msg(3, -100555), Obj(empty=True), msg(70)],
                msg(1),
                msg(2),
                msg(3),
            ]
        )
        resolver = LinkResolver(Obj(get_messages=read), [(-100123, i, False) for i in range(1, 5)])
        self.assertEqual([(await resolver.get(i)).id for i in range(4)], [1, 2, 3, 4])
        self.assertEqual([c.args[1] for c in read.await_args_list], [[1, 2, 3, 4], 1, 2, 3])

    async def test_stale_snapshot_is_discarded(self):
        old = [msg(1), msg(2)]
        deleted = Obj(empty=True)
        client = Obj(get_messages=AsyncMock(side_effect=[old, deleted]))
        resolver = LinkResolver(client, [(-100123, 1, False), (-100123, 2, False)])
        with patch("module.link_resolver.time") as clock:
            clock.monotonic.return_value = 10
            self.assertIs(await resolver.get(0), old[0])
            clock.monotonic.return_value = 14
            self.assertIs(await resolver.get(1), deleted)

    async def test_resume_rebuilds_window_without_stale_entries(self):
        latest = [msg(2), msg(3)]
        read = AsyncMock(side_effect=[[msg(1), msg(2), msg(3)], latest])
        resolver = LinkResolver(Obj(get_messages=read), [(-100123, i, False) for i in (1, 2, 3)])
        await resolver.get(0)
        resolver.invalidate()
        self.assertIs(await resolver.get(1), latest[0])
        self.assertIs(await resolver.get(2), latest[1])
        self.assertEqual([c.args[1] for c in read.await_args_list], [[1, 2, 3], [2, 3]])

    async def test_group_error_does_not_swallow_next_link_or_flood(self):
        client = Obj(
            get_messages=AsyncMock(side_effect=[MessageIdInvalid(), MessageIdInvalid(), msg(2)])
        )
        req = request(1, 2)
        with patch.object(
            d, "download_media", AsyncMock(return_value=(d.DownloadStatus.SuccessDownload, None))
        ) as transfer:
            await d.download_manual(client, req)
            self.assertEqual(transfer.await_count, 1)
            self.assertEqual(transfer.await_args.args[1].id, 2)
        self.assertIn("无权访问", req.status)
        client.get_messages = AsyncMock(side_effect=FloodWait(12))
        req = request(1, 2)
        await d.download_manual(client, req)
        self.assertIn("12 秒", req.status)
        self.assertEqual(client.get_messages.await_count, 1)

    async def test_private_batch_resolves_only_after_dialog_lookup(self):
        async def dialogs():
            yield Obj(chat=Obj(id=-100123))

        read = AsyncMock(side_effect=[PeerIdInvalid(), [msg(2), msg(1)]])
        resolver = LinkResolver(
            Obj(get_messages=read, get_dialogs=dialogs), [(-100123, 1, False), (-100123, 2, False)]
        )
        self.assertEqual([(await resolver.get(i)).id for i in range(2)], [1, 2])
        self.assertEqual(read.await_count, 2)

    async def test_one_album_expansion_even_after_single_first(self):
        album = [msg(i, group=7) for i in (1, 2, 3)]
        client = Obj(
            get_messages=AsyncMock(return_value=album),
            get_media_group=AsyncMock(return_value=album),
        )
        req = request(1, 2, 3)
        req.text = req.text.replace("/1\n", "/1?single\n")
        with patch.object(
            d, "download_media", AsyncMock(return_value=(d.DownloadStatus.SuccessDownload, None))
        ) as transfer:
            await d.download_manual(client, req)
        self.assertEqual([c.args[1].id for c in transfer.await_args_list], [1, 2, 3])
        client.get_media_group.assert_awaited_once_with(-100123, 2)
        self.assertEqual(req.status, "已下载 3")

    async def test_actual_transfer_refreshes_only_on_retry(self):
        client = d.HookClient("test", in_memory=True, api_id=123, api_hash="test")
        first, fresh = msg(1), msg(1)
        client.get_messages = AsyncMock(side_effect=[first, fresh])
        engine = Obj(download=AsyncMock(side_effect=[TimeoutError(), None]))
        with patch.object(d, "engine", engine), patch.object(d, "RETRY_TIME_OUT", 0), patch.object(
            d, "_get_media_meta", AsyncMock(return_value=("v", "t", "mp4"))
        ), patch.object(d, "_is_exist", return_value=False):
            req = request(1)
            await d.download_manual(client, req)
        self.assertEqual(req.status, "已下载 1")
        self.assertEqual(client.get_messages.await_count, 2)
        self.assertIs(engine.download.await_args_list[0].args[1], first.video)
        self.assertIs(engine.download.await_args_list[1].args[1], fresh.video)

    async def test_completed_album_is_not_queried_again_after_slow_download(self):
        items = [msg(i, group=9) for i in range(1, 11)]
        client = Obj(
            get_messages=AsyncMock(return_value=items),
            get_media_group=AsyncMock(return_value=items),
        )
        req = request(*range(1, 11))
        with patch("module.link_resolver.time") as clock:
            clock.monotonic.return_value = 10

            async def transfer(*args, **kwargs):
                clock.monotonic.return_value += 3
                return d.DownloadStatus.SuccessDownload, None

            with patch.object(d, "download_media", transfer):
                await d.download_manual(client, req)
        client.get_messages.assert_awaited_once()
        client.get_media_group.assert_awaited_once()
        self.assertEqual(req.status, "已下载 10")

    async def test_automatic_local_conflict_does_not_trigger_repeated_backfill(self):
        item = msg(1)
        client = Obj(get_messages=AsyncMock(return_value=item))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.mp4"
            path.write_bytes(b"older")
            with patch.object(
                d, "_get_media_meta", AsyncMock(return_value=(str(path), "t", "mp4"))
            ):
                status, _ = await d.download_media(
                    client,
                    item,
                    self.app.media_types,
                    self.app.file_formats,
                    d.TaskNode(item.chat.id),
                )
            self.assertEqual(status, d.DownloadStatus.SkipDownload)
            self.assertEqual(path.read_bytes(), b"older")

    async def test_wrong_size_is_neither_overwritten_nor_counted_as_complete(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "existing.mp4"
            path.write_bytes(b"short")
            with patch.object(
                d, "_get_media_meta", AsyncMock(return_value=(str(path), "t", "mp4"))
            ):
                req = request(1)
                await d.download_manual(Obj(get_messages=AsyncMock(return_value=msg(1))), req)
            self.assertEqual(req.status, "下载失败 1")
            self.assertEqual(path.read_bytes(), b"short")

    async def test_saved_turn_breaks_head_of_line_and_accounts_once(self):
        events = []
        saved = (Obj(id=777), d.TaskNode("me"))
        client = Obj(get_messages=AsyncMock(side_effect=[[msg(1), msg(2)], msg(2)]))

        async def transfer(_, item, *args, **kw):
            events.append(item.id)
            if item.id == 1:
                await self.queue.put_link(saved)
            return d.DownloadStatus.SuccessDownload, None

        async def saved_download(_, item, node):
            events.append(item.id)
            node.download_status[item.id] = d.DownloadStatus.SuccessDownload

        req = request(1, 2)
        self.queue.links.put_nowait(req)
        with patch.object(d, "download_media", transfer), patch.object(
            d, "download_task", saved_download
        ):
            worker = asyncio.create_task(d.worker(client, links_only=True))
            try:
                await asyncio.wait_for(self.queue.links.join(), 2)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(events, [1, 777, 2])
        self.assertFalse(self.queue.contains_link("me", 777))
        self.assertTrue(req.done)
        self.assertEqual(req.status, "已下载 2")
        self.assertEqual(client.get_messages.await_count, 2)
