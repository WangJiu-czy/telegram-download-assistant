"""Normal work first, then fill free workers with eligible retries."""
import asyncio
import heapq
from itertools import count
import time


class DownloadQueue:
    """All methods run on the downloader's event loop."""

    def __init__(self, backfill_limit=1):
        self.backfill_limit = backfill_limit
        self.main = asyncio.Queue()
        self.links = asyncio.Queue()
        self._link_keys = set()
        # A sequence number preserves insertion order on tied deadlines.
        # Message objects and mixed-type chat IDs must never be compared.
        self.backfill = []
        self._order = count()
        self._backfill_keys = set()
        self._active_main = 0
        self._active_backfill = 0
        self._scans = 0
        self._changed = asyncio.Event()

    @staticmethod
    def _key(item):
        message, node = item
        return node.chat_id, message.id

    @property
    def has_backfill(self):
        return bool(self._backfill_keys)

    def contains_backfill(self, chat_id, message_id):
        """Includes delayed and currently running retries."""
        return (chat_id, message_id) in self._backfill_keys

    def begin_scan(self):
        self._scans += 1

    def end_scan(self):
        self._scans -= 1
        self._changed.set()

    async def put(self, item):
        await self.main.put(item)
        self._changed.set()

    def contains_link(self, chat_id, message_id):
        return (chat_id, message_id) in self._link_keys

    async def put_link(self, item):
        key = self._key(item)
        if key in self._link_keys:
            return False
        self._link_keys.add(key)
        self.links.put_nowait(item)
        self._changed.set()
        return True

    def link_done(self, item):
        self._link_keys.discard(self._key(item))
        self.links.task_done()
        self._changed.set()

    async def put_backfill(self, item, delay=0):
        key = self._key(item)
        if key in self._backfill_keys:
            return False
        self._backfill_keys.add(key)
        deadline = time.monotonic() + max(0, delay)
        heapq.heappush(self.backfill, (deadline, next(self._order), item))
        self._changed.set()
        return True

    async def get(self):
        while True:
            self._changed.clear()
            try:
                item = self.main.get_nowait()
            except asyncio.QueueEmpty:
                pass
            else:
                self._active_main += 1
                return item, False

            delay = None
            if (self.backfill and not self._scans and not self._link_keys
                    and self._active_backfill < self.backfill_limit
                    and (self.backfill_limit > 1 or not self._active_main)):
                ready = self.backfill[0][0]
                delay = max(0, ready - time.monotonic())
                if delay == 0:
                    _, _, item = heapq.heappop(self.backfill)
                    self._active_backfill += 1
                    return item, True
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def task_done(self, item, is_backfill):
        if is_backfill:
            self._active_backfill -= 1
            self._backfill_keys.discard(self._key(item))
        else:
            self._active_main -= 1
            self.main.task_done()
        self._changed.set()
