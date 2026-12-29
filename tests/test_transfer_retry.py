"""Exercise retry recovery through the installed Pyrogram download pipeline."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pyrogram import enums, raw, types
from pyrogram.errors import FileReferenceExpired
from pyrogram.file_id import FileId, FileType
from ruamel import yaml

import media_downloader as downloader
from module.app import Application, ChatDownloadConfig, DownloadStatus, TaskNode
from module.pyrogram_extension import HookClient
from module.download_queue import DownloadQueue


class DownloadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_failures_restore_to_backfill_after_restart(self):
        # Older tests mock open() while sharing the global stateful YAML object.
        # Use a fresh real serializer for this disk round-trip integration test.
        serializer = patch("module.app._yaml", yaml.YAML())
        serializer.start()
        self.addCleanup(serializer.stop)
        with tempfile.TemporaryDirectory() as directory:
            app = Application(os.path.join(directory, "config.yaml"),
                              os.path.join(directory, "data.yaml"))
            self.addCleanup(app.loop.close)
            config = ChatDownloadConfig()
            node = TaskNode(123)
            config.node = node
            config.last_read_message_id = 200
            config.total_task = 1
            app.chat_download_config[123] = config
            app.config.update(api_id=123, api_hash="test", media_types=["document"],
                              file_formats={"document": ["all"]})
            app.config["chat"] = [{"chat_id": 123}]
            app.config["watch_new_messages"] = True
            app.set_download_id(node, 100, DownloadStatus.FailedDownload)
            node.download_status[100] = DownloadStatus.FailedDownload
            app.update_config()

            restored = Application(app.config_file, app.app_data_file)
            self.addCleanup(restored.loop.close)
            restored.load_config()
            self.assertEqual(restored.chat_download_config[123].ids_to_retry, [100])
            self.assertEqual(restored.chat_download_config[123].last_read_message_id, 201)
            restored_queue = DownloadQueue()
            message = SimpleNamespace(id=100, empty=False)
            client = SimpleNamespace(get_messages=AsyncMock(return_value=[message]))

            async def no_new_messages(*args, **kwargs):
                if False:
                    yield None

            client.get_chat_history = no_new_messages
            with patch.object(downloader, "app", restored), \
                 patch.object(downloader, "queue", restored_queue):
                await downloader.download_chat_task(
                    client, restored.chat_download_config[123], TaskNode(123), new_only=True)
                await downloader.download_chat_task(
                    client, restored.chat_download_config[123], TaskNode(123), new_only=True)
                self.assertTrue(restored_queue.main.empty())
                job, is_backfill = await asyncio.wait_for(restored_queue.get(), 1)
                await downloader.download_chat_task(
                    client, restored.chat_download_config[123], TaskNode(123), new_only=True)
                client.get_messages.assert_awaited_once_with(
                    chat_id=123, message_ids=[100], replies=0)
            self.assertTrue(restored_queue.has_backfill)
            self.assertTrue(is_backfill)
            self.assertEqual(job[0].id, 100)
            self.assertEqual(restored.chat_download_config[123].total_task, 0)

    async def test_worker_finishes_main_before_failed_file_backfill(self):
        app = Application("", "")
        self.addCleanup(app.loop.close)
        app.is_running = True
        app.config["backfill_retry_delay_seconds"] = 0
        config = ChatDownloadConfig()
        node = TaskNode(123)
        config.node = node
        app.chat_download_config[123] = config
        messages = [SimpleNamespace(id=i, empty=False) for i in (1, 2)]
        order = []
        saved_ids = []

        async def download(client, message, current):
            order.append((message.id, current.is_backfill))
            status = (DownloadStatus.FailedDownload if message.id == 1 and not current.is_backfill
                      else DownloadStatus.SuccessDownload)
            app.set_download_id(current, message.id, status)
            current.download_status[message.id] = status
            if current.is_backfill:
                app.is_running = False

        with patch.object(downloader, "app", app), \
             patch.object(downloader, "queue", DownloadQueue()), \
             patch.object(downloader, "download_task", download), \
             patch.object(app, "update_config", Mock(side_effect=lambda: saved_ids.append(list(config.ids_to_retry)))):
            for message in messages:
                await downloader.add_download_task(message, node)
            await asyncio.wait_for(downloader.worker(None), 1)
        self.assertEqual(order, [(1, False), (2, False), (1, True)])
        self.assertEqual(saved_ids[0], [1])
        self.assertEqual(saved_ids[-1], [])
        self.assertEqual(config.finish_task, 2)
        self.assertEqual(config.last_read_message_id, 2)

    def test_backfill_success_clears_persisted_failure_without_advancing_main(self):
        app = Application("", "")
        self.addCleanup(app.loop.close)
        config = ChatDownloadConfig()
        config.node = TaskNode(123)
        config.node.download_status[100] = DownloadStatus.FailedDownload
        config.total_task = config.finish_task = 2
        config.last_read_message_id = 200
        config.ids_to_retry = [100]
        config.ids_to_retry_dict = {100: True}
        app.chat_download_config[123] = config
        app.config["chat"] = [{"chat_id": 123}]
        backfill = TaskNode(123)
        backfill.is_backfill = True
        app.set_download_id(backfill, 100, DownloadStatus.SuccessDownload)
        app.update_config(False)
        self.assertEqual(config.finish_task, 2)
        self.assertEqual(config.last_read_message_id, 200)
        self.assertEqual(config.ids_to_retry, [])
        self.assertEqual(config.ids_to_retry_dict, {})
        self.assertEqual(app.app_data["chat"][0]["ids_to_retry"], [])

    async def test_swallowed_reference_expiry_refreshes_message_before_retry(self):
        references = []
        payload = b"complete media"

        def message(reference):
            file_id = FileId(file_type=FileType.DOCUMENT, dc_id=5,
                             media_id=1, access_hash=2, file_reference=reference)
            return types.Message(
                id=55389, chat=types.Chat(id=123, type=enums.ChatType.PRIVATE),
                media=enums.MessageMediaType.DOCUMENT,
                document=types.Document(file_id=file_id.encode(), file_unique_id="test",
                                        file_size=len(payload), file_name="media.bin"),
            )

        async def invoke(query, **kwargs):
            references.append(query.location.file_reference)
            if query.location.file_reference == b"expired":
                raise FileReferenceExpired()
            return raw.types.upload.File(type=raw.types.storage.FileUnknown(),
                                         mtime=0, bytes=payload)

        client = HookClient("retry-test", api_id=123, api_hash="test", in_memory=True)
        session = SimpleNamespace(invoke=invoke)
        client.media_sessions[5] = session
        stale, fresh = message(b"expired"), message(b"fresh")
        refresh = AsyncMock(side_effect=[stale, fresh])

        async def progress(*args):
            pass

        with tempfile.TemporaryDirectory() as directory:
            final_path = os.path.join(directory, "final.bin")
            temp_path = os.path.join(directory, "transfer.bin")
            with patch.object(downloader, "fetch_message", refresh), \
                 patch.object(downloader, "_get_media_meta", AsyncMock(
                     return_value=(final_path, temp_path, "bin"))), \
                 patch.object(downloader, "app", SimpleNamespace(hide_file_name=False)), \
                 patch.object(downloader, "update_download_status", progress), \
                 patch("module.pyrogram_extension.get_session", AsyncMock(return_value=session)), \
                 patch.object(downloader.asyncio, "sleep", AsyncMock()):
                status, path = await downloader.download_media(
                    client, stale, ["document"], {"document": ["all"]},
                    SimpleNamespace(chat_id=123))
            self.assertEqual(status, DownloadStatus.SuccessDownload)
            self.assertEqual(path, final_path)
            with open(final_path, "rb") as stream:
                self.assertEqual(stream.read(), payload)
        self.assertEqual(references, [b"expired", b"fresh"])
        self.assertEqual(refresh.await_count, 2)

    async def test_missing_path_and_timeout_are_retried_with_fresh_messages(self):
        messages = [SimpleNamespace(id=1, document=SimpleNamespace(file_size=4))
                    for _ in range(3)]
        client = SimpleNamespace(download_media=AsyncMock(
            side_effect=[None, asyncio.TimeoutError(), "/tmp/complete"]))
        refresh = AsyncMock(side_effect=messages)
        with patch.object(downloader, "fetch_message", refresh), \
             patch.object(downloader, "_get_media_meta", AsyncMock(
                 return_value=("/tmp/destination", "/tmp/transfer", "bin"))), \
             patch.object(downloader, "app", SimpleNamespace(hide_file_name=False)), \
             patch.object(downloader, "_is_exist", return_value=False), \
             patch.object(downloader, "_check_download_finish"), \
             patch.object(downloader, "_move_to_download_path"), \
             patch.object(downloader.asyncio, "sleep", AsyncMock()):
            status, _ = await downloader.download_media(
                client, messages[0], ["document"], {"document": ["all"]},
                SimpleNamespace(chat_id=123))
        self.assertEqual(status, DownloadStatus.SuccessDownload)
        self.assertEqual([call.args[0] for call in client.download_media.await_args_list], messages)

    async def test_repeated_failures_stop_after_three_attempts(self):
        message = SimpleNamespace(id=1, document=SimpleNamespace(file_size=4))
        client = SimpleNamespace(download_media=AsyncMock(return_value=None))
        refresh = AsyncMock(return_value=message)
        with patch.object(downloader, "fetch_message", refresh), \
             patch.object(downloader, "_get_media_meta", AsyncMock(
                 return_value=("/tmp/destination", "/tmp/transfer", "bin"))), \
             patch.object(downloader, "app", SimpleNamespace(hide_file_name=False)), \
             patch.object(downloader, "_is_exist", return_value=False), \
             patch.object(downloader.asyncio, "sleep", AsyncMock()):
            status, path = await downloader.download_media(
                client, message, ["document"], {"document": ["all"]},
                SimpleNamespace(chat_id=123))
        self.assertEqual((status, path), (DownloadStatus.FailedDownload, None))
        self.assertEqual(client.download_media.await_count, 3)
        self.assertEqual(refresh.await_count, 3)


if __name__ == "__main__":
    unittest.main()
