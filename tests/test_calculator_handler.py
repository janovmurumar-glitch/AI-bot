"""Offline tests for the actual Telegram handler's local calculator path."""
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


class CalculatorHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.row = {"telegram_id": 42, "language": "uz", "role": "user", "status": "active"}

        async def upsert(*args, **kwargs):
            if kwargs.get("set_language"):
                self.row["language"] = kwargs["set_language"]
            return self.row
        async def setting(key, default):
            return default

        def mock(name, **kwargs):
            return self.stack.enter_context(patch.object(handlers, name, **kwargs))

        self.msg = SimpleNamespace(
            from_user=SimpleNamespace(id=42, first_name="Test", username="tester", language_code="uz"),
            chat=SimpleNamespace(id=42, type="private"), message_id=100,
            text="3 kopauga 5", caption=None, photo=None, audio=None, voice=None, document=None,
            answer=AsyncMock(),
        )
        self.bot = SimpleNamespace(send_chat_action=AsyncMock(), download=AsyncMock())
        mock("upsert_user", new=AsyncMock(side_effect=upsert))
        mock("get_setting", new=AsyncMock(side_effect=setting))
        self.rate = mock("_check_rate_limit", return_value=True)
        mock("_sync_user_menu_commands", new=AsyncMock())
        self.log = mock("log_event", new=AsyncMock())
        mock("get_ui_text", new=AsyncMock(return_value="Unexpected error"))
        mock("get_recent_messages", new=AsyncMock(return_value=[]))
        self.history = mock("_save_history_after_delivery", new=AsyncMock())
        self.quota = mock("get_user_quota_status", new=AsyncMock(side_effect=AssertionError("calculator must not use AI quota")))
        self.reserve = mock("reserve_quota", new=AsyncMock(side_effect=AssertionError("calculator must not reserve AI quota")))
        self.generate = mock("process_user_question", new=AsyncMock(side_effect=AssertionError("calculator must not call AI")))

    async def test_screenshots_return_exact_results_once(self):
        for text, result in [("3 kopauga 5", "15"), ("3 karra 5?", "15"), ("4939392 kopauga 5", "24696960")]:
            with self.subTest(text=text):
                self.msg.answer.reset_mock()
                self.msg.text = text
                await handlers.handle_message(self.msg, self.bot)
                self.msg.answer.assert_awaited_once()
                self.assertTrue(self.msg.answer.await_args.args[0].endswith(result))
                self.assertEqual(self.history.await_args.args[1], text)
        self.generate.assert_not_awaited()
        self.quota.assert_not_awaited()
        self.reserve.assert_not_awaited()

    async def test_new_user_symbolic_equation_no_language_gate(self):
        self.row["language"] = None
        self.msg.text = "2x + 5 = 13"
        await handlers.handle_message(self.msg, self.bot)
        self.msg.answer.assert_awaited_once()
        self.assertEqual(self.msg.answer.await_args.args[0], "x = 4")

    async def test_rate_limited_and_banned_users_cannot_bypass_gate(self):
        self.rate.return_value = False
        await handlers.handle_message(self.msg, self.bot)
        self.assertIn("Xabarlar", self.msg.answer.await_args.args[0])
        self.history.assert_not_awaited()
        self.msg.answer.reset_mock()
        self.row["status"] = "banned"
        await handlers.handle_message(self.msg, self.bot)
        self.assertIn("bloklangansiz", self.msg.answer.await_args.args[0])
        self.generate.assert_not_awaited()

    async def test_zero_division_is_local(self):
        self.msg.text = "10/0"
        await handlers.handle_message(self.msg, self.bot)
        self.msg.answer.assert_awaited_once_with("Nolga bo‘lish mumkin emas.")
        self.generate.assert_not_awaited()
