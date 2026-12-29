"""Exercise clock recovery through encrypted MTProto responses."""
import os
import time
import unittest
from hashlib import sha256
from unittest.mock import AsyncMock, patch

from pyrogram import raw
from pyrogram.crypto import aes, mtproto
from pyrogram.errors import BadMsgNotification, SecurityCheckMismatch
from pyrogram.raw.core import Long, Message
from pyrogram.session.session import Result

from module.pyrogram_extension import HookClient, HookSession
from module.telegram_session import get_session


def server_packet(session, body, timestamp):
    message = Message(body, (int(timestamp * 2**32) & ~3) | 1, 1, len(body))
    data = Long(session.salt) + session.session_id + message.write()
    data += os.urandom(-(len(data) + 12) % 16 + 12)
    msg_key = sha256(session.auth_key[96:128] + data).digest()[8:24]
    key, iv = mtproto.kdf(session.auth_key, msg_key, False)
    return session.auth_key_id + msg_key + aes.ige256_encrypt(data, key, iv)


class SessionClockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = HookClient("clock-test", api_id=123, api_hash="test", in_memory=True)
        self.session = HookSession(self.client, 2, bytes(range(256)), False)
        self.session.is_started.set()
        self.session.connection = type("Connection", (), {})()
        self.session.connection.close = AsyncMock()
        self.sent = []

        def pack(message, *args):
            self.sent.append(message)
            return b"request"

        self.pack_patch = patch.object(mtproto, "pack", side_effect=pack)
        self.pack_patch.start()
        self.addCleanup(self.pack_patch.stop)

    async def run_clock_recovery(self, code, skew, established=False):
        server_now = time.time() + skew
        if established:
            self.session.stored_msg_ids.append((int(server_now - 1) << 32) | 1)

        async def respond(payload):
            request = self.sent[-1]
            if len(self.sent) == 1:
                response = raw.types.BadMsgNotification(
                    bad_msg_id=request.msg_id, bad_msg_seqno=request.seq_no,
                    error_code=code,
                )
            else:
                response = raw.types.Pong(msg_id=request.msg_id, ping_id=7)
            await self.session.handle_packet(server_packet(
                self.session, response, server_now + len(self.sent) * 0.01))

        self.session.connection.send = respond
        result = await self.session.send(raw.functions.Ping(ping_id=7), timeout=0.1)
        self.assertIsInstance(result, raw.types.Pong)
        self.assertEqual(len(self.sent), 2)
        self.assertLess(abs(self.sent[-1].msg_id / 2**32 - server_now), 1)
        self.assertEqual(self.sent[-1].msg_id % 4, 0)
        self.assertFalse(self.session.results)
        self.session.connection.close.assert_not_awaited()

    async def test_clock_ahead_is_corrected_and_request_is_resent(self):
        await self.run_clock_recovery(17, -600)

    async def test_clock_behind_is_corrected_and_request_is_resent(self):
        await self.run_clock_recovery(16, 600)

    async def test_established_session_accepts_matching_time_correction(self):
        await self.run_clock_recovery(17, -600, established=True)

    async def test_startup_pong_syncs_clock_before_ordinary_response(self):
        # A client 35s behind is within the server's 300s request window,
        # so it gets a Pong, not a BadMsgNotification. The next reply must
        # still fit the client's much narrower 30s incoming window.
        server_now = time.time() + 35

        async def respond(payload):
            request = self.sent[-1]
            if len(self.sent) == 1:
                response = raw.types.Pong(msg_id=request.msg_id, ping_id=7)
            else:
                response = raw.types.RpcResult(
                    req_msg_id=request.msg_id, result=raw.types.DataJSON(data="ok"))
            await self.session.handle_packet(server_packet(
                self.session, response, server_now + len(self.sent) * 0.01))

        self.session.connection.send = respond
        await self.session.send(raw.functions.Ping(ping_id=7), timeout=0.1)
        self.assertLess(abs(self.session._now() - server_now), 1)
        result = await self.session.send(raw.functions.help.GetConfig(), timeout=0.1)
        self.assertEqual(result.data, "ok")
        self.session.connection.close.assert_not_awaited()

    async def test_matching_pong_can_refresh_an_established_clock(self):
        server_now = time.time() + 35
        self.session._clock_base = (time.time(), time.monotonic())
        self.session.stored_msg_ids.append((int(server_now - 1) << 32) | 1)
        self.session.results[123] = Result()
        await self.session.handle_packet(server_packet(
            self.session, raw.types.Pong(msg_id=123, ping_id=7), server_now))
        self.assertLess(abs(self.session._now() - server_now), 1)
        self.session.connection.close.assert_not_awaited()

    async def test_unsolicited_future_pong_cannot_change_clock(self):
        self.session.stored_msg_ids.append((int(time.time() - 1) << 32) | 1)
        await self.session.handle_packet(server_packet(
            self.session, raw.types.Pong(msg_id=123, ping_id=7), time.time() + 35))
        self.assertIsNone(self.session._clock_base)
        self.session.connection.close.assert_awaited_once()

    async def test_unsolicited_error_cannot_change_clock(self):
        error = raw.types.BadMsgNotification(bad_msg_id=123, bad_msg_seqno=1, error_code=17)
        await self.session.handle_packet(server_packet(self.session, error, time.time() - 600))
        self.assertIsNone(self.session._clock_base)

    async def test_invalid_authenticated_data_cannot_change_clock(self):
        self.session.results[123] = Result()
        error = raw.types.BadMsgNotification(bad_msg_id=123, bad_msg_seqno=1, error_code=17)
        packet = bytearray(server_packet(self.session, error, time.time() - 600))
        packet[8] ^= 1
        with self.assertRaises((SecurityCheckMismatch, ValueError, KeyError)):
            await self.session.handle_packet(bytes(packet))
        self.assertIsNone(self.session._clock_base)

    async def test_replayed_error_does_not_correct_clock_twice(self):
        self.session.results[123] = Result()
        error = raw.types.BadMsgNotification(bad_msg_id=123, bad_msg_seqno=1, error_code=17)
        packet = server_packet(self.session, error, time.time() - 600)
        await self.session.handle_packet(packet)
        generation = self.session._clock_generation
        await self.session.handle_packet(packet)
        self.assertEqual(self.session._clock_generation, generation)

    async def test_ordinary_old_response_still_fails_time_validation(self):
        server_now = time.time() - 600
        self.session.stored_msg_ids.append((int(server_now - 1) << 32) | 1)
        await self.session.handle_packet(server_packet(
            self.session, raw.types.Pong(msg_id=123, ping_id=7), server_now))
        self.session.connection.close.assert_awaited_once()

    def test_message_ids_are_monotonic_when_local_clock_moves_back(self):
        with patch.object(self.session, "_now", side_effect=[2000, 1000]):
            first = self.session.msg_factory(raw.functions.Ping(ping_id=7))
            second = self.session.msg_factory(raw.functions.Ping(ping_id=8))
        self.assertGreater(second.msg_id, first.msg_id)
        self.assertEqual(second.msg_id % 4, 0)

    async def test_media_session_inherits_corrected_clock(self):
        self.session._clock_base = (time.time() - 600, time.monotonic())
        self.client.session = self.session
        self.client.storage.dc_id = AsyncMock(return_value=2)
        self.client.storage.test_mode = AsyncMock(return_value=False)
        self.client.storage.auth_key = AsyncMock(return_value=self.session.auth_key)
        with patch.object(HookSession, "start", AsyncMock()):
            media = await get_session(self.client, 2)
        self.assertIsInstance(media, HookSession)
        self.assertLess(abs(media._now() - self.session._now()), 0.1)
        self.assertIs(await get_session(self.client, 2), media)

    async def test_unrecoverable_notification_raises_protocol_error(self):
        async def respond(payload):
            request = self.sent[-1]
            error = raw.types.BadMsgNotification(
                bad_msg_id=request.msg_id, bad_msg_seqno=request.seq_no, error_code=32)
            await self.session.handle_packet(server_packet(self.session, error, time.time()))

        self.session.connection.send = respond
        with self.assertRaises(BadMsgNotification):
            await self.session.send(raw.functions.Ping(ping_id=7), timeout=0.1)
        self.assertEqual(len(self.sent), 1)

    async def test_repeated_time_errors_stop_after_bounded_retries(self):
        async def respond(payload):
            request = self.sent[-1]
            error = raw.types.BadMsgNotification(
                bad_msg_id=request.msg_id, bad_msg_seqno=request.seq_no, error_code=17)
            await self.session.handle_packet(server_packet(
                self.session, error, time.time() + len(self.sent) * 0.01))

        self.session.connection.send = respond
        with self.assertRaises(BadMsgNotification):
            await self.session.send(raw.functions.Ping(ping_id=7), timeout=0.1)
        self.assertLessEqual(len(self.sent), 4)

    async def test_get_me_failure_disconnects_before_propagating(self):
        self.client.connect = AsyncMock(return_value=True)
        self.client.storage.is_bot = AsyncMock(return_value=False)
        self.client.invoke = AsyncMock()
        self.client.get_me = AsyncMock(side_effect=BadMsgNotification(17))
        self.client.disconnect = AsyncMock()
        with self.assertRaises(BadMsgNotification):
            await self.client.start()
        self.client.disconnect.assert_awaited_once()
