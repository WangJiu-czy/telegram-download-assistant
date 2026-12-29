import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch
import media_downloader as d

class SavedLinks(unittest.IsolatedAsyncioTestCase):
    def test_parse(self):
        msg = Obj(text="https://t.me/c/123/9/88?single t.me/example/66 https://t.me/s/newsroom/7 https://t.me/+invite https://t.me/example/5?comment=2")
        self.assertEqual(list(d.saved_posts(msg)), [(-100123,88,True),("example",66,False),("newsroom",7,False)])

    async def test_album(self):
        items = [Obj(chat=Obj(id=-100123), id=i, empty=False, media_group_id=4, video=True, has_protected_content=True) for i in (8,9)]
        client = Obj(get_messages=AsyncMock(return_value=items[0]), get_media_group=AsyncMock(return_value=items))
        node = d.TaskNode("me")
        msg = Obj(id=77,text="https://t.me/c/123/8 https://t.me/c/123/8")
        with patch.object(d,"app",Mock(media_types=["video"])) as app, patch.object(d,"download_media",AsyncMock(side_effect=[(d.DownloadStatus.FailedDownload,None),(d.DownloadStatus.SuccessDownload,None)])) as download:
            await d.download_task(client,msg,node)
            client.get_messages.assert_awaited_once_with(-100123,8)
            self.assertEqual(download.await_count,2)
            self.assertEqual(download.await_args.args[-1].chat_id,-100123)
            app.set_download_id.assert_called_once_with(node,77,d.DownloadStatus.FailedDownload)

    async def test_private(self):
        client = Obj(get_messages=AsyncMock(side_effect=d.pyrogram.errors.ChannelPrivate()))
        self.assertEqual(await d.download_saved_posts(client,[(-100123,8,False)],77),d.DownloadStatus.SkipDownload)

    async def test_retry(self):
        ok = (d.DownloadStatus.SuccessDownload,None)
        call = d.record_download_status(AsyncMock(side_effect=[TimeoutError(),ok]))
        args = (None,Obj(id=8),[],{},d.TaskNode(-100123))
        with self.assertRaises(TimeoutError):
            await call(*args)
        self.assertEqual(await call(*args),ok)

    def test_hidden_caption_and_deep_links(self):
        msg = Obj(caption="相册 https://t.me/c/123/5/9?single",
                  entities=[Obj(url="tg://resolve?domain=Channel_A&post=78")],
                  caption_entities=[Obj(url="tg://privatepost?channel=123&post=9&single"),
                                    Obj(url="https://t.me/channel_a/78")])
        self.assertEqual(list(d.saved_posts(msg)), [(-100123,9,True),("channel_a",78,False)])

    async def test_link_lane_not_blocked_by_backfill(self):
        queue = d.DownloadQueue()
        node = d.TaskNode("me")
        msg = Obj(id=15, empty=False, text="t.me/example/99")
        with patch.object(d,"queue",queue):
            await d.add_download_task(msg,node)
            self.assertEqual(queue.links.get_nowait(),(msg,node))
            self.assertTrue(queue.main.empty())

    async def test_caption_saves_attachment_and_target(self):
        msg = Obj(id=17, caption="https://t.me/example/21", video=True)
        node = d.TaskNode("me")
        app = Mock(media_types=["video"], enable_download_txt=False)
        with patch.object(d,"app",app), patch.object(d,"download_saved_posts",AsyncMock(
                return_value=d.DownloadStatus.SuccessDownload)) as linked, patch.object(
                d,"download_media",AsyncMock(return_value=(d.DownloadStatus.SkipDownload,None))) as direct,patch.object(
                d,"upload_telegram_chat",AsyncMock()),patch.object(d,"report_bot_download_status",AsyncMock()):
            await d.download_task(None,msg,node)
            linked.assert_awaited_once()
            direct.assert_awaited_once()
            app.set_download_id.assert_called_once_with(node,17,d.DownloadStatus.SuccessDownload)

    async def test_checkpoint_does_not_duplicate_active_saved_link(self):
        q = d.DownloadQueue()
        node = d.TaskNode("me")
        msg = Obj(id=56246, text="https://t.me/example/11576", empty=False)
        config = d.ChatDownloadConfig()
        config.ids_to_retry = [msg.id]
        config.last_read_message_id = 56223
        async def empty(*args, **kwargs):
            if False:
                yield None
        client = Obj(get_messages=AsyncMock(return_value=[msg]), get_chat_history=empty)
        with patch.object(d,"queue",q):
            await d.download_chat_task(client,config,node,new_only=True)
            job = q.links.get_nowait()
            await d.download_chat_task(client,config,node,new_only=True)
            self.assertTrue(q.contains_link("me",msg.id))
            self.assertFalse(q.has_backfill)
            self.assertTrue(q.links.empty())
            self.assertEqual(client.get_messages.await_count,1)
            self.assertEqual(node.total_task,1)
            q.link_done(job)
            self.assertFalse(q.contains_link("me",msg.id))
