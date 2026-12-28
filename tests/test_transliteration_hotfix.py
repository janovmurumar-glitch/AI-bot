"""Regression tests for Russian translit and context-aware yes/no."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import time
import unittest
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

import test_language_detection as base_tests
from language_detection import (
    detect_language, normalize_russian_translit, is_contextual_reply,
    resolve_language, detect_reply_lang,
)

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, namespace):
    source = ast.parse(path.read_text(encoding="utf-8"))
    node = next(x for x in source.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and x.name == name)
    node.decorator_list = []
    mod = ast.Module(
        body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node],
        type_ignores=[],
    )
    ast.fix_missing_locations(mod)
    exec(compile(mod, str(path), "exec"), namespace)
    return namespace[name]


class TranslitLanguageTests(unittest.TestCase):
    def test_yes_no_switch_to_russian_even_if_previous_locale_is_uzbek(self):
        for raw, expected in [
            ("net", "нет"), ("da", "да"), ("Net!", "нет!"),
            ("neeet?", "нет?"), ("daa!", "да!"), ("dа", "да"),
            ("nеt", "нет"), ("нet", "нет"), ("нет", "нет"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(resolve_language(raw, "uz"), "ru")
                self.assertEqual(normalize_russian_translit(raw, "uz"), expected)
                self.assertTrue(is_contextual_reply(raw))

    def test_common_transliteration_and_typos(self):
        for raw, expected in [
            ("kak dela", "как дела"),
            ("net spasibo", "нет спасибо"),
            ("da kaneshno", "да конечно"),
            ("shto sdelai", "что сделай"),
            ("mojesh pomogi", "можешь помоги"),
            ("privit", "привет"),
            ("pachemy", "почему"),
            ("normalno", "нормально"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(detect_language(raw), "ru")
                self.assertEqual(normalize_russian_translit(raw), expected)

    def test_technical_terms_are_not_rewritten(self):
        for raw in (".NET", "NET", ".net 8", "net framework", "net income", "net worth", "asp.net", "dotnet run"):
            with self.subTest(raw=raw):
                self.assertNotEqual(detect_language(raw), "ru")
                self.assertEqual(normalize_russian_translit(raw, "ru"), raw)
                self.assertFalse(is_contextual_reply(raw))
        self.assertEqual(normalize_russian_translit("kak rabotaet .NET"), "как работает .NET")
        self.assertEqual(normalize_russian_translit("chto takoe NET"), "что такое NET")
        self.assertEqual(normalize_russian_translit("kak rabotaet net framework"), "как работает net framework")

    def test_protected_quotes_and_code(self):
        for raw, expected in [
            ('napishi kod "da net"', 'напиши код "da net"'),
            ("chto oznachaet \x60net\x60", "что означает \x60net\x60"),
            ("pomogi:\n\x60\x60\x60python\nnet = 'da'\n\x60\x60\x60", "помоги:\n\x60\x60\x60python\nnet = 'da'\n\x60\x60\x60"),
            ("privet https://example.net/da", "привет https://example.net/da"),
            ("print('net')", "print('net')"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_russian_translit(raw), expected)

    def test_uzbek_and_english_do_not_collide(self):
        for raw in ("nimaga net ishlamayapti", "ha", "yo'q", "menga javob ber", "yoq rahmat"):
            self.assertEqual(detect_language(raw), "uz", raw)
            self.assertEqual(normalize_russian_translit(raw, "ru"), raw)
        for raw in ("what is net income", "no", "yes", "can you explain .NET", "How does it work?"):
            self.assertEqual(detect_language(raw), "en", raw)
            self.assertEqual(normalize_russian_translit(raw, "ru"), raw)
        self.assertTrue(is_contextual_reply("yo'q"))
        self.assertTrue(is_contextual_reply("no"))
        self.assertTrue(is_contextual_reply("da kaneshno"))


class ContextualHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def _run_handler(self, text, expected, history):
        harness = base_tests.HandlerLanguageTests()
        ns = harness.load_handler_namespace("uz")
        # Execute the actual instant-reply function; its contextual-reply check
        # must return before consulting any canned reply table.
        ns["is_contextual_reply"] = is_contextual_reply
        ns["normalize_russian_translit"] = normalize_russian_translit
        ns["get_instant_reply_info"] = load_function(ROOT / "bot_handlers.py", "get_instant_reply_info", ns)
        ns.update(
            calculate_local=Mock(return_value=None),  # independent calculator hook, if present
            daily_quota_enabled=lambda: False,
            get_user_quota_status=AsyncMock(return_value={"is_unlimited": True, "remaining_24h": 100, "bonus_requests": 0}),
            request_units=lambda **kwargs: 1,
            get_recent_messages=AsyncMock(return_value=history),
            _detect_file_export_request=lambda text: None,
            process_user_question=AsyncMock(return_value={"kind": "text", "text": "Понял!", "agent_key": "direct", "usage": {}}),
            _send_long=AsyncMock(),
            _save_history_after_delivery=AsyncMock(),
            time=time,
            MediaLimitExceeded=type("MediaLimitExceeded", (Exception,), {}),
        )
        msg = harness.message(text)
        msg.message_id = 99
        bot = SimpleNamespace(send_chat_action=AsyncMock())
        await ns["handle_message"](msg, bot)
        self.assertEqual(ns["upsert_user"].await_args_list[1].kwargs["set_language"], "ru")
        call = ns["process_user_question"].await_args
        self.assertIsNotNone(call, "acknowledgement must reach contextual AI")
        self.assertEqual(call.args[1], expected)
        self.assertEqual(call.args[2], "ru")
        self.assertEqual(call.args[4], history)
        self.assertEqual(call.kwargs["reply_language"], "ru")
        self.assertEqual(ns["_save_history_after_delivery"].await_args.args[1], text)
        self.assertEqual(ns["_send_long"].await_args.kwargs["lang"], "ru")

    async def test_net_reaches_context_and_preserves_original_history(self):
        await self._run_handler("net", "нет", [
            {"role": "user", "content": "Начнём?"},
            {"role": "assistant", "content": "Решить задачу сейчас?"},
        ])

    async def test_da_reaches_context_instead_of_instant_greeting(self):
        await self._run_handler("da", "да", [
            {"role": "assistant", "content": "Продолжить объяснение?"},
        ])


class ContextualAgentTests(unittest.IsolatedAsyncioTestCase):
    async def run_agent(self, previous, decision_agent, model_answer):
        generation = AsyncMock(side_effect=[("{}", "mock"), (model_answer, "mock")])
        ns = {
            "SUPPORTED_LANGUAGES": {"ru", "uz", "en"},
            "detect_reply_lang": detect_reply_lang,
            "is_contextual_reply": is_contextual_reply,
            "_check_security_guard": lambda *_: None,
            "_private_prompts": lambda _: (),
            "_configured_secrets": lambda: (),
            "contains_private_material": lambda *_, **__: False,
            "private_request_reply": lambda *_, **__: None,
            "protect_output": lambda text, *_, **__: text,
            "refusal": lambda lang: "refused",
            "SECURITY_INSTRUCTION": "private",
            "get_agents": AsyncMock(return_value={"router": {}, "general_programming": {}}),
            "get_ui_text": AsyncMock(return_value="русский"),
            "log_event": AsyncMock(),
            "_generate_free_first": generation,
            "ROUTE_SCHEMA_HINT": "router",
            "DEFAULT_MODEL": "mock",
            "_parse_route": lambda *_: {
                "agent": decision_agent, "mode": 2, "task": "Explain .NET",
                "needs_verification": True, "complexity": "complex", "direct_answer": model_answer,
            },
            "_is_complex_request": lambda *_: False,
            "_guard_symbol_only_output": lambda text, lang: text,
            "sanitize_for_telegram": lambda text: text,
            "MODE_INSTRUCTIONS": {},
            "re": re,
        }
        process = load_function(ROOT / "agents.py", "_process_user_question_inner", ns)
        result = await process(42, "нет", "ru", 2, previous, {}, reply_language="ru")
        return result, generation

    async def test_wrong_programming_route_is_redirected_and_prompt_keeps_context(self):
        history = [{"role": "user", "content": "net"}, {"role": "assistant", "content": "Вы имеете в виду .NET?"}]
        result, generation = await self.run_agent(history, "general_programming", "Расскажу про .NET")
        self.assertEqual(generation.await_count, 2)
        self.assertIn("Пользователь: net", generation.await_args_list[0].kwargs["prompt"])
        self.assertIn("\nнет\n", generation.await_args_list[0].kwargs["prompt"])
        self.assertIn("Не воспринимай", generation.await_args_list[0].kwargs["prompt"])
        self.assertEqual(result["text"], "Понял. Уточните, пожалуйста, к чему относится ваш ответ.")

    async def test_wrong_direct_answer_is_filtered(self):
        result, _ = await self.run_agent([{"role": "user", "content": "net"}], "direct", "NET — платформа.")
        self.assertNotIn("NET", result["text"])

    async def test_explicit_prior_dotnet_discussion_is_not_blocked(self):
        result, _ = await self.run_agent([{"role": "user", "content": "Объясни .NET"}], "direct", "Хорошо, тогда .NET обсуждать не будем.")
        self.assertIn(".NET", result["text"])


if __name__ == "__main__":
    unittest.main()

