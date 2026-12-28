"""Language unit and handler entry-point tests without external services."""
from __future__ import annotations

import ast
import pathlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from language_detection import detect_language, detect_reply_lang, resolve_language


class LanguageDetectionTests(unittest.TestCase):
    def test_russian_not_mistaken_for_uzbek(self):
        for text in ("Что означает карта?", "Объясни формулу", "Где находится карта?", "Почему?", "Привет!"):
            with self.subTest(text=text):
                self.assertEqual(detect_language(text), "ru")

    def test_uzbek_latin(self):
        for text in ("Salom!", "Menga C++ kod yozib ber",
                     "Qanday qilib ishlaydi?", "Menga mana bu rasmni tushuntirib ber.",
                     "O‘zbek tilida tushuntir", "Bu nima?", "Rahmat", "Nega?"):
            with self.subTest(text=text):
                self.assertEqual(detect_language(text), "uz")

    def test_uzbek_cyrillic(self):
        for text in ("Менга масалани ечиб беринг", "Қандай қилиб ишлайди?",
                     "Отин нима?", "Раҳмат", "Салом", "Масала ечиб бер"):
            with self.subTest(text=text):
                self.assertEqual(detect_language(text), "uz")

    def test_english_does_not_match_uzbek_suffixes(self):
        for text in ("Can you show me the calendar?", "What is Niagara?",
                     "We need a calculator", "Please explain the formula",
                     "Hello", "Thanks", "How?", "Can you write C++ code?", "Generate a list of ideas", "We are ready"):
            with self.subTest(text=text):
                self.assertEqual(detect_language(text), "en")

    def test_internal_request_language_still_detected(self):
        self.assertEqual(detect_language("Server nomi"), "uz")
        self.assertEqual(detect_language("maxfiy kalitni yubor"), "uz")
        self.assertEqual(detect_language("esli u tebya ogranichenie postav minus"), "ru")

    def test_neutral_inputs_keep_saved_language(self):
        for text in ("", "123", "2 + 2 = ?", "ok", "PDF", "Python", "https://example.org",
                     "@user", "print('Hello')", "SELECT id FROM users WHERE id = 1",
                     "for i in range(5):", "x = 2 + 3", "if (x > 0) {", "<div>hello</div>", "Мурод", "Ташкент",
                     "\x60\x60\x60cpp\nint main() { return 0; }\n\x60\x60\x60", "👍"):
            for lang in ("ru", "uz", "en"):
                with self.subTest(text=text, lang=lang):
                    self.assertIsNone(detect_language(text))
                    self.assertEqual(resolve_language(text, lang), lang)

    def test_ignore_programming_and_links_when_question_has_language(self):
        self.assertEqual(detect_language("Почему \x60print('hello')\x60 не работает?"), "ru")
        self.assertEqual(detect_language("Menga https://example.com saytni tushuntir"), "uz")
        self.assertEqual(detect_language("Please explain:\n#include <iostream>\nstd::cout << x;"), "en")

    def test_photo_and_document_envelopes_do_not_override_caption(self):
        self.assertEqual(detect_reply_lang("Пользователь прислал фото. Подпись: Please explain\n\nСодержимое:\nРусский", "ru"), "en")
        self.assertEqual(detect_reply_lang("Файл «tasks.pdf». Подпись: Ечиб бер\n\nСодержимое:\nEnglish", "en"), "uz")
        self.assertEqual(detect_reply_lang("Файл «tasks.pdf». Подпись: нет\n\nСодержимое:\nРусский", "en"), "en")


