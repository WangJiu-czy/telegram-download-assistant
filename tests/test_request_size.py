"""Adaptive request sizes keep the existing connection and checkpoints."""
import asyncio
import hashlib
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pyrogram.file_id import FileId, FileType

from module.engine_v2 import (
    BLOCK, SMALL_REQUEST, START_REQUEST, Engine, _request_limit, _small_unit,
)


class ChunkSize(unittest.TestCase):
    def test_growth_requires_two_good_windows_and_one_step(self):
        self.assertEqual(_small_unit(SMALL_REQUEST, 0, 50 * 1024), SMALL_REQUEST)
        self.assertEqual(_small_unit(SMALL_REQUEST, 9000, 50000), SMALL_REQUEST)
        self.assertEqual(_small_unit(SMALL_REQUEST, 50000, 50000), START_REQUEST)
        self.assertEqual(_small_unit(START_REQUEST, 32768, 32768), START_REQUEST)
        self.assertEqual(_small_unit(START_REQUEST, 50000, 50000), BLOCK // 2)

    def test_shrink_is_immediate_and_half_block_has_a_dead_band(self):
        self.assertEqual(_small_unit(BLOCK // 2, 50000, 9000), SMALL_REQUEST)
        self.assertEqual(_small_unit(BLOCK // 2, 50000, 20000), START_REQUEST)
        self.assertEqual(_small_unit(BLOCK // 2, 50000, 28000), BLOCK // 2)
        self.assertEqual(_small_unit(START_REQUEST, 50000, 28000), START_REQUEST)

    def test_all_subrequest_boundaries_are_aligned(self):
        for offset in range(0, BLOCK, SMALL_REQUEST):
            for unit in (SMALL_REQUEST, START_REQUEST, BLOCK // 2):
                amount = _request_limit(unit, offset)
                self.assertGreaterEqual(amount, SMALL_REQUEST)
                self.assertLessEqual(amount, unit)
                self.assertEqual(offset % amount, 0)
                self.assertLessEqual(offset + amount, BLOCK)


class Realignment(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine = Engine(tmp.name, lanes=4, threshold=4 * BLOCK)
        self.dest = Path(tmp.name) / "result"
        self.blob = bytes(range(251)) * 26000
        fid = FileId(file_type=FileType.DOCUMENT, dc_id=4, media_id=1,
                     access_hash=2, file_reference=b"test")
        self.media = SimpleNamespace(file_id=fid.encode(), file_size=len(self.blob),
                                     file_unique_id="a")
        self.requests = []
        self.now = 0

    async def transfer(self, interrupt=False, fault=False):
        def clock():
            return self.now

        async def fetch(client, dc, location, index, offset, limit, **kwargs):
            start = index * BLOCK + offset
            self.assertEqual(start % limit, 0)
            self.requests.append((start, limit))
            if fault and limit == BLOCK // 2 and not kwargs["attempt"]:
                self.now += 40
                raise asyncio.TimeoutError()
            # A short slowdown, then enough throughput for first 256 and then 512 KiB.
            rate = 8 if start == 0 else 15 if start < BLOCK else 40
            self.now += limit / (1024 * rate)
            return self.blob[start:start + limit]

        async def progress(done, total):
            if interrupt and done > 2 * BLOCK:
                raise asyncio.CancelledError()

        with patch("module.engine_v2.time", SimpleNamespace(time=time.time, monotonic=clock)), \
                patch.object(self.engine, "_fetch", fetch):
            await self.engine.download(None, self.media, self.dest, 4, progress)
        self.assertEqual(self.dest.read_bytes(), self.blob)

    async def test_recovery_avoids_repeated_small_calls_and_covers_tail(self):
        await self.transfer()
        self.assertEqual(self.requests[0], (0, START_REQUEST))
        self.assertEqual(self.requests[1], (START_REQUEST, SMALL_REQUEST))
        self.assertIn(BLOCK // 2, [length for _, length in self.requests])
        self.assertLess(len(self.requests), len(self.blob) // START_REQUEST)
        cursor = 0
        for offset, amount in self.requests:
            self.assertEqual(cursor, offset)
            cursor += min(amount, len(self.blob) - offset)
        self.assertEqual(cursor, self.engine.transferred)
        self.assertEqual(cursor, len(self.blob))

    async def test_timeout_after_growth_retries_same_offset(self):
        await self.transfer(fault=True)
        i = next(i for i, (_, limit) in enumerate(self.requests) if limit == BLOCK // 2)
        self.assertEqual(self.requests[i+1], (self.requests[i][0], SMALL_REQUEST))
        self.assertEqual(self.engine.transferred, len(self.blob))

    async def test_resume_after_growth_verifies_only_sealed_blocks(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.transfer(interrupt=True)
        with closing(sqlite3.connect(self.engine.db)) as db:
            blocks = db.execute("SELECT idx, digest FROM blocks ORDER BY idx").fetchall()
        self.assertEqual([idx for idx, _ in blocks], [0, 1])
        for idx, digest in blocks:
            self.assertEqual(digest, hashlib.sha256(self.blob[idx*BLOCK:(idx+1)*BLOCK]).digest())
        self.engine = Engine(self.dest.parent, lanes=4, threshold=4 * BLOCK)
        self.requests.clear()
        await self.transfer()
        self.assertEqual(self.requests[0][0], 2 * BLOCK)

    async def fast_after_handshake(self, spacing=0):
        self.engine.spacing = spacing
        active = peak = 0
        def clock():
            return self.now

        async def fetch(client, dc, location, index, offset, limit, **kwargs):
            nonlocal active, peak
            start = index * BLOCK + offset
            self.now += 2 if not self.requests else 0.12
            self.requests.append((start, limit))
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return self.blob[start:start + limit]

        with patch("module.engine_v2.time", SimpleNamespace(time=time.time, monotonic=clock)), \
                patch.object(self.engine, "_fetch", fetch):
            await self.engine.download(None, self.media, self.dest, 4)
        self.assertEqual(self.dest.read_bytes(), self.blob)
        self.assertLess(self.now, 15)
        self.assertEqual(peak, 2)
        return self.requests

    async def test_fast_recovery_keeps_width_and_needs_two_mib(self):
        requests = await self.fast_after_handshake()
        self.assertTrue(all(limit == START_REQUEST for _, limit in requests[:8]))
        self.assertTrue(any(limit == BLOCK for _, limit in requests[8:]))

    async def test_recovery_does_not_accelerate_during_throttling(self):
        requests = await self.fast_after_handshake(spacing=1)
        self.assertTrue(all(limit == START_REQUEST for _, limit in requests))
