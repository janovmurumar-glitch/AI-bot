"""Offline integration tests exercising the real message handler."""
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:offline_test_token")
os.environ.setdefault("GROQ_API_KEY", "offline-test")
os.environ.setdefault("SUPABASE_URL", "https://example.invalid")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "sb_secret_offline_test")

import bot_handlers as handlers


class MessageQuotaIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.message = SimpleNamespace(
            from_user=SimpleNamespace(id=42, first_name="Test", username="tester", language_code="en"),
            chat=SimpleNamespace(id=42, type="private"), message_id=100,
            text="Please explain gravity", caption=None, photo=None,
            audio=None, voice=None, document=None, answer=AsyncMock()
        )
        self.bot = SimpleNamespace(send_chat_action=AsyncMock(), download=AsyncMock())
        self.events = []
        def mock(name, **kwargs):
            return self.stack.enter_context(patch.object(handlers, name, **kwargs))
        mock("upsert_user", new=AsyncMock(return_value={"telegram_id": 42, "language": "en", "role": "user", "status": "active"}))
        async def settings(_, default):
            return default
        mock("get_setting", new=AsyncMock(side_effect=settings))
        mock("_check_rate_limit", return_value=True)
        mock("get_instant_reply_info", return_value=None)
        mock("daily_quota_enabled", return_value=True)
        mock("get_recent_messages", new=AsyncMock(return_value=[]))
        self.log = mock("log_event", new=AsyncMock())
        mock("add_chat_message", new=AsyncMock())
        mock("get_ui_text", new=AsyncMock(return_value="Try again."))
        async def reserve(*args):
            self.events.append("reserve")
            return {"status": "reserved"}
        self.reserve = mock("reserve_quota", new=AsyncMock(side_effect=reserve))
        async def generate(*args, **kwargs):
            self.events.append("generate")
            return {"kind": "text", "text": "Gravity is attraction between masses.", "agent_key": "physics", "usage": {}}
        self.generate = mock("process_user_question", new=AsyncMock(side_effect=generate))
        async def deliver(*args, **kwargs):
            self.events.append("deliver")
        self.deliver = mock("_send_long", new=AsyncMock(side_effect=deliver))
        async def finish(_, __, delivered):
            self.events.append(("settle", delivered))
        self.finish = mock("finish_quota", new=AsyncMock(side_effect=finish))

    async def test_reserve_before_provider_and_settle_after_delivery(self):
        await handlers.handle_message(self.message, self.bot)
        self.assertEqual(self.events, ["reserve", "generate", "deliver", ("settle", True)])
        self.reserve.assert_awaited_once_with(42, "message:42:100", 1)
        self.generate.assert_awaited_once()
        self.assertEqual(self.generate.await_args.kwargs["reply_language"], "en")

    async def test_limit_blocks_paid_provider(self):
        self.reserve.side_effect = None
        self.reserve.return_value = {"status": "denied", "daily_limit": 10}
        await handlers.handle_message(self.message, self.bot)
        self.generate.assert_not_awaited()
        self.finish.assert_not_awaited()
        self.assertIn("Daily limit", self.message.answer.await_args.args[0])

    async def test_duplicate_does_not_generate_or_charge_again(self):
        self.reserve.side_effect = None
        self.reserve.return_value = {"status": "duplicate"}
        await handlers.handle_message(self.message, self.bot)
        self.generate.assert_not_awaited()
        self.finish.assert_not_awaited()

    async def test_failure_refunds_and_does_not_log_secret_error_body(self):
        self.generate.side_effect = RuntimeError("DO_NOT_LOG_THIS_CREDENTIAL")
        await handlers.handle_message(self.message, self.bot)
        self.finish.assert_awaited_once_with(42, "message:42:100", False)
        self.assertNotIn("DO_NOT_LOG_THIS_CREDENTIAL", repr(self.log.await_args_list))
        self.assertEqual(self.message.answer.await_args.args[0], "Try again.")

    async def test_oversized_photo_refunds_without_downloading_or_provider(self):
        self.message.text = None
        self.message.caption = "Please explain this image"
        self.message.photo = [SimpleNamespace(file_size=16 * 1024 * 1024)]
        await handlers.handle_message(self.message, self.bot)
        self.bot.download.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.reserve.assert_awaited_once_with(42, "message:42:100", 2)
        self.finish.assert_awaited_once_with(42, "message:42:100", False)
        self.assertIn("15 MB", self.message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
