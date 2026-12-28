"""Prevent repeated Telegram deliveries from executing a handler twice in one process."""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import Update


class UpdateDeduplication(BaseMiddleware):
    """One dispatcher per process. A retry waits for the original delivery.

    Not a distributed lock: cache is bounded, expires, and is lost on restart.
    Database quota/payment identities still protect their own durable writes.
    """

    def __init__(self, ttl_seconds: float = 24 * 60 * 60, max_entries: int = 50_000):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._completed: OrderedDict[int, float] = OrderedDict()
        self._inflight: dict[int, asyncio.Future[bool]] = {}

    async def __call__(self, handler, event: Update, data: dict[str, Any]):
        if not isinstance(event, Update):
            return await handler(event, data)
        update_id = event.update_id
        while True:
            now = time.monotonic()
            while self._completed and next(iter(self._completed.values())) <= now:
                self._completed.popitem(last=False)
            if update_id in self._completed:
                return None
            previous = self._inflight.get(update_id)
            if previous is not None:
                # Do not let a disconnected HTTP retry cancel the original.
                if await asyncio.shield(previous):
                    return None
                # Original failed before completion; claim the retry below.
                continue
            future = asyncio.get_running_loop().create_future()
            self._inflight[update_id] = future
            break
        succeeded = False
        try:
            result = await handler(event, data)
            succeeded = True
            self._completed[update_id] = time.monotonic() + self.ttl_seconds
            while len(self._completed) > self.max_entries:
                self._completed.popitem(last=False)
            return result
        finally:
            self._inflight.pop(update_id, None)
            if not future.done():
                future.set_result(succeeded)
