"""Local-only checks for media routing, framing and ordinary proxy fallback."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import yaml
from pyrogram.connection.transport import TCPAbridged

from module.anytls_media import Stream, load_nodes, _frame
from module.media_routes import DEFAULT, TTL, MediaRoutes, party_routes
from module.telegram_session import MediaConnections, _NodeTransport, get_session
from module.pyrogram_extension import HookClient, HookSession
from module.engine_v2 import Engine


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "config.yaml"
        self.cache = self.root / "scores.json"
        self.spec = dict(
            type="anytls", name="one", server="a.invalid", password="TEST_TOKEN", port=443
        )
        self.profile = dict(
            mode="rule",
            proxies=[self.spec, dict(self.spec, name="two", port=8443)],
            **{"mixed-port": 7890}
        )
        self.path.write_text(yaml.safe_dump(self.profile))
        self.routes = MediaRoutes(self.path, self.cache, 7890)
        self.a, self.b = self.routes.nodes

    def score(self, dc, key, value, age=0):
        self.routes.rates[dc, key] = (value, time.time() - age)

    def test_rate_not_latency_and_no_secrets_in_cache(self):
        self.score(4, self.a, 100)
        self.score(4, self.b, 300)
        self.score(5, self.a, 450)
        self.score(5, self.b, 80)
        self.routes.save()
        restored = MediaRoutes(self.path, self.cache, 7890)
        self.assertEqual((restored.choose(4), restored.choose(5)), (self.b, self.a))
        for secret in ["TEST_TOKEN", "a.invalid", "one", "two"]:
            self.assertNotIn(secret, self.cache.read_text() + repr(list(self.routes.nodes)))
        self.assertNotIn("TEST_TOKEN", repr(list(restored.nodes.values())))

    def test_expiry_quarantine_and_original_proxy(self):
        self.score(4, self.a, 100, TTL + 1)
        self.score(4, self.b, 25)
        self.score(4, DEFAULT, 15)
        self.routes.prepare(4)
        self.assertEqual(self.routes.take(4).key, self.b)
        self.routes.failed(4)
        self.assertTrue(self.routes.due(4))
        self.assertEqual(self.routes.choose(4), DEFAULT)

    def test_profile_removed_unsupported_nodes_or_broken_cache(self):
        self.cache.write_text("not json")
        self.profile["proxies"] = [
            dict(self.spec, type="http"),
            dict(self.spec, **{"dialer-proxy": "other"}),
        ]
        self.path.write_text(yaml.safe_dump(self.profile))
        self.assertFalse(load_nodes(self.path, 7890))
        self.path.unlink()
        self.routes.prepare(4)
        self.assertIsNone(self.routes.take(4))
        self.assertFalse(MediaRoutes(self.path, self.cache, 7890).rates)

    def test_disable_and_nonlocal_proxy(self):
        engine = Obj(root=self.root)
        for cfg, proxy in [
            ({}, {}),
            ({"clash_auto_select": True}, dict(scheme="socks5", hostname="remote", port=7890)),
        ]:
            self.assertIsNone(party_routes(Obj(config=cfg, proxy=proxy), engine))

    def test_switch_after_two_poor_windows_not_one(self):
        self.score(4, self.a, 500000)
        self.score(4, self.b, 300000)
        self.routes.prepare(4)
        self.routes.take(4)
        t = time.monotonic()
        self.routes.changed[4] = t - 100
        self.routes.record(4, t, t + 20, 1048576)
        self.assertFalse(self.routes.due(4))
        self.routes.record(4, t + 20, t + 40, 1048576)
        self.assertTrue(self.routes.due(4))
        self.routes.prepare(4)
        self.assertEqual(self.routes.take(4).key, self.b)

    def test_overlapping_requests_and_idle_gap(self):
        self.routes.prepare(4)
        self.routes.take(4)
        self.routes.record(4, 0, 5, 1048576)
        self.routes.record(4, 1, 10, 1048576)
        self.routes.record(4, 100, 106, 1048576)
        self.assertAlmostEqual(self.routes.rates[4, self.a][0], 3 * 1048576 / 16)

    def test_keep_account_proxy_and_fall_back_once(self):
        factory = MediaConnections(lambda **kw: Obj(**kw))
        factory.routes = self.routes
        self.routes.prepare(4)
        common = dict(
            dc_id=4,
            test_mode=False,
            ipv6=False,
            protocol_factory=TCPAbridged,
            proxy={"hostname": "127.0.0.1"},
        )
        main = factory(media=False, **common)
        self.assertIs(main.protocol_factory, TCPAbridged)
        self.assertEqual(main.proxy, common["proxy"])
        trial = factory(media=True, **common)
        self.assertIs(trial.protocol_factory.func, _NodeTransport)
        fallback = factory(media=True, **common)
        self.assertTrue(fallback.media)
        self.assertEqual(self.routes.current[4], DEFAULT)
        self.assertEqual(fallback.proxy, common["proxy"])
        self.assertIn((4, self.a), self.routes.blocked)

    async def test_shared_primary_address_uses_normal_path(self):
        client = HookClient("test", in_memory=True, api_id=1, api_hash="test")
        client.connection_factory.routes = self.routes
        client.storage.dc_id = AsyncMock(return_value=5)
        client.storage.test_mode = AsyncMock(return_value=False)
        client.storage.auth_key = AsyncMock(return_value=bytes(256))
        with patch.object(HookSession, "start", AsyncMock()):
            await get_session(client, 5)
        self.assertFalse(self.routes.armed)

    async def test_no_switch_while_other_requests_are_active(self):
        client = HookClient("test", in_memory=True, api_id=1, api_hash="test")
        client.connection_factory.routes = self.routes
        self.routes.reselect.add(4)
        engine = Engine(self.root)
        session = Obj(results={}, stop=AsyncMock())
        client.media_sessions[4] = session
        engine.outstanding[client, 4] = 2
        self.assertIs(await engine._connection(client, 4), session)
        session.stop.assert_not_awaited()
        session.results[1] = object()
        engine.outstanding[client, 4] = 1
        self.assertIs(await engine._connection(client, 4), session)
        session.stop.assert_not_awaited()
        session.results.clear()
        with patch("module.engine_v2.get_session", AsyncMock()) as start:
            await engine._connection(client, 4)
            start.assert_awaited_once()
        session.stop.assert_awaited_once()

    async def test_stream_controls_tail_eof_and_writes(self):
        reader = asyncio.StreamReader()
        writer = Obj(write=Mock(), drain=AsyncMock())
        stream = Stream(reader, writer)
        reader.feed_data(
            _frame(10, 0, b"v=2")
            + _frame(8, 0)
            + _frame(7, 1)
            + _frame(2, 1, b"abcd")
            + _frame(3, 1)
        )
        self.assertEqual(await stream.read(3), b"abc")
        self.assertEqual(await stream.read(3), b"d")
        self.assertEqual(await stream.read(3), b"")
        writer.write.assert_called_once_with(_frame(9, 0))
        writer.write.reset_mock()
        stream.write(bytes(66000))
        self.assertEqual(writer.write.call_count, 2)

    async def test_bad_ack_and_truncated_data_fail_closed(self):
        for packet in [_frame(7, 1, b"error"), _frame(2, 1, b"xx")[:5]]:
            reader = asyncio.StreamReader()
            reader.feed_data(packet)
            reader.feed_eof()
            self.assertEqual(await Stream(reader, None).read(8), b"")

    def test_short_bursts_do_not_replace_sustained_measurement(self):
        self.score(4, self.a, 32768)
        self.routes.prepare(4)
        self.routes.take(4)
        self.routes.record(4, 100, 120, 131072)
        self.assertEqual(self.routes.rates[4, self.a][0], 32768)
        self.routes.record(4, 120, 140, 917504)
        self.assertLess(self.routes.rates[4, self.a][0], 32768)

    def test_do_not_force_a_slower_node(self):
        self.score(4, self.a, 10000)
        self.score(4, self.b, 15000)
        self.score(4, DEFAULT, 30000)
        self.routes.prepare(4)
        self.assertIsNone(self.routes.take(4))
        self.assertEqual(self.routes.current[4], DEFAULT)

    def test_file_boundary_rechecks_profile_and_does_not_add_probe_downloads(self):
        self.routes.prepare(4)
        self.routes.take(4)
        self.score(4, self.a, 32768)
        self.routes.next_trial[4] = 0
        self.routes.file_boundary(4, 128 * 1024)
        self.assertFalse(self.routes.due(4))
        self.routes.file_boundary(4, 8 * 1048576)
        self.assertTrue(self.routes.due(4))
        self.routes.prepare(4)
        self.assertEqual(self.routes.take(4).key, self.b)
        self.assertFalse(self.routes.due(4))

    def test_tun_and_unmatched_ports_disable_import(self):
        self.assertFalse(load_nodes(self.path, 7891))
        self.profile["tun"] = {"enable": True}
        self.path.write_text(yaml.safe_dump(self.profile))
        self.assertFalse(load_nodes(self.path, 7890))

    async def test_media_tunnel_frames_only_the_selected_connection(self):
        from module.anytls_media import open_media

        writer = Obj(write=Mock(), drain=AsyncMock(), close=Mock())
        with patch(
            "module.anytls_media.asyncio.open_connection",
            AsyncMock(return_value=(asyncio.StreamReader(), writer)),
        ) as dial:
            node = self.routes.nodes[self.a]
            stream = await open_media(node, ("149.154.164.250", 443))
            self.assertEqual(dial.await_args.args, (node.host, node.port))
            self.assertTrue(dial.await_args.kwargs["ssl"].check_hostname)
            self.assertEqual(writer.write.call_count, 2)
            stream.close()
            writer.close.assert_called_once()
            with self.assertRaises(OSError):
                await open_media(node, ("127.0.0.1", 443))
            self.assertEqual(dial.await_count, 1)