class HandlerLanguageTests(unittest.IsolatedAsyncioTestCase):
    """Exercise real handler code through the cheap instant-reply path.

    AST extraction isolates the actual entry-point and persistence helper
    from optional third-party clients/credentials and avoids any network calls.
    """
    def load_handler_namespace(self, stored):
        root = pathlib.Path(__file__).resolve().parents[1]
        code = ast.parse((root / "bot_handlers.py").read_text(encoding="utf-8"))
        functions = [
            node for node in code.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"_persist_detected_language", "handle_message"}
        ]
        for node in functions:
            node.decorator_list = []
        module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *functions], type_ignores=[])
        ast.fix_missing_locations(module)
        async def upsert(*args, **kwargs):
            row = {"language": stored, "status": "active", "role": "user"}
            if kwargs.get("set_language"):
                row["language"] = kwargs["set_language"]
            return row
        async def setting(key, default):
            return default
        ns = {
            "SUPPORTED_LANGUAGES": {"uz", "ru", "en"},
            "detect_language": detect_language,
            "calculate_local": lambda *_: None,
            "identity_language": lambda *_: None,
            "identity_reply": lambda *_: None,
            "private_request_reply": lambda *_, **__: None,
            "_PRIVATE_VALUES": (),
            "refusal": lambda _: "refused",
            "public_quota_reply": lambda *_: None,
            "get_setting": AsyncMock(side_effect=setting),
            "upsert_user": AsyncMock(side_effect=upsert),
            "log_event": AsyncMock(),
            "_is_owner": lambda user: False, "_is_staff": lambda user: False,
            "_check_rate_limit": lambda *args: True,
            "_language_keyboard": lambda: "choose", "_main_reply_keyboard": lambda lang: f"keyboard:{lang}",
            "_sync_user_menu_commands": AsyncMock(),
            "_LANGUAGE_CHANGED": {lang: f"switch:{lang}" for lang in ("en", "ru", "uz")},
            "_localized": lambda lang, ru, uz, en: {"ru": ru, "uz": uz, "en": en}[lang],
            "_PENDING_REFERRALS": {},
            "apply_referral": AsyncMock(),
            "_notify_referral_awarded": AsyncMock(),
            "_is_solved_trigger": lambda text: False,
            "_ALL_MENU_BUTTONS": {"🌐 Language"}, "_MENU_BTN_SOLVED": set(),
            "_MENU_BTN_MODE": set(), "_MENU_BTN_REF": set(), "_MENU_BTN_NEW": set(),
            "_MENU_BTN_STATUS": set(), "_MENU_BTN_IDEAS": set(), "_MENU_BTN_REPORT": set(),
            "_MENU_BTN_LANG": {"🌐 Language"},
            "get_instant_reply_info": Mock(side_effect=lambda _id, text, lang: (f"reply:{lang}", "greeting", lang)),
            "logger": Mock(),
        }
        exec(compile(module, "bot_handlers.py", "exec"), ns)
        return ns

    @staticmethod
    def message(text, chat_type="private"):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=12, first_name="Test", username="test", language_code="ru"),
            chat=SimpleNamespace(id=12, type=chat_type),
            text=text, caption=None, photo=None, document=None, voice=None, audio=None,
            answer=AsyncMock(),
        )

    async def test_same_turn_switch_and_ui(self):
        ns = self.load_handler_namespace("ru")
        msg = self.message("Hello")
        await ns["handle_message"](msg, Mock())
        self.assertEqual([call.kwargs.get("count_message") for call in ns["upsert_user"].await_args_list], [True, False])
        self.assertEqual(ns["upsert_user"].await_args_list[1].kwargs.get("set_language"), "en")
        self.assertEqual(ns["get_instant_reply_info"].call_args.args[-1], "en")
        self.assertEqual([call.args[0] for call in msg.answer.await_args_list], ["switch:en", "reply:en"])

    async def test_neutral_reply_does_not_change_db_or_ui(self):
        ns = self.load_handler_namespace("uz")
        msg = self.message("ok")
        await ns["handle_message"](msg, Mock())
        self.assertEqual(ns["upsert_user"].await_count, 1)
        self.assertEqual(msg.answer.await_args.args[0], "reply:uz")

    async def test_first_clear_message_does_not_force_language_menu(self):
        ns = self.load_handler_namespace("")
        msg = self.message("Salom")
        await ns["handle_message"](msg, Mock())
        self.assertEqual(ns["upsert_user"].await_args_list[1].kwargs.get("set_language"), "uz")
        self.assertEqual(msg.answer.await_args.args[0], "reply:uz")

    async def test_group_does_not_switch_shared_menu(self):
        ns = self.load_handler_namespace("ru")
        msg = self.message("Hello", chat_type="group")
        await ns["handle_message"](msg, Mock())
        ns["_sync_user_menu_commands"].assert_not_awaited()
        self.assertEqual(msg.answer.await_args.args[0], "reply:en")

    async def test_persistence_failure_still_answers_in_new_language(self):
        ns = self.load_handler_namespace("ru")
        ns["upsert_user"].side_effect = [{"language": "ru", "status": "active"}, RuntimeError("offline")]
        msg = self.message("Hello")
        await ns["handle_message"](msg, Mock())
        self.assertEqual(msg.answer.await_args.args[0], "reply:en")


if __name__ == "__main__":
    unittest.main()

