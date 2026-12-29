"""MTProto session with server clock correction for Pyrogram's patch fork.

The packet dispatcher is adapted from pyrogram/session/session.py (Dan,
LGPL-3.0-or-later). Keep its authentication and replay checks when updating it.
https://core.telegram.org/mtproto/service_messages_about_messages
"""
import asyncio
import bisect
import logging
import time
from functools import partial
from io import BytesIO

import pyrogram
from pyrogram import raw
from pyrogram.connection.transport import TCPAbridged
from pyrogram.crypto import mtproto
from pyrogram.errors import AuthBytesInvalid, BadMsgNotification, SecurityCheckMismatch
from pyrogram.raw.core import FutureSalts, MsgContainer
from pyrogram.session.auth import Auth
from pyrogram.session.internals.data_center import DataCenter

log = logging.getLogger(__name__)


class _MediaReader:
    """Observe transport progress without retaining or inspecting packet data."""

    def __init__(self, reader):
        self.reader = reader
        self.received = 0
        self.remaining = 0
        self.last_data = 0.0

    async def read(self, size):
        data = await self.reader.read(size)
        # Ignore short control frames, including keepalives. Pyrogram reads
        # the length prefix separately, then requests the remaining body.
        if size >= 16384 and data:
            self.received += len(data)
            self.remaining = size - len(data)
            self.last_data = time.monotonic()
        return data

    def __getattr__(self, name):
        return getattr(self.reader, name)


class _MediaTransport(TCPAbridged):
    async def connect(self, address):
        await super().connect(address)
        self.reader = _MediaReader(self.reader)


def _current_reader(session):
    protocol = getattr(session.connection, "protocol", None)
    return getattr(protocol, "reader", None)


class _NodeTransport(_MediaTransport):
    """The relay replaces the SOCKS socket for this media session only."""

    def __init__(self, *, node, **kwargs):
        super().__init__(**kwargs)
        self.node = node

    async def _connect(self, destination):
        from module.anytls_media import open_media

        self.reader = self.writer = await open_media(self.node, destination)


