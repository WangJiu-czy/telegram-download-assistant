"""Deadlines should distinguish slow file bytes from an idle transport."""
import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from pyrogram import raw
from pyrogram.connection.transport import TCPAbridged
from pyrogram.session.session import Result

from module.engine_v2 import Engine, SMALL_REQUEST
from module.pyrogram_extension import HookClient
from module.telegram_session import (
    HookSession,
    MediaConnections,
    _FileDeadline,
    _MediaReader,
    _MediaTransport,
)


class MediaProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reader = _MediaReader(Obj(read=AsyncMock(return_value=b"x" * 16384)))
        self.client = HookClient("test", in_memory=True, api_id=123, api_hash="test")
        self.session = HookSession(self.client, 4, bytes(256), False, is_media=True)
        self.session.connection = Obj(protocol=Obj(reader=self.reader))
        self.session.is_started.set()
        self.deadline = _FileDeadline(self.session, self.reader, 40, 120)
        self.session.results[1] = self.result = Result()
        self.deadline.arm(1)
        self.addCleanup(self.deadline.cancel)

    def check_now(self):
        self.deadline.timer.cancel()
        self.deadline.check()

    async def test_fresh_progress_extends_only_until_stall(self):
        await self.reader.read(32768)
        self.check_now()
        self.assertFalse(self.result.event.is_set())
        self.assertIsNotNone(self.deadline.timer)
        self.check_now()
        self.assertTrue(self.result.event.is_set())
        self.assertIsNone(self.result.value)

    async def test_too_slow_for_remaining_budget_falls_back_at_original_deadline(self):
        await self.reader.read(1048576)
        self.check_now()
        self.assertTrue(self.result.event.is_set())
        self.assertIsNone(self.result.value)

    async def test_pace_gate_respects_shorter_cap_and_exact_boundary(self):
        self.deadline.maximum = 80
        await self.reader.read(32768)
        self.check_now()
        self.assertFalse(self.result.event.is_set())
        self.deadline.maximum = 79
        self.deadline.arm(1)
        await self.reader.read(32768)
        self.check_now()
        self.assertTrue(self.result.event.is_set())

    async def test_ignore_keepalive_and_old_bytes(self):
        await self.reader.read(32768)
        self.reader.last_data -= 30
        await self.reader.read(64)
        self.check_now()
        self.assertTrue(self.result.event.is_set())

    async def test_old_connection_and_old_request_cannot_extend(self):
        await self.reader.read(32768)
        self.session.connection.protocol.reader = _MediaReader(None)
        self.check_now()
        self.assertTrue(self.result.event.is_set())
        self.deadline.arm(2)
        self.check_now()
        self.assertNotIn(2, self.session.results)

    async def test_completed_response_remains_untouched(self):
        self.result.value = object()
        self.result.event.set()
        value = self.result.value
        self.check_now()
        self.assertIs(value, self.result.value)

    async def test_tracking_is_media_only_and_preserves_custom_protocols(self):
        factory = MediaConnections(lambda **kwargs: kwargs)
        args = dict(dc_id=4, test_mode=False, ipv6=False, protocol_factory=TCPAbridged)
        self.assertIs(factory(media=False, **args)["protocol_factory"], TCPAbridged)
        self.assertIs(factory(media=True, **args)["protocol_factory"], _MediaTransport)
        args["protocol_factory"] = object()
        self.assertIs(factory(media=True, **args)["protocol_factory"], args["protocol_factory"])

    async def test_hard_limit_and_original_stalled_timeout(self):
        for advance, maximum in ((False, 5), (True, 0.15)):
            request = raw.functions.upload.GetFile(
                location=raw.types.InputDocumentFileLocation(
                    id=1, access_hash=2, file_reference=b"test", thumb_size=""
                ),
                offset=0,
                limit=1048576,
            )

            async def send(_):
                if advance:
                    await self.reader.read(32768)

            self.session.connection.send = send
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(self.session.invoke_file(request, 0.05, maximum), 1)
            elapsed = time.monotonic() - start
            if advance:
                self.assertGreaterEqual(elapsed, 0.14)
            self.assertFalse(self.session._file_deadlines)
            self.assertEqual(list(self.session.results), [1])

    async def test_cancellation_and_nonstandard_reader(self):
        request = object()

        async def invoke(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], 120)
            raise asyncio.CancelledError()

        self.session.invoke = invoke
        with self.assertRaises(asyncio.CancelledError):
            await self.session.invoke_file(request, 40, 120)
        self.assertFalse(self.session._file_deadlines)
        self.session.connection.protocol.reader = None
        self.session.invoke = AsyncMock()
        await self.session.invoke_file(request, 40, 120)
        self.session.invoke.assert_awaited_once_with(
            request, retries=0, timeout=40, sleep_threshold=0
        )

    async def test_rearm_does_not_wake_prior_request_or_peer(self):
        original_timer = self.deadline.timer
        other = self.session.results[2] = Result()
        self.deadline.arm(2)
        self.assertTrue(original_timer.cancelled())
        self.check_now()
        self.assertFalse(self.result.event.is_set())
        self.assertTrue(other.event.is_set())

    async def test_disconnected_transport_cannot_prolong_wait(self):
        await self.reader.read(32768)
        self.session.connection = None
        self.check_now()
        self.assertTrue(self.result.event.is_set())
        request = object()
        self.session.invoke = AsyncMock()
        await self.session.invoke_file(request, 40, 120)
        self.session.invoke.assert_awaited_once_with(
            request, retries=0, timeout=40, sleep_threshold=0
        )

    async def test_small_rpc_and_retries_keep_existing_timeouts(self):
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(folder, timeout=90)
            engine._connection = AsyncMock(return_value=self.session)
            self.session.invoke_file = AsyncMock(
                return_value=raw.types.upload.File(
                    type=raw.types.storage.FileUnknown(), mtime=0, bytes=b"file"
                )
            )
            self.session.invoke = AsyncMock(return_value=self.session.invoke_file.return_value)
            for attempt in (0, 1, 2):
                await engine._fetch(self.client, 4, None, 0, attempt=attempt)
            self.assertEqual(
                [c.args[1:] for c in self.session.invoke_file.await_args_list],
                [(40, 90), (80, 90), (90, 90)],
            )
            await engine._fetch(self.client, 4, None, 0, limit=SMALL_REQUEST)
            self.assertEqual(self.session.invoke.await_count, 1)
            self.assertEqual(self.session.invoke.await_args.kwargs["timeout"], 40)
            self.assertEqual(self.session.invoke.await_args.args[0].limit, SMALL_REQUEST)
            self.assertFalse(engine.submitted)
