"""Regression checks for Telegram media requests over a slow proxy."""
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from pyrogram import raw

from media_downloader import _check_download_finish
from module.pyrogram_extension import HookClient


class SlowDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_media_request_gets_time_to_receive_a_full_chunk(self):
        session = type("Session", (), {})()
        session.invoke = AsyncMock(return_value="chunk")
        original = session.invoke
        file_id = type("FileId", (), {"dc_id": 5})()

        async def stream(client, *args, **kwargs):
            yield await session.invoke(raw.functions.upload.GetFile(
                location=None, offset=0, limit=1024 * 1024))

        client = HookClient("test", api_id=123, api_hash="test", in_memory=True)
        with patch("module.pyrogram_extension.get_session", AsyncMock(return_value=session)), patch("pyrogram.Client.get_file", stream):
            self.assertEqual([part async for part in client.get_file(file_id)], ["chunk"])
            self.assertGreaterEqual(original.call_args.kwargs["timeout"], 120)
            await session.invoke(raw.functions.Ping(ping_id=1))
            self.assertNotIn("timeout", original.call_args.kwargs)

    def test_incomplete_download_is_a_transfer_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "partial.mp4")
            with open(path, "wb") as stream:
                stream.write(b"partial")
            with self.assertRaises(OSError):
                _check_download_finish(1024, path, "partial.mp4")


if __name__ == "__main__":
    unittest.main()
