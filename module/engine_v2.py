"""Resumable MTProto downloads. One Engine per application event loop."""
import asyncio
import hashlib
import os
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, closing
from pathlib import Path

from loguru import logger
from pyrogram import raw
from pyrogram.errors import FloodWait, FloodPremiumWait, InternalServerError, ServiceUnavailable
from pyrogram.file_id import FileId, FileType

from module.telegram_session import HookSession, get_session

BLOCK = 1 << 20
SMALL_REQUEST = BLOCK // 8
START_REQUEST = BLOCK // 4
# At 10 KiB/s a 256 KiB reply takes 25.6s, leaving 14.4s before timeout.
SHRINK_BELOW = 10 * 1024
FULL_SPEED = 256 * 1024
FLOOD = (FloodWait, FloodPremiumWait)


def _small_unit(unit, previous_speed, speed):
    """Recover one step after two good windows. Shrink on a single slow one."""
    if speed < SHRINK_BELOW:
        return SMALL_REQUEST
    sustained = min(previous_speed, speed)
    if unit == SMALL_REQUEST:
        return START_REQUEST if sustained >= SHRINK_BELOW else SMALL_REQUEST
    # Keep margin for jitter under the 40 s deadline. At 32 KiB/s a
    # half-block takes 16 s. Drop back below 24 KiB/s (about 21 s).
    if sustained > 32 * 1024:
        return BLOCK // 2
    if speed < 24 * 1024:
        return START_REQUEST
    return unit


def _request_limit(unit, offset):
    """A larger unit must not straddle a 1 MiB checkpoint after a resize."""
    while offset % unit:
        unit //= 2
    return unit


class SlowTransfer(OSError):
    """Yield the worker to another file and resume later."""


