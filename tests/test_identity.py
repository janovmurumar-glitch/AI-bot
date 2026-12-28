"""Regression tests for free localized direct brand identity responses."""
import unittest

from identity import BRAND_NAME, identity_language, identity_reply


class IdentityQuestionsTests(unittest.TestCase):
    def test_russian_name_and_identity(self):
        for question in (
            "как тебя зовут",
            "Как вас зовут?",
            "Привет! Как тебя зовут?",
            "Пожалуйста, скажи своё имя!",
            "Тебя как зовут, бот?",
            "Как к тебе обращаться?",
            "Кто ты?",
            "Ты ChatGPT?",
            "ты ГПТ?",
            "ты Claude или Gemini?",
            "представься",
            "Какое у тебя имя?",
            "Твоё имя?",
        ):
            with self.subTest(question=question):
                self.assertEqual(identity_language(question), "ru")
                self.assertEqual(identity_reply(question, "uz"), f"Меня зовут {BRAND_NAME}.")

    def test_russian_latin_transliteration(self):
        for question in (
            "kak tebya zovut?",
            "kak tebia zavut",
            "kak zovut vas",
            "Privet! Kak tebya zovyt?",
            "skazhi svoe imya",
            "kto ty",
            "ty chatgpt?",
            "tvoye imya?",
            "pojalusta kak tebya zovut",
        ):
            with self.subTest(question=question):
                self.assertEqual(identity_language(question), "ru")
                self.assertEqual(identity_reply(question, "en"), f"Меня зовут {BRAND_NAME}.")

    def test_uzbek_latin_and_cyrillic(self):
        for question in (
            "Ismini ber", "isming nima?", "ismingiz nima", "oting nima",
            "Assalomu alaykum! Ismingiz nima?", "Menga ismingni aytib ber",
            "Iltimos, ismingizni ayting", "Ismingni aytchi", "Sen kimsan?",
            "Исмини бер", "Исминг нима", "Илтимос, исмингизни айтинг",
            "Отинг нима", "Сиз кимсиз?", "Ўзингни таништир",
        ):
            with self.subTest(question=question):
                self.assertEqual(identity_language(question), "uz")
                self.assertEqual(identity_reply(question, "ru"), f"Mening ismim {BRAND_NAME}.")

    def test_english_direct_name_and_identity(self):
        for question in (
            "What is your name?", "What's your name?", "what's ur name",
            "Could you please tell me your name?", "Hi! What's your name?",
            "Your name please", "What should I call you?", "Who are you?",
            "Are you ChatGPT?", "Are you ChatGPT or Gemini?",
            "Introduce yourself", "What are you called?",
        ):
            with self.subTest(question=question):
                self.assertEqual(identity_language(question), "en")
                self.assertEqual(identity_reply(question, "uz"), f"My name is {BRAND_NAME}.")

    def test_public_model_questions_and_others_names_are_not_intercepted(self):
        for question in (
            "что такое ChatGPT?", "Чем отличается ChatGPT от Gemini?",
            "Кто создал ChatGPT?", "Что нового в GPT-5?",
            "What is ChatGPT?", "Compare Claude and Gemini", "What model is ChatGPT?",
            "Is ChatGPT a language model?", "Gemini qanday ishlaydi?",
            "Как зовут моего друга?", "Как зовут Алису?", "Как зовут создателя ChatGPT?",
            "Назови имя", "какое имя выбрать для бота?", "Как меня зовут?",
            "What is my name?", "Tell me Alice's name", "What is his name?",
            "Ismim nima?", "Ismi nima?", "Ali ismini ber", "Mening ismim nima?",
        ):
            with self.subTest(question=question):
                self.assertIsNone(identity_language(question))
                self.assertIsNone(identity_reply(question))

    def test_translation_quoted_and_multi_intent_requests_pass_through(self):
        for question in (
            "Переведи «как тебя зовут» на английский",
            "Как тебя зовут по-английски?",
            'What does "your name" mean?', 'Translate "what is your name" to Uzbek',
            "how do you say what is your name in Russian",
            "Isming nima deb tarjima qil", "Tarjima: ismini ber",
            "`what is your name?`", "Как тебя зовут? Реши задачу 2+2",
            "What's your name and explain the code", "https://example.com/your-name",
            "", "Имя", "name", "please", "hello", "Ismini", "who created you",
        ):
            with self.subTest(question=question):
                self.assertIsNone(identity_language(question))
                self.assertIsNone(identity_reply(question))


if __name__ == "__main__":
    unittest.main()
