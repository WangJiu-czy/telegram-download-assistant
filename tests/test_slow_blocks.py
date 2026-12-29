"""Regression checks for subrequests on slow Telegram connections."""
import asyncio
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pyrogram import raw
from pyrogram.file_id import FileId, FileType

from module.engine_v2 import BLOCK, SMALL_REQUEST, Engine


class SlowBlocks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "final"
        self.engine = Engine(temp.name, lanes=1)
        self.payload = bytes(range(251)) * 5500
        fid = FileId(file_type=FileType.DOCUMENT, dc_id=4, media_id=1,
                     access_hash=2, file_reference=b"test")
        self.media = SimpleNamespace(file_id=fid.encode(), file_size=len(self.payload),
                                     file_unique_id="one")
        self.requests = []

    async def invoke(self, query, **kwargs):
        self.requests.append((query.offset, query.limit))
        if len(self.requests) == 1:
            raise TimeoutError()
        if len(self.requests) == 4:
            raise asyncio.TimeoutError()
        return raw.types.upload.File(type=raw.types.storage.FileUnknown(), mtime=0,
                                     bytes=self.payload[query.offset:query.offset+query.limit])

    async def download(self, progress=None):
        session = SimpleNamespace(invoke=self.invoke)
        with patch.object(self.engine, "_connection", AsyncMock(return_value=session)):
            await self.engine.download(None, self.media, self.path, 1, progress)

    async def test_subrequests_retry_exact_range_and_short_tail(self):
        await self.download()
        self.assertEqual(self.path.read_bytes(), self.payload)
        self.assertEqual(self.requests[0], (0, BLOCK))
        self.assertEqual(self.requests[3], self.requests[4])
        self.assertTrue(all(length == SMALL_REQUEST and offset % length == 0
                            for offset, length in self.requests[1:]))
        self.assertEqual(self.engine.transferred, len(self.payload))

    async def test_moderate_recovery_keeps_small_requests(self):
        # Two 1 MiB replies over 20 seconds is about 102 KiB/s. Going
        # straight back to four 1 MiB requests would risk a timeout.
        self.payload *= 3
        self.media.file_size = len(self.payload)
        clock = SimpleNamespace(time=time.time, monotonic=lambda: 100 + 10 * len(self.requests))

        async def fetch(client, dc, location, index, offset, limit, **kwargs):
            start = index * BLOCK + offset
            self.requests.append((start, limit))
            return self.payload[start:start + limit]

        with patch("module.engine_v2.time", clock), patch.object(self.engine, "_fetch", fetch):
            await self.engine.download(None, self.media, self.path, 1)
        self.assertEqual(self.requests[2], (2 * BLOCK, SMALL_REQUEST))
        self.assertEqual(self.path.read_bytes(), self.payload)

    async def test_resume_reuses_only_complete_verified_blocks(self):
        async def cancel(done, total):
            if done > BLOCK:
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await self.download(cancel)
        with closing(sqlite3.connect(self.engine.db)) as db:
            self.assertEqual(db.execute("SELECT idx FROM blocks").fetchall(), [(0,)])
        self.engine = Engine(self.path.parent, lanes=1)
        first = len(self.requests)
        await self.download()
        self.assertEqual(self.requests[first][0], BLOCK)
        self.assertEqual(self.path.read_bytes(), self.payload)

    async def exercise_startup(self, seconds, timeout=False):
        self.engine.lanes = 4
        self.engine.threshold = 4 * BLOCK
        self.payload *= 4
        self.media.file_size = len(self.payload)
        clock = SimpleNamespace(time=time.time, monotonic=lambda: 100 + seconds * len(self.requests))
        peak = active = 0

        async def fetch(client, dc, location, index, offset, limit, **kwargs):
            nonlocal active, peak
            start = index * BLOCK + offset
            self.requests.append((start, limit))
            self.assertEqual(start % limit, 0)
            if timeout and len(self.requests) == 1:
                raise asyncio.TimeoutError()
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return self.payload[start:start + limit]

        with patch("module.engine_v2.time", clock), patch.object(self.engine, "_fetch", fetch):
            await self.engine.download(None, self.media, self.path, 1)
        self.assertEqual(self.path.read_bytes(), self.payload)
        self.assertEqual(self.requests[0], (0, BLOCK // 4))
        self.assertEqual(self.engine.transferred, len(self.payload))
        cursor = 0
        for start, length in sorted(self.requests[int(timeout):]):
            self.assertEqual(start, cursor)
            cursor += min(length, len(self.payload) - start)
        self.assertEqual(cursor, len(self.payload))
        return peak

    async def test_large_slow_start_avoids_queued_megabytes(self):
        self.assertEqual(await self.exercise_startup(10), 1)
        self.assertEqual({limit for _, limit in self.requests}, {BLOCK // 4})

    async def test_large_fast_start_recovers_full_width_and_seals_partial_block(self):
        self.assertEqual(await self.exercise_startup(0.1), 4)
        self.assertIn((BLOCK, BLOCK), self.requests)

    async def test_large_start_timeout_retries_same_bytes_on_smaller_boundaries(self):
        self.assertEqual(await self.exercise_startup(8, timeout=True), 1)
        self.assertEqual(self.requests[1], (0, SMALL_REQUEST))

    async def test_large_very_slow_start_shrinks_without_timeout(self):
        self.assertEqual(await self.exercise_startup(30), 1)
        self.assertEqual(self.requests[1], (BLOCK // 4, SMALL_REQUEST))


    async def test_large_start_at_fourteen_kib_preserves_quarter_blocks(self):
        self.assertEqual(await self.exercise_startup(18), 1)
        self.assertEqual({limit for _, limit in self.requests}, {BLOCK // 4})