class Engine:
    def __init__(self, root, lanes=4, threshold=32 * BLOCK, limit=8, timeout=120):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lanes = max(1, min(8, int(lanes)))
        self.threshold = threshold
        self.ceiling = max(1, min(16, int(limit)))
        self.capacity = min(4, self.ceiling)
        self.admission = asyncio.Lock()
        self.released = asyncio.Event()
        self.spacing = 0.0
        self.next_send = 0.0
        self.grow_at = time.monotonic() + 90
        self.timeout = timeout
        self.cooldown = 0
        self.active = set()
        self.inflight = set()
        self.submitted = set()
        self.reset_needed = set()
        self.transferred = 0
        self.samples = deque(maxlen=2048)
        self.last_progress = time.monotonic()
        self.dc_progress = {}
        self.draining = {}
        self.outstanding = defaultdict(int)
        self.db = self.root / "progress.sqlite3"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs(
                    key TEXT PRIMARY KEY, mid INTEGER, uid TEXT, size INTEGER, dc INTEGER,
                    state TEXT, rate REAL, retries INTEGER, error TEXT, updated REAL);
                CREATE TABLE IF NOT EXISTS blocks(
                    key TEXT, idx INTEGER, digest BLOB, PRIMARY KEY(key,idx));
                CREATE TABLE IF NOT EXISTS retry_queue(
                    chat TEXT, mid INTEGER, due REAL, PRIMARY KEY(chat,mid));
                CREATE TABLE IF NOT EXISTS throttle(id INTEGER PRIMARY KEY, until_time REAL);
                UPDATE jobs SET state='pending' WHERE state='running';
            """)
            row = db.execute("SELECT until_time FROM throttle WHERE id=1").fetchone()
            if row and row[0] > time.time():
                self.cooldown = time.monotonic() + row[0] - time.time()
                self.spacing = 1.0
                self.capacity = min(2, self.ceiling)
                self.grow_at = self.cooldown + 90

    def retry_delay(self, chat, mid, delay=0):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            if delay:
                db.execute("INSERT OR REPLACE INTO retry_queue VALUES(?,?,?)",
                           (str(chat), mid, time.time() + delay))
                return delay
            row = db.execute("SELECT due FROM retry_queue WHERE chat=? AND mid=?",
                             (str(chat), mid)).fetchone()
            return max(0, row[0] - time.time()) if row else 0

    def clear_retry(self, chat, mid):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute("DELETE FROM retry_queue WHERE chat=? AND mid=?", (str(chat), mid))

    async def _connection(self, client, dc):
        # Retire a stalled DC only after its other requests have drained.
        routes = getattr(getattr(client, "connection_factory", None), "routes", None)
        if routes and routes.due(dc) and self.outstanding[client, dc] == 1:
            self.reset_needed.add((client, dc))
        if (client, dc) in self.reset_needed:
            async with client.media_sessions_lock:
                old = client.media_sessions.get(dc)
                if not old or not old.results:
                    self.reset_needed.discard((client, dc))
                    if old:
                        del client.media_sessions[dc]
                        await old.stop()
        return await get_session(client, dc)

    def recent_speed(self):
        now = time.monotonic()
        while self.samples and now - self.samples[0][0] > 8:
            self.samples.popleft()
        if not self.active or not self.samples:
            return 0
        return int(sum(n for _, n in self.samples) / min(8, max(1, now - self.started)))

    def _throttle(self, seconds):
        now = time.monotonic()
        if now >= self.cooldown:
            self.capacity = max(1, self.capacity // 2)
            self.spacing = min(5, max(1, self.spacing * 1.4))
            logger.warning("V2 Telegram 限流 {} 秒，恢复后最多 {} 路，间隔 {:.1f} 秒",
                           seconds, self.capacity, self.spacing)
        self.cooldown = max(self.cooldown, now + seconds)
        self.grow_at = self.cooldown + 90
        with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
            db.execute("INSERT OR REPLACE INTO throttle VALUES(1,?)",
                       (time.time() + self.cooldown - now,))

    @asynccontextmanager
    async def _slot(self):
        # FIFO admission avoids a burst from all workers when a wait expires.
        async with self.admission:
            while True:
                now = time.monotonic()
                delay = max(self.cooldown, self.next_send) - now
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
                if len(self.submitted) < self.capacity:
                    self.next_send = now + self.spacing
                    break
                self.released.clear()
                await self.released.wait()
            self.submitted.add(asyncio.current_task())
        try:
            yield
        finally:
            self.submitted.discard(asyncio.current_task())
            self.released.set()

    async def _fetch(self, client, dc, location, index, attempt=0, offset=0, limit=BLOCK):
        async with self._slot():
            key = (client, dc)
            if key in self.draining:
                await self.draining[key].wait()
            while self.cooldown > time.monotonic():
                await asyncio.sleep(self.cooldown - time.monotonic())
            self.outstanding[key] += 1
            timeout = min(self.timeout, 40 * (attempt + 1))
            sent = None
            routes = getattr(getattr(client, "connection_factory", None), "routes", None)
            try:
                session = await self._connection(client, dc)
                sent = time.monotonic()
                request = raw.functions.upload.GetFile(
                    location=location, offset=index * BLOCK + offset, limit=limit)
                if isinstance(session, HookSession) and limit == BLOCK:
                    result = await session.invoke_file(request, timeout, min(self.timeout, 120))
                else:
                    result = await session.invoke(
                        request, retries=0, timeout=timeout, sleep_threshold=0)
                self.dc_progress[key] = time.monotonic()
                if self.dc_progress[key] >= self.grow_at:
                    self.capacity = min(self.ceiling, self.capacity + 1)
                    self.spacing = self.spacing * 0.85 if self.spacing > 0.1 else 0
                    self.grow_at = self.dc_progress[key] + 90
            except (TimeoutError, asyncio.TimeoutError):
                # Drain only if the entire DC stopped delivering data. Never
                # tear down a healthy shared connection for one slow request.
                if sent is not None and self.dc_progress.get(key, 0) < sent:
                    if routes:
                        routes.failed(dc)
                    self.draining.setdefault(key, asyncio.Event())
                raise
            except FLOOD as exc:
                self._throttle(exc.value)
                raise
            finally:
                self.outstanding[key] -= 1
                if not self.outstanding[key] and key in self.draining:
                    if time.monotonic() - self.dc_progress.get(key, 0) >= 35:
                        self.reset_needed.add(key)
                        logger.warning("V2 DC {} 无数据，排空请求后重建媒体连接", dc)
                    self.draining.pop(key).set()
            if not isinstance(result, raw.types.upload.File):
                raise OSError("Unexpected GetFile response: " + type(result).__name__)
            if routes and len(result.bytes) == limit:
                routes.record(dc, sent, self.dc_progress[key], limit)
            return result.bytes

    async def download(self, client, media, destination, mid, progress=None, sample=None):
        dest = Path(destination).absolute()
        target = os.path.normcase(str(dest))
        if target in self.active:
            raise OSError("Destination already being downloaded")
        if not self.active:
            self.started = self.last_progress = time.monotonic()
            self.samples.clear()
        self.active.add(target)
        try:
            fid = FileId.decode(media.file_id)
            size = sample or media.file_size
            uid = media.file_unique_id
            identity = repr((target, uid, fid.media_id, fid.thumbnail_size, size))
            key = hashlib.sha256(identity.encode()).hexdigest()
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Same volume as destination for atomic publication, even across drives.
            staging = self.root if self.root.stat().st_dev == dest.parent.stat().st_dev else dest.parent
            part = staging / ("." + key + ".part")
            with closing(sqlite3.connect(self.db, isolation_level=None)) as db:
                # Lost checkpoints are safe: resume hashes the corresponding bytes.
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("""INSERT INTO jobs VALUES(?,?,?,?,?,'running',0,0,NULL,?)
                    ON CONFLICT(key) DO UPDATE SET state='running',error=NULL,
                    updated=excluded.updated,dc=excluded.dc""",
                    (key, mid, uid, size, fid.dc_id, time.time()))
                try:
                    with part.open("r+b" if part.exists() else "x+b") as stream:
                        stream.truncate(size)
                        await self._transfer(client, fid, size, db, key, stream, progress, mid)
                        stream.flush()
                        os.fsync(stream.fileno())
                    if part.stat().st_size != size:
                        raise OSError("Unexpected final file size")
                    if dest.exists():
                        raise FileExistsError(dest)
                    os.rename(part, dest)
                except BaseException as exc:
                    db.execute("UPDATE jobs SET state='pending',error=?,updated=? WHERE key=?",
                               (type(exc).__name__, time.time(), key))
                    raise
                db.execute("DELETE FROM blocks WHERE key=?", (key,))
                db.execute("UPDATE jobs SET state='done',error=NULL,updated=? WHERE key=?", (time.time(), key))
            return str(dest)
        finally:
            self.active.remove(target)

    async def _transfer(self, client, fid, size, db, key, stream, progress, mid):
        constructor = (raw.types.InputPhotoFileLocation if fid.file_type == FileType.PHOTO
                       else raw.types.InputDocumentFileLocation)
        location = constructor(id=fid.media_id, access_hash=fid.access_hash,
                               file_reference=fid.file_reference, thumb_size=fid.thumbnail_size)
        count = (size + BLOCK - 1) // BLOCK
        missing = set(range(count))
        done = 0
        for idx, digest in db.execute("SELECT idx,digest FROM blocks WHERE key=?", (key,)):
            stream.seek(idx * BLOCK)
            data = stream.read(BLOCK)
            if idx in missing and hashlib.sha256(data).digest() == digest:
                missing.remove(idx)
                done += len(data)
            await asyncio.sleep(0)
        resumed = done
        routes = getattr(getattr(client, "connection_factory", None), "routes", None)
        if routes and not self.outstanding.get((client, fid.dc_id)):
            routes.file_boundary(fid.dc_id, size - done)
        maximum = self.lanes if size >= self.threshold else 1
        # Keep the 1 MiB checkpoint format. On a slow link fetch one block
        # in smaller aligned RPCs, so partial replies beat the RPC timeout.
        previous = db.execute("SELECT retries,rate FROM jobs WHERE key=?", (key,)).fetchone()
        small = bool(previous and previous[0] >= 3 and previous[1] < FULL_SPEED)
        # A single socket serializes responses. Four unmeasured 1 MiB RPCs
        # can expire in line before a slow link finishes sending them.
        starting = not small and maximum > 1 and size >= 4 * BLOCK and len(missing) > 1
        width = 1 if small or starting else maximum
        unit = START_REQUEST if starting else SMALL_REQUEST
        previous_speed = 0
        partial = {}
        pending = {}
        failures = {}
        waits = {}
        start = window = time.monotonic()
        base = done
        if progress:
            await progress(done, size)
        logger.info("V2 id={} dc={} resume={}/{} lanes={}", mid, fid.dc_id, done, size, width)
        todo = sorted(missing, reverse=True)
        try:
            while todo or pending:
                while todo and len(pending) < width:
                    if pending and routes and routes.due(fid.dc_id):
                        # Drain existing requests before retiring this connection.
                        break
                    idx = todo.pop()
                    offset = partial.get(idx, 0)
                    limit = _request_limit(unit, offset) if starting or small or offset else BLOCK
                    task = asyncio.create_task(self._fetch(
                        client, fid.dc_id, location, idx, attempt=failures.get(idx, 0),
                        offset=offset, limit=limit))
                    pending[task] = idx, offset, limit
                finished, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    idx, offset, limit = pending.pop(task)
                    block_size = min(BLOCK, size - idx * BLOCK)
                    try:
                        data = task.result()
                        if len(data) != min(limit, block_size - offset):
                            raise OSError("Short media block")
                    except FloodPremiumWait:
                        previous_speed = 0
                        if starting:
                            starting = False
                            small = True
                            unit = SMALL_REQUEST
                        waits[idx] = waits.get(idx, 0) + 1
                        if waits[idx] > 4:
                            raise
                        width = 1
                        todo.append(idx)
                        continue
                    except (OSError, asyncio.TimeoutError, InternalServerError, ServiceUnavailable) as exc:
                        previous_speed = 0
                        width = max(1, width // 2)
                        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and width == 1:
                            starting = False
                            small = True
                            unit = SMALL_REQUEST
                        failures[idx] = failures.get(idx, 0) + 1
                        logger.warning("V2 id={} 分片 {} {}，第 {} 次失败，并发降至 {}",
                                       mid, idx, type(exc).__name__, failures[idx], width)
                        db.execute("UPDATE jobs SET retries=retries+1,error=? WHERE key=?",
                                   (type(exc).__name__, key))
                        if failures[idx] >= 3 or time.monotonic() - window >= 240:
                            self.reset_needed.add((client, fid.dc_id))
                            raise SlowTransfer("Repeated block failures") from exc
                        todo.append(idx)
                        continue
                    failures.pop(idx, None)
                    stream.seek(idx * BLOCK + offset)
                    stream.write(data)
                    stream.flush()
                    if offset + len(data) < block_size:
                        partial[idx] = offset + len(data)
                        todo.append(idx)
                    else:
                        partial.pop(idx, None)
                        if offset:
                            stream.seek(idx * BLOCK)
                            complete = stream.read(block_size)
                            if len(complete) != block_size:
                                raise OSError("Incomplete local block")
                        else:
                            complete = data
                        db.execute("INSERT OR REPLACE INTO blocks VALUES(?,?,?)",
                                   (key, idx, hashlib.sha256(complete).digest()))
                    done += len(data)
                    now = time.monotonic()
                    self.samples.append((now, len(data)))
                    self.transferred += len(data)
                    self.last_progress = now
                    rate = (done - resumed) / max(now - start, 0.001)
                    if starting:
                        starting = False
                        small = rate < FULL_SPEED
                        if not small:
                            width = maximum
                        elif rate >= 64 * 1024:
                            width = min(2, maximum)
                        elif rate < SHRINK_BELOW:
                            unit = SMALL_REQUEST
                    if now - window >= 15 or done == size:
                        speed = (done - base) / max(now - window, 0.001)
                        db.execute("UPDATE jobs SET rate=?,updated=? WHERE key=?", (rate, time.time(), key))
                        logger.info("V2 id={} {:.0f} KiB/s lanes={} {}/{}", mid, speed/1024, width, done, size)
                        # Returning to four 1 MiB RPCs at 64 KiB/s takes
                        # 64 seconds, beyond the first 40-second timeout.
                        # Grow concurrency in small steps before growing RPCs.
                        if speed < 64 * 1024 and done < size:
                            # Only a single outstanding lane gives a usable
                            # estimate of the response time for a larger unit.
                            if width == 1 and small:
                                unit = _small_unit(unit, previous_speed, speed)
                                previous_speed = speed
                            else:
                                previous_speed = 0
                                if speed < SHRINK_BELOW:
                                    unit = SMALL_REQUEST
                            width = max(1, width // 2)
                            small = True
                        else:
                            previous_speed = 0
                            unit = min(unit, START_REQUEST)
                            small = speed < FULL_SPEED
                            width = min(maximum, width + 1)
                        window, base = now, done
                    elif (small and not failures and not self.spacing
                          and done - base >= 2 * BLOCK
                          and done - base >= 2 * FULL_SPEED * (now - window)):
                        # A handshake or a brief stall can hide a fast link.
                        # Require 2 MiB of useful data at >=512 KiB/s. Only
                        # grow the next whole block, never the lane count here.
                        small = False
                    if progress:
                        await progress(done, size)
            if done != size:
                raise OSError("Incomplete transfer")
        finally:
            # Pyrogram 2.1 leaves cancelled send() entries in session.results.
            # Let already submitted RPCs finish under their own timeout.
            if pending:
                for task in pending:
                    if task not in self.submitted:
                        task.cancel()
                drain = asyncio.gather(*pending, return_exceptions=True)
                self.inflight.add(drain)
                drain.add_done_callback(self.inflight.discard)
