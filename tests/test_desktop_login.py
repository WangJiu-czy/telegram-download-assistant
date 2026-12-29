"""Offline account flow tests. No real Telegram client or account data."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from pyrogram import errors, types

import media_downloader as downloader
from module import desktop_login as login


def mock_client():
    return Obj(is_connected=False, is_initialized=False, connect=AsyncMock(),
               send_code=AsyncMock(return_value=Obj(type=Obj(name="APP"), phone_code_hash="token")),
               sign_in=AsyncMock(return_value=types.User(id=1)), check_password=AsyncMock(),
               get_me=AsyncMock(), storage=Obj(save=AsyncMock()), stop=AsyncMock(),
               disconnect=AsyncMock())


class Authentication(unittest.IsolatedAsyncioTestCase):
    async def test_bad_phone_code_retry_and_password(self):
        client = mock_client()
        client.sign_in.side_effect = [errors.PhoneCodeInvalid(), errors.SessionPasswordNeeded()]
        client.check_password.side_effect = [errors.PasswordHashInvalid(), types.User(id=1)]
        prompt = AsyncMock(side_effect=["bad", "+1 (234) 567-8901", "0", "1", "x", " secret "])
        user = await login.authenticate(client, prompt, False)
        self.assertEqual(user.id, 1)
        client.connect.assert_awaited_once()
        client.send_code.assert_awaited_once_with("+12345678901")
        client.sign_in.assert_awaited_with("+12345678901", "token", "1")
        client.check_password.assert_awaited_with(" secret ")
        self.assertIn("Telegram 应用", prompt.await_args_list[2].args[1])

    async def test_expired_code_requires_user_to_request_another(self):
        client = mock_client()
        client.sign_in.side_effect = [errors.PhoneCodeExpired(), types.User(id=1)]
        prompt = AsyncMock(side_effect=["+1234567", "0", "+1234567", "1"])
        self.assertEqual((await login.authenticate(client, prompt, True)).id, 1)
        self.assertIn("过期", prompt.await_args_list[2].args[-1])
        self.assertEqual(client.send_code.await_count, 2)

    async def test_flood_does_not_automatically_retry(self):
        client = mock_client()
        client.send_code.side_effect = errors.FloodWait(90)
        with self.assertRaises(errors.FloodWait) as caught:
            await login.authenticate(client, AsyncMock(return_value="+1234567"), False)
        client.send_code.assert_awaited_once()
        self.assertIn("90", login.error_text(caught.exception))

    async def test_no_terminal_fallback(self):
        with self.assertRaises(login.LoginRequired):
            await login.DesktopClient.authorize(None)

    async def test_actual_dialog_with_mock_network(self):
        client = mock_client()
        client.sign_in.side_effect = errors.SessionPasswordNeeded()
        client.check_password.return_value = types.User(id=1)
        dialog = login.LoginDialog()
        original = dialog.prompt
        fields = []
        async def feed(field, *args):
            fields.append(field)
            def submit():
                dialog.entry.insert(0, "+12345678" if field == "手机号" else "1234")
                dialog.next.invoke()
            dialog.root.after(50, submit)
            result = await original(field, *args)
            self.assertEqual(bool(dialog.entry.cget("show")), field != "手机号")
            self.assertFalse(dialog.entry.get())
            return result
        dialog.prompt = feed
        with patch.object(login, "LoginDialog", return_value=dialog):
            await asyncio.wait_for(login.show_login(client, False), 6)
        self.assertEqual(fields, ["手机号", "验证码", "两步验证密码"])
        client.check_password.assert_awaited_once_with("1234")

    async def test_close_dialog_before_send(self):
        client = mock_client()
        dialog = login.LoginDialog()
        dialog.root.after(100, dialog.cancel)
        with patch.object(login, "LoginDialog", return_value=dialog):
            with self.assertRaises(login.LoginCancelled):
                await asyncio.wait_for(login.show_login(client, False), 6)
        client.connect.assert_not_called()


class Sessions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Obj(session_file_path=tmp.name)
        self.path = Path(tmp.name) / login.SESSION_FILE
        self.client = mock_client()
        self.client.is_connected = True
        def create(app, folder):
            (Path(folder) / login.SESSION_FILE).write_bytes(b"new")
            return self.client
        self.saved = AsyncMock()
        self.dialog = AsyncMock()
        ctx = patch.multiple(login, make_client=create, open_saved=self.saved, show_login=self.dialog)
        ctx.start()
        self.addCleanup(ctx.stop)

    async def test_existing_reused(self):
        self.path.write_bytes(b"old")
        self.saved.return_value = self.client
        self.assertIs(await login.desktop_session(self.app, False), self.client)
        self.client.stop.assert_not_called()
        await login.desktop_session(self.app, True)
        self.client.stop.assert_awaited_once()
        self.dialog.assert_not_called()

    async def test_new_session_then_resume(self):
        result = await login.desktop_session(self.app, False)
        self.dialog.assert_awaited_once_with(self.client, False)
        self.client.get_me.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()
        self.assertEqual(self.path.read_bytes(), b"new")
        self.assertIs(result, self.saved.return_value)

    async def test_expired_replaced_only_after_verification(self):
        self.path.write_bytes(b"old")
        self.saved.side_effect = errors.SessionRevoked()
        await login.desktop_session(self.app, True)
        self.dialog.assert_awaited_once_with(self.client, True)
        self.assertEqual(self.path.read_bytes(), b"new")

    async def test_cancel_or_verification_failure_keeps_old(self):
        self.path.write_bytes(b"old")
        self.saved.side_effect = errors.AuthKeyUnregistered()
        self.dialog.side_effect = login.LoginCancelled()
        with self.assertRaises(login.LoginCancelled):
            await login.desktop_session(self.app, False)
        self.dialog.side_effect = None
        self.client.get_me.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await login.desktop_session(self.app, True)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    async def test_network_error_never_replaces_session(self):
        self.path.write_bytes(b"old")
        self.saved.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await login.desktop_session(self.app, False)
        self.dialog.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"old")


class Entry(unittest.TestCase):
    def test_login_only_skips_downloader(self):
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        app = Mock(loop=loop, api_id=123, api_hash="test")
        with patch.multiple(downloader, app=app, main=Mock(), _check_config=Mock()), \
             patch.object(login, "desktop_session", new_callable=AsyncMock) as session:
            self.assertEqual(downloader.run_desktop(True), 0)
            downloader.main.assert_not_called()
            downloader._check_config.assert_not_called()
            app.update_config.assert_not_called()
            session.side_effect = login.LoginCancelled()
            self.assertEqual(downloader.run_desktop(False), login.CANCELLED)
            downloader.main.assert_not_called()
