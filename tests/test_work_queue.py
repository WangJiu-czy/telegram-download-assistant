"""Main jobs must take priority over delayed, deduplicated backfill jobs."""
import asyncio
import unittest
from types import SimpleNamespace

from module.download_queue import DownloadQueue


def item(message_id, chat_id=1):
    return (SimpleNamespace(id=message_id), SimpleNamespace(chat_id=chat_id))


class DownloadQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_arriving_during_backfill_goes_before_next_backfill(self):
        queue = DownloadQueue()
        first, second, main = item(1), item(2), item(3)
        await queue.put_backfill(first)
        await queue.put_backfill(second)
        self.assertEqual(await queue.get(), (first, True))
        await queue.put(main)
        queue.task_done(first, True)
        self.assertEqual(await queue.get(), (main, False))
        queue.task_done(main, False)
        self.assertEqual(await queue.get(), (second, True))

    async def test_failed_backfill_can_be_delayed_and_requeued(self):
        queue = DownloadQueue()
        retry = item(1)
        await queue.put_backfill(retry)
        self.assertEqual(await queue.get(), (retry, True))
        queue.task_done(retry, True)
        await queue.put_backfill(retry, delay=0.02)
        waiting = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.assertEqual(await asyncio.wait_for(waiting, 1), (retry, True))

    async def test_main_jobs_and_active_main_jobs_block_backfill(self):
        queue = DownloadQueue()
        retry, main = item(1), item(2)
        await queue.put_backfill(retry)
        await queue.put(main)
        self.assertEqual(await queue.get(), (main, False))
        waiting = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        queue.task_done(main, False)
        self.assertEqual(await asyncio.wait_for(waiting, 1), (retry, True))
        queue.task_done(retry, True)
        self.assertFalse(queue.has_backfill)

    async def test_new_main_job_wakes_worker_waiting_for_delayed_backfill(self):
        queue = DownloadQueue()
        retry, main = item(1), item(2)
        await queue.put_backfill(retry, delay=60)
        waiting = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        await queue.put(main)
        self.assertEqual(await asyncio.wait_for(waiting, 1), (main, False))
        queue.task_done(main, False)
        self.assertTrue(queue.has_backfill)

    async def test_deduplication_includes_inflight_and_chat_id(self):
        queue = DownloadQueue()
        retry = item(1)
        self.assertTrue(await queue.put_backfill(retry))
        self.assertFalse(await queue.put_backfill(item(1)))
        self.assertEqual(await queue.get(), (retry, True))
        self.assertFalse(await queue.put_backfill(item(1)))
        self.assertTrue(await queue.put_backfill(item(1, chat_id=2)))
        queue.task_done(retry, True)
        self.assertTrue(await queue.put_backfill(retry))

    async def test_scanning_main_jobs_prevents_premature_backfill(self):
        queue = DownloadQueue()
        retry, main = item(1), item(2)
        queue.begin_scan()
        await queue.put_backfill(retry)
        waiting = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        await queue.put(main)
        self.assertEqual(await asyncio.wait_for(waiting, 1), (main, False))
        queue.end_scan()
        queue.task_done(main, False)
        self.assertEqual(await queue.get(), (retry, True))


if __name__ == "__main__":
    unittest.main()

class BackfillPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_backfill_parallel_and_main_priority(self):
        q = DownloadQueue(backfill_limit=4)
        for mid in range(6):
            await q.put_backfill(item(mid))
        active = [await q.get() for _ in range(4)]
        self.assertEqual(q._active_backfill, 4)
        self.assertEqual(len(q.backfill), 2)
        await q.put(item(100))
        q.task_done(*active[0])
        self.assertEqual(await q.get(), (item(100), False))
        self.assertEqual(len(q.backfill), 2)

    async def test_deadlines_and_ties_preserve_original_order(self):
        from unittest.mock import patch
        q = DownloadQueue()
        jobs = [item(1, chat_id="channel"), item(1, chat_id=123), item(2)]
        with patch("module.download_queue.time") as timer:
            timer.monotonic.return_value = 10
            for job, delay in zip(jobs, (5, 5, 1)):
                await q.put_backfill(job, delay)
            timer.monotonic.return_value = 15
            for i in (2, 0, 1):
                taken = await q.get()
                self.assertEqual(taken, (jobs[i], True))
                self.assertFalse(await q.put_backfill(jobs[i]))
                q.task_done(*taken)
        self.assertFalse(q.has_backfill)

    async def test_earlier_retry_wakes_sleeping_consumer(self):
        q = DownloadQueue()
        await q.put_backfill(item(1), 60)
        waiting = asyncio.create_task(q.get())
        await asyncio.sleep(0)
        await q.put_backfill(item(2))
        result = await asyncio.wait_for(waiting, 1)
        self.assertEqual(result, (item(2), True))
        q.task_done(*result)
        self.assertTrue(q.contains_backfill(1, 1))