class _FileDeadline:
    """Keep a slow, advancing media connection within the existing hard cap."""

    def __init__(self, session, reader, timeout, maximum):
        self.session = session
        self.reader = reader
        self.timeout = timeout
        self.maximum = maximum
        self.timer = None

    def arm(self, msg_id):
        self.cancel()
        self.msg_id = msg_id
        self.initial = self.previous = self.reader.received
        self.timer = self.session.loop.call_later(self.timeout, self.check)

    def cancel(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def check(self):
        result = self.session.results.get(self.msg_id)
        if result is None or result.event.is_set():
            return
        current = _current_reader(self.session)
        if (
            current is self.reader
            and current.received - self.previous >= 16384
            and time.monotonic() - current.last_data < 10
        ):
            # At the original timeout, extend only if the observed pace
            # can finish the current frame within the remaining budget.
            # Subsequent checks only check liveness: the next frame might
            # belong to a different request sharing this transport.
            if self.previous == self.initial:
                budget = self.maximum - self.timeout
                if current.remaining * self.timeout > (current.received - self.initial) * budget:
                    result.event.set()
                    return
            self.previous = current.received
            self.timer = self.session.loop.call_later(10, self.check)
            return
        # Wake Pyrogram's original waiter with its empty result. Session.send
        # owns cleanup, timeout handling and all authenticated RPC responses.
        result.event.set()


class MediaConnections:
    """Try the other address of the same DC on each media reconnect.

    Pyrogram creates a fresh transport on every startup retry. Keep the
    session itself in media mode, including auth, clock and shutdown logic.
    """

    def __init__(self, factory):
        self.factory = factory
        self.last_media = {}
        self.routes = None

    def __call__(self, **options):
        if options.get("media"):
            if options.get("protocol_factory") is TCPAbridged:
                options["protocol_factory"] = _MediaTransport
            dc = options["dc_id"]
            args = dc, options["test_mode"], options["ipv6"]
            if self.routes and (dc in self.routes.current or dc in self.routes.armed):
                node = self.routes.take(dc)
                if node is not None:
                    options["protocol_factory"] = partial(_NodeTransport, node=node)
                    connection = self.factory(**options)
                    connection.MAX_CONNECTION_ATTEMPTS = 1
                    return connection
                # Retain the original SOCKS fallback and DC address rotation.
            if DataCenter(*args, True) != DataCenter(*args, False):
                media = not self.last_media.get(args, False)
                if args in self.last_media:
                    log.warning("DC %s 媒体重连，切换至%s地址", dc, "媒体" if media else "常规")
                self.last_media[args] = media
                options["media"] = media
        return self.factory(**options)


class HookSession(pyrogram.session.Session):
    """Recover rejected requests using time from authenticated server packets."""

    CLOCK_RETRIES = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clock_base = getattr(getattr(self.client, "session", None), "_clock_base", None)
        self._clock_generation = 0
        self._last_msg_id = 0
        # A clock correction may resend the same object with a new message ID.
        # Re-arm only its own timer. Other RPCs keep their original timeout.
        self._file_deadlines = {}
        factory = self.msg_factory

        def make_message(body):
            message = factory(body)
            message.msg_id = max(
                (int(self._now() * 2**32) & ~3), self._last_msg_id + 4
            )
            self._last_msg_id = message.msg_id
            deadline = self._file_deadlines.get(id(body))
            if deadline is not None:
                deadline.arm(message.msg_id)
            return message

        self.msg_factory = make_message

    async def invoke_file(self, request, timeout, maximum):
        """V2 only. Do not extend stalled requests or change other RPCs."""
        reader = _current_reader(self)
        if timeout >= maximum or not isinstance(reader, _MediaReader):
            return await self.invoke(request, retries=0, timeout=timeout, sleep_threshold=0)
        deadline = _FileDeadline(self, reader, timeout, maximum)
        self._file_deadlines[id(request)] = deadline
        try:
            return await self.invoke(request, retries=0, timeout=maximum, sleep_threshold=0)
        finally:
            deadline.cancel()
            del self._file_deadlines[id(request)]

    def _now(self):
        if self._clock_base is None:
            return time.time()
        server_time, local_time = self._clock_base
        return server_time + time.monotonic() - local_time

    def _correct_clock(self, message):
        body = message.body
        if isinstance(body, raw.types.BadMsgNotification):
            if body.error_code not in (16, 17):
                return
            request_id = body.bad_msg_id
        elif isinstance(body, raw.types.Pong):
            # A 30..300s slow client can send valid requests but reject the
            # replies. Sync from the authenticated startup Ping response too,
            # even when Telegram did not report a bad client message ID.
            request_id = body.msg_id
        else:
            return
        result = self.results.get(request_id)
        if result is None or result.event.is_set():
            return
        server_time = message.msg_id / 2**32
        difference = server_time - self._now()
        self._clock_base = (server_time, time.monotonic())
        self._clock_generation += 1
        if isinstance(body, raw.types.BadMsgNotification):
            # Rejected future IDs must not force subsequent requests into the future.
            self._last_msg_id = 0
        if abs(difference) >= 1:
            log.warning("Corrected Telegram session clock by %+.1f seconds (%s)",
                        difference, type(body).__name__)

    def start_timeout(self, start_timeout: int):
        """Set the connection startup timeout in seconds."""
        self.START_TIMEOUT = start_timeout

    async def send(self, data, wait_response=True, timeout=pyrogram.session.Session.WAIT_TIMEOUT):
        for attempt in range(self.CLOCK_RETRIES + 1):
            generation = self._clock_generation
            result = await super().send(data, wait_response, timeout)
            if not isinstance(result, raw.types.BadMsgNotification):
                return result
            if (result.error_code in (16, 17)
                    and self._clock_generation > generation
                    and attempt < self.CLOCK_RETRIES):
                continue
            # Never let a service error masquerade as an RPC result (e.g. r.users).
            raise BadMsgNotification(result.error_code)


    async def handle_packet(self, packet):
        data = await self.loop.run_in_executor(
            pyrogram.crypto_executor,
            mtproto.unpack,
            BytesIO(packet),
            self.session_id,
            self.auth_key,
            self.auth_key_id
        )

        messages = (
            data.body.messages
            if isinstance(data.body, MsgContainer)
            else [data]
        )

        log.debug("Received: %s", data)

        for msg in messages:
            if msg.seq_no % 2 != 0:
                if msg.msg_id in self.pending_acks:
                    continue
                else:
                    self.pending_acks.add(msg.msg_id)

            try:
                if len(self.stored_msg_ids) > self.STORED_MSG_IDS_MAX_SIZE:
                    del self.stored_msg_ids[:self.STORED_MSG_IDS_MAX_SIZE // 2]

                if self.stored_msg_ids:
                    if msg.msg_id < self.stored_msg_ids[0]:
                        raise SecurityCheckMismatch("The msg_id is lower than all the stored values")

                    if msg.msg_id in self.stored_msg_ids:
                        raise SecurityCheckMismatch("The msg_id is equal to any of the stored values")

                    self._correct_clock(msg)
                    time_diff = msg.msg_id / 2 ** 32 - self._now()

                    if time_diff > 30:
                        raise SecurityCheckMismatch("The msg_id belongs to over 30 seconds in the future. "
                                                    "Most likely the client time has to be synchronized.")

                    if time_diff < -300:
                        raise SecurityCheckMismatch("The msg_id belongs to over 300 seconds in the past. "
                                                    "Most likely the client time has to be synchronized.")
            except SecurityCheckMismatch as e:
                log.info("Discarding packet: %s", e)
                await self.connection.close()
                return
            else:
                if not self.stored_msg_ids:
                    self._correct_clock(msg)
                bisect.insort(self.stored_msg_ids, msg.msg_id)

            if isinstance(msg.body, (raw.types.MsgDetailedInfo, raw.types.MsgNewDetailedInfo)):
                self.pending_acks.add(msg.body.answer_msg_id)
                continue

            if isinstance(msg.body, raw.types.NewSessionCreated):
                continue

            msg_id = None

            if isinstance(msg.body, (raw.types.BadMsgNotification, raw.types.BadServerSalt)):
                msg_id = msg.body.bad_msg_id
            elif isinstance(msg.body, (FutureSalts, raw.types.RpcResult)):
                msg_id = msg.body.req_msg_id
            elif isinstance(msg.body, raw.types.Pong):
                msg_id = msg.body.msg_id
            else:
                if self.client is not None:
                    self.loop.create_task(self.client.handle_updates(msg.body))

            if msg_id in self.results:
                self.results[msg_id].value = getattr(msg.body, "result", msg.body)
                self.results[msg_id].event.set()

        if len(self.pending_acks) >= self.ACKS_THRESHOLD:
            log.debug("Sending %s acks", len(self.pending_acks))

            try:
                await self.send(raw.types.MsgsAck(msg_ids=list(self.pending_acks)), False)
            except OSError:
                pass
            else:
                self.pending_acks.clear()


async def get_session(client, dc_id):
    """Use the corrected session clock for media DCs as well as startup.

    Adapted from pyrogram/methods/messages/inline_session.py (same license).
    """
    async with client.media_sessions_lock:
        if client.media_sessions.get(dc_id):
            return client.media_sessions[dc_id]

        primary_dc = await client.storage.dc_id()
        test_mode = await client.storage.test_mode()
        auth_key = (
            await Auth(client, dc_id, test_mode).create()
            if dc_id != primary_dc else await client.storage.auth_key()
        )
        routes = getattr(getattr(client, "connection_factory", None), "routes", None)
        if routes and not test_mode and client.protocol_factory is TCPAbridged:
            # Never use an alternate IP for the account's primary connection.
            # For the primary DC require a distinct dedicated media endpoint.
            args = dc_id, test_mode, client.ipv6
            if dc_id != primary_dc or DataCenter(*args, True) != DataCenter(*args, False):
                routes.prepare(dc_id)
        session = HookSession(client, dc_id, auth_key, test_mode, is_media=True)
        if routes and dc_id in routes.armed:
            session.START_TIMEOUT = max(session.START_TIMEOUT, 6)
        # Pyrogram retries startup forever by default. Bound the time spent
        # holding the shared media lock when both DC addresses are down.
        try:
            await asyncio.wait_for(session.start(), timeout=35)
            if dc_id != primary_dc:
                for _ in range(3):
                    exported_auth = await client.invoke(
                        raw.functions.auth.ExportAuthorization(dc_id=dc_id)
                    )
                    try:
                        await session.invoke(raw.functions.auth.ImportAuthorization(
                            id=exported_auth.id, bytes=exported_auth.bytes))
                    except AuthBytesInvalid:
                        continue
                    break
                else:
                    raise AuthBytesInvalid
        except BaseException:
            if session.connection is not None:
                await session.stop()
            raise
        client.media_sessions[dc_id] = session
        return session
