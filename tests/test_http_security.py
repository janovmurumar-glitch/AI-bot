"""Offline HTTP endpoint tests. No real service requests or credentials."""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:offline_test_token")
os.environ.setdefault("GROQ_API_KEY", "offline-test")
os.environ.setdefault("SUPABASE_URL", "https://example.invalid")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "sb_secret_offline_test")

from fastapi.testclient import TestClient

import main


class WebhookSecurityTests(unittest.TestCase):
    def setUp(self):
        # Do not enter lifespan: it configures a real Telegram bot.
        self.client = TestClient(main.app)
        self.valid_update = {"update_id": 123}

    def tearDown(self):
        self.client.close()

    def test_polling_does_not_accept_external_updates(self):
        with patch.object(main, "WEBHOOK_URL", ""), patch.object(main, "WEBHOOK_SECRET", "abc"):
            response = self.client.post("/webhook", json=self.valid_update)
        self.assertEqual(response.status_code, 404)

    def test_missing_or_wrong_secret_never_feeds_dispatcher(self):
        with patch.object(main, "WEBHOOK_URL", "https://example.invalid"), patch.object(main, "WEBHOOK_SECRET", "abc"), patch.object(main.dp, "feed_update", new_callable=AsyncMock) as feed:
            for headers in ({}, {"X-Telegram-Bot-Api-Secret-Token": "wrong"}):
                self.assertEqual(self.client.post("/webhook", json=self.valid_update, headers=headers).status_code, 403)
            feed.assert_not_awaited()

    def test_empty_config_is_not_an_authentication_bypass(self):
        with patch.object(main, "WEBHOOK_URL", "https://example.invalid"), patch.object(main, "WEBHOOK_SECRET", ""), patch.object(main.dp, "feed_update", new_callable=AsyncMock) as feed:
            self.assertEqual(self.client.post("/webhook", json=self.valid_update).status_code, 403)
            self.assertEqual(self.client.get("/status").status_code, 403)
            feed.assert_not_awaited()

    def test_correct_header_accepts_well_formed_update(self):
        with patch.object(main, "WEBHOOK_URL", "https://example.invalid"), patch.object(main, "WEBHOOK_SECRET", "abc"), patch.object(main.dp, "feed_update", new_callable=AsyncMock) as feed:
            response = self.client.post("/webhook", json=self.valid_update, headers={"X-Telegram-Bot-Api-Secret-Token": "abc"})
            self.assertEqual(response.status_code, 200)
            feed.assert_awaited_once()

    def test_invalid_payload_is_rejected(self):
        with patch.object(main, "WEBHOOK_URL", "https://example.invalid"), patch.object(main, "WEBHOOK_SECRET", "abc"):
            response = self.client.post("/webhook", json={"bad": "no update"}, headers={"X-Telegram-Bot-Api-Secret-Token": "abc"})
            self.assertEqual(response.status_code, 400)

    def test_admin_stats_only_with_correct_secret(self):
        with patch.object(main, "WEBHOOK_SECRET", "abc"), patch.object(main, "get_stats_summary", new_callable=AsyncMock, return_value={"users": 1}) as stats:
            self.assertEqual(self.client.get("/status").status_code, 403)
            self.assertEqual(self.client.get("/status", headers={"X-Admin-Secret": "wrong"}).status_code, 403)
            self.assertEqual(self.client.get("/status", headers={"X-Admin-Secret": "abc"}).json(), {"users": 1})
            stats.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
