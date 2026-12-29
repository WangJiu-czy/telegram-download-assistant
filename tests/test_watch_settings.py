"""Exercise the watch picker, config round trips and per-chat retry safety offline."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from module import watch_settings as w
from module.app import Application, ChatDownloadConfig


RAW = b"""chat:
- chat_id: me
  last_read_message_id: 75
  download_filter: message_id > 65
watch_new_messages: true
watch_interval_seconds: 15
save_path: test
"""


class FakeClient:
    async def get_chat_history(self, key, limit):
        assert key == -1000000000001 and limit == 1
        yield Obj(id=103)

    async def invoke(self, request):
        t = w.raw.types
        peer = t.PeerChannel(channel_id=1)
        dialog = t.Dialog(peer=peer, top_message=1, read_inbox_max_id=0, read_outbox_max_id=0,
                          unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
                          notify_settings=t.PeerNotifySettings())
        channel = t.Channel(id=1, title="Demo", username="test_chan", date=0,
                            photo=t.ChatPhotoEmpty(), restriction_reason=[], usernames=[])
        return t.messages.Dialogs(dialogs=[dialog], messages=[], users=[], chats=[channel])

    async def stop(self):
        pass


class WatchSettings(unittest.IsolatedAsyncioTestCase):
    async def test_switch_and_resume(self):
        raw = await w.prepare_config(RAW, [-1000000000001], 30, FakeClient())
        data = w.read_config(raw)
        self.assertEqual(data["chat"], [{"chat_id": -1000000000001, "last_read_message_id": 104}])
        self.assertEqual(data["watch_paused"], w.read_config(RAW)["chat"])
        self.assertEqual(data["watch_interval_seconds"], 30)
        restored = w.read_config(await w.prepare_config(raw, ["me", -1000000000001], 15, None))
        self.assertEqual(restored["chat"][0], w.read_config(RAW)["chat"][0])
        self.assertNotIn("watch_paused", restored)
        self.assertEqual(restored["save_path"], "test")

    async def test_no_selection_and_bad_input(self):
        data = w.read_config(await w.prepare_config(RAW, [], 15, None))
        self.assertEqual(data["chat"], [])
        self.assertEqual(data["watch_paused"], w.read_config(RAW)["chat"])
        for selected, interval in [(["me"], 4), ([-1000000000001], 5), (["me"], 86401)]:
            with self.assertRaises(ValueError):
                await w.prepare_config(RAW, selected, interval, None)

    async def test_commit_detects_external_edits(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                w.commit_config(path, RAW, RAW)
            self.assertEqual(path.read_bytes(), b"changed")
            self.assertEqual(list(path.parent.iterdir()), [path])

    async def test_picker_search_select_and_save(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            path.write_bytes(RAW)
            app = Obj(config_file=str(path), session_file_path=folder)
            (path.parent / w.login.SESSION_FILE).touch()
            with patch.object(w.login, "open_saved", AsyncMock(return_value=FakeClient())):
                dialog = w.WatchDialog(app)
                task = asyncio.create_task(dialog.run())
                try:
                    await asyncio.sleep(0.3)
                    self.assertEqual(list(dialog.rows), ["me", -1000000000001])
                    self.assertEqual(list(dialog.selected), ["me"])
                    dialog.query.set("demo")
                    self.assertEqual(len(dialog.visible), 1)
                    dialog.toggle(next(iter(dialog.visible)))
                    dialog.seconds.set("25")
                    dialog.save.invoke()
                    self.assertEqual(await asyncio.wait_for(task, 3), 0)
                    saved = w.read_config(path.read_bytes())
                    self.assertEqual([r["chat_id"] for r in saved["chat"]], ["me", -1000000000001])
                    self.assertEqual(saved["watch_interval_seconds"], 25)
                finally:
                    dialog.cancel()
                    await asyncio.gather(task, return_exceptions=True)


class WatchRetries(unittest.TestCase):
    def test_inactive_retries_survive_active_checkpoint(self):
        app = Application("", "")
        self.addCleanup(app.loop.close)
        app.config = {"chat": [{"chat_id": -1000000000001}], "watch_new_messages": True}
        app.app_data = {"chat": [{"chat_id": "me", "ids_to_retry": [12]}]}
        app.chat_download_config[-1000000000001] = ChatDownloadConfig()
        app.chat_download_config[-1000000000001].ids_to_retry = [24]
        app.update_config(False)
        self.assertEqual({row["chat_id"]: row["ids_to_retry"] for row in app.app_data["chat"]},
                         {"me": [12], -1000000000001: [24]})
