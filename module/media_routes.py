"""Downloader-local media routing. No Clash API writes, probes or extra workers."""
import json
import math
import os
import time
from pathlib import Path

import yaml
from loguru import logger

from module.anytls_media import load_nodes


DEFAULT = "default"
TTL = 6 * 3600
BACKOFF = 15 * 60
WINDOW = 15
MIN_BYTES = 1048576  # Short bursts are poor predictors of sustained Telegram rates.


class MediaRoutes:
    """Per-DC, single-client policy. Only rates and opaque profile IDs are persisted."""

    def __init__(self, profile, cache, port):
        self.profile, self.cache, self.port = Path(profile), Path(cache), port
        self.nodes = {}
        self._stamp = None
        self._saved = -60.0
        self.dirty = False
        self.rates = {}
        self.blocked = {}
        self.armed = {}
        self.current = {}
        self.changed = {}
        self.windows = {}
        self.reselect = set()
        self.next_trial = {}
        self.trial = {}
        self._refresh()
        self._restore()

    def _refresh(self):
        try:
            stamp = self.profile.stat().st_mtime_ns
            if stamp != self._stamp:
                nodes = load_nodes(self.profile, self.port)
                self.nodes = {n.key: n for n in nodes}
                self._stamp = stamp
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, yaml.YAMLError):
            self.nodes.clear()
            self._stamp = None

    def _restore(self):
        try:
            with self.cache.open("rb") as f:
                rows = json.loads(f.read(131072))
            if not isinstance(rows, list):
                return
            for dc, key, rate, stamp in rows:
                if (
                    type(dc) is int
                    and isinstance(key, str)
                    and (key in self.nodes or key == DEFAULT)
                    and 0 <= time.time() - stamp < TTL
                    and math.isfinite(rate)
                    and 1 <= rate < 1e12
                ):
                    self.rates[dc, key] = (float(rate), float(stamp))
        except (OSError, ValueError, TypeError, OverflowError):
            pass

    def save(self):
        rows = [
            [dc, key, rate, stamp]
            for (dc, key), (rate, stamp) in self.rates.items()
            if 0 <= time.time() - stamp < TTL and (key in self.nodes or key == DEFAULT)
        ]
        try:
            tmp = self.cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows), encoding="utf8")
            os.replace(tmp, self.cache)
            self.dirty = False
        except OSError:
            logger.warning("无法保存选线成绩，本次继续使用内存记录")

    def _rank(self, dc):
        now = time.time()
        return {
            key: rate
            for (which, key), (rate, stamp) in self.rates.items()
            if which == dc
            and 0 <= now - stamp < TTL
            and (key in self.nodes or key == DEFAULT)
            and self.blocked.get((dc, key), 0) <= now
        }

    def choose(self, dc):
        ranks = self._rank(dc)
        if not self.nodes:
            return DEFAULT
        if ranks:
            return max(ranks, key=ranks.get)
        # A different DC's speeds only order the untested candidates, never
        # masquerade as measurements of the requested DC.
        hints = self._rank(4)
        available = [k for k in self.nodes if self.blocked.get((dc, k), 0) <= time.time()]
        return max(available, key=lambda k: hints.get(k, 0), default=DEFAULT)

    def prepare(self, dc):
        self._refresh()
        choice = self.trial.pop(dc, None)
        self.armed[dc] = choice if choice == DEFAULT or choice in self.nodes else self.choose(dc)
        self.reselect.discard(dc)
        self.windows.pop(dc, None)

    def take(self, dc):
        """A failed connection's startup retry must go through the original SOCKS proxy."""
        planned = dc in self.armed
        key = self.armed.pop(dc, DEFAULT)
        previous = self.current.get(dc)
        if not planned and previous and previous != DEFAULT:
            self.blocked[dc, previous] = time.time() + BACKOFF
        self.current[dc] = key
        self.windows.pop(dc, None)
        self.changed[dc] = time.monotonic()
        self.next_trial[dc] = self.changed[dc] + 600
        node = self.nodes.get(key)
        logger.info("Telegram 媒体 DC{} 使用 {}", dc, node.name if node else "原 Clash 代理")
        return node

    def failed(self, dc):
        key = self.current.get(dc)
        if key is not None:
            self.blocked[dc, key] = time.time() + BACKOFF
            self.reselect.add(dc)

    def record(self, dc, started, finished, size):
        """Aggregate overlapping RPCs over wall time, without double counting waits."""
        key = self.current.get(dc)
        if not key or not size or finished <= started or not self.nodes:
            return
        end, elapsed, count, slow = self.windows.get(dc, (started, 0, 0, 0))
        # The union of active intervals excludes idle time between downloads.
        elapsed += max(0, finished - max(started, end))
        count += size
        if (elapsed < WINDOW and count < 4 * 1048576) or count < MIN_BYTES:
            self.windows[dc] = finished, elapsed, count, slow
            return
        rate = count / max(elapsed, 0.001)
        # Do not turn one transient burst into a long-lived winner.
        previous = self._rank(dc).get(key)
        if previous:
            rate = 2 / (1 / previous + 1 / rate)
        self.rates[dc, key] = rate, time.time()
        self.dirty = True
        if finished - self._saved >= 60:
            self.save()
            self._saved = finished
        ranks = self._rank(dc)
        best = max(ranks.values(), default=0)
        slow = slow + 1 if rate < best * 0.7 or rate < 128 * 1024 else 0
        self.windows[dc] = finished, 0, 0, slow
        if slow >= 2 and finished - self.changed[dc] >= 60:
            if best > rate * 1.3:
                self.reselect.add(dc)
            elif rate < 128 * 1024 and finished >= self.next_trial[dc]:
                self._try_unmeasured(dc)

    def _try_unmeasured(self, dc):
        ranked = self._rank(dc)
        hints = self._rank(4)
        unknown = [
            key
            for key in (DEFAULT, *self.nodes)
            if key not in ranked and self.blocked.get((dc, key), 0) <= time.time()
        ]
        if unknown:
            self.trial[dc] = max(
                unknown, key=lambda k: hints.get(k, 0) or (1 if k != DEFAULT else 0)
            )
            self.reselect.add(dc)

    def file_boundary(self, dc, size):
        """Explore stale/new nodes only with needed data on large, idle transfers."""
        if size < 4 * 1048576 or dc not in self.current or dc in self.reselect:
            return
        now = time.monotonic()
        if now < self.next_trial[dc]:
            return
        self.next_trial[dc] = now + 600
        self._refresh()
        if self.current[dc] != DEFAULT and self.current[dc] not in self.nodes:
            self.reselect.add(dc)
        elif self.choose(dc) != self.current[dc]:
            self.reselect.add(dc)
        else:
            self._try_unmeasured(dc)

    def due(self, dc):
        if dc in self.reselect:
            return True
        if dc not in self.current:
            return False
        if time.monotonic() - self.changed[dc] >= TTL:
            self._refresh()
            self.changed[dc] = time.monotonic()
            return self.choose(dc) != self.current[dc]
        return False


def party_routes(app, engine):
    """Opt-in only for this machine's current loopback SOCKS setup."""
    proxy = app.proxy or {}
    if (
        app.config.get("clash_auto_select") is not True
        or not engine
        or not os.getenv("APPDATA")
        or proxy.get("hostname") != "127.0.0.1"
        or proxy.get("scheme") != "socks5"
        or proxy.get("port") != 7890
        or proxy.get("username")
        or proxy.get("password")
    ):
        return None
    routes = MediaRoutes(
        Path(os.environ["APPDATA"]) / "mihomo-party/work/config.yaml",
        engine.root / "media-routes.json",
        proxy["port"],
    )
    logger.info("下载器独立选线，读取 {} 个兼容节点", len(routes.nodes))
    return routes
