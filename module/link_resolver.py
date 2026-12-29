"""Short-lived, ordered resolution of Telegram message links."""
import time

from pyrogram import errors


# At most one album's worth of targets. Never retain a channel cache across
# batches or reuse a snapshot after a slow transfer, pause or queue handoff.
WINDOW = 10
FRESH_SECONDS = 2.0


async def _lookup(client, peer, ids):
    async def read():
        if isinstance(ids, list):
            return await client.get_messages(peer, ids, replies=0)
        return await client.get_messages(peer, ids)

    try:
        return await read()
    except errors.PeerIdInvalid:
        if not isinstance(peer, int):
            raise
        # A private URL has no access hash. Use the current session's dialogs.
        async for dialog in client.get_dialogs():
            if dialog.chat.id == peer:
                return await read()
        raise


class LinkResolver:
    """Batch by peer within one window, consuming results in input order."""

    def __init__(self, client, posts):
        self.client = client
        self.posts = posts
        self._end = 0
        self._pending = {}
        self._ready = {}

    def invalidate(self):
        self._end = 0
        self._ready.clear()
        self._pending.clear()

    async def get(self, index):
        peer, post, _ = self.posts[index]
        if index >= self._end:
            self.invalidate()
            self._end = min(index + WINDOW, len(self.posts))
            for channel, mid, _ in self.posts[index : self._end]:
                self._pending.setdefault(channel, {})[mid] = None

        ids = self._pending.pop(peer, ())
        if len(ids) > 1:
            try:
                messages = await _lookup(self.client, peer, list(ids))
            except errors.MessageIdInvalid:
                # Isolate an invalid ID without losing its valid neighbours.
                messages = ()
            received = time.monotonic()
            for msg in messages or ():
                if not msg or msg.empty or msg.id not in ids:
                    continue
                if isinstance(peer, int) and msg.chat.id != peer:
                    continue
                self._ready[peer, msg.id] = msg, received

        entry = self._ready.pop((peer, post), None)
        if entry and time.monotonic() - entry[1] < FRESH_SECONDS:
            return entry[0]
        # A batch response may omit deleted items, arrive out of order or
        # expire while another file is downloading. Only refetch this ID.
        return await _lookup(self.client, peer, post)
