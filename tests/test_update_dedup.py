import asyncio
import unittest
from unittest.mock import AsyncMock
from aiogram.types import Update
from update_dedup import UpdateDeduplication


class UpdateDedupTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_and_later_retries_only_execute_once(self):
        dedup = UpdateDeduplication()
        started, release = asyncio.Event(), asyncio.Event()
        async def slow(event, data):
            started.set()
            await release.wait()
            return "sent"
        handler = AsyncMock(side_effect=slow)
        update = Update(update_id=4)
        original = asyncio.create_task(dedup(handler, update, {}))
        await started.wait()
        duplicate = asyncio.create_task(dedup(handler, update, {}))
        await asyncio.sleep(0)
        self.assertFalse(duplicate.done())
        release.set()
        self.assertEqual(await original, "sent")
        self.assertIsNone(await duplicate)
        self.assertIsNone(await dedup(handler, update, {}))
        handler.assert_awaited_once()

    async def test_distinct_updates_are_not_suppressed(self):
        dedup = UpdateDeduplication()
        handler = AsyncMock(return_value="sent")
        await dedup(handler, Update(update_id=1), {})
        await dedup(handler, Update(update_id=2), {})
        self.assertEqual(handler.await_count, 2)

    async def test_failed_update_can_retry(self):
        dedup = UpdateDeduplication()
        handler = AsyncMock(side_effect=[RuntimeError("transient"), "sent"])
        update = Update(update_id=3)
        with self.assertRaises(RuntimeError):
            await dedup(handler, update, {})
        self.assertEqual(await dedup(handler, update, {}), "sent")
        self.assertEqual(handler.await_count, 2)

    async def test_bounded_cache(self):
        dedup = UpdateDeduplication(max_entries=2)
        handler = AsyncMock()
        for i in range(10):
            await dedup(handler, Update(update_id=i), {})
        self.assertEqual(len(dedup._completed), 2)
        self.assertEqual(len(dedup._inflight), 0)
