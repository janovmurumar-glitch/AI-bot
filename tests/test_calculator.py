"""Offline parser tests. No network, model, database or credentials."""
import unittest
from calculator import calculate_local


class CalculatorTest(unittest.TestCase):
    def assert_value(self, text, value, lang="ru"):
        result = calculate_local(text, lang)
        self.assertIsNotNone(result, text)
        self.assertTrue(result.endswith(" = " + value), (text, result, value))

    def test_user_reported_uzbek_typo(self):
        for text, expected in (
            ("3 kopauga 5", "15"),
            ("3 karra 5?", "15"),
            ("4939392 kopauga 5", "24696960"),
            ("3 ko'pauga 5", "15"),
            ("3kopauga5", "15"),
            ("3 ko‘paytir 5", "15"),
            ("3 koʼpaytir 5", "15"),
            ("3ni 5ga ko'paytir", "15"),
            ("3 ni 5 ga ko‘paytirib ber", "15"),
            ("3 кўпайтир 5", "15"),
            ("3 кўпауга 5", "15"),
            ("3 карра 5", "15"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, expected, "uz")

    def test_uzbek_operators_and_questions(self):
        for text, result in (
            ("3 qo'sh 5", "8"),
            ("7 ayir 2", "5"),
            ("12 bo'l 3", "4"),
            ("12ni 3ga bo'ling", "4"),
            ("3ga 5ni qo'sh", "8"),
            ("5dan 2ni ayir", "3"),
            ("hisobla 10+4", "14"),
            ("6 karra 7 qancha bo'ladi?", "42"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, result, "uz")

    def test_russian_latin(self):
        for text, result in (
            ("3 plyus 5", "8"),
            ("3 umnozhit na 5", "15"),
            ("10 razdelit na 2", "5"),
            ("skolko budet 2+2", "4"),
            ("10 minus 4", "6"),
            ("umnozhit 7 na 8", "56"),
            ("poschitai 3+6", "9"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, result)

    def test_cyrillic_and_english(self):
        for text, result in (
            ("сколько будет 3 умножить на 5?", "15"),
            ("10 разделить на 2", "5"),
            ("вычти 3 из 10", "7"),
            ("what is 3 times 5?", "15"),
            ("multiply 3 by 5", "15"),
            ("divide 12 by 3", "4"),
            ("subtract 3 from 10", "7"),
            ("add 3 and 5", "8"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, result)

    def test_precedence(self):
        for text, result in (
            ("2+3*4", "14"), ("(2+3)*4", "20"), ("2(3+4)", "14"),
            ("2^3^2", "512"), ("2**3**2", "512"), ("-2^2", "-4"),
            ("(-2)^2", "4"), ("-2^-2", "-0.25"), ("2²", "4"), ("3×5", "15"),
            ("3 x 5", "15"), ("3х5", "15"), ("8÷2", "4"), ("2+2=", "4"),
            ("2 × 3 + 4", "10"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, result)

    def test_decimal_and_percent(self):
        for text, result in (
            ("1,5+2,25", "3.75"), ("0.1+0.2", "0.3"), (",5+2,5", "3"),
            ("5/2", "2.5"), ("-1/8", "-0.125"), ("10% of 200", "20"),
            ("10 процентов от 200", "20"), ("25%*80", "20"),
        ):
            with self.subTest(text=text):
                self.assert_value(text, result)
        self.assertIn("1/3 (≈ ", calculate_local("1/3"))

    def test_linear_equations(self):
        for text, result in (
            ("2x+3=9", "x = 3"), ("реши уравнение 2x-8=0", "x = 4"),
            ("2(x-3)=4", "x = 5"), ("5x+2=3x+8", "x = 3"),
            ("x/2+1=5", "x = 8"), ("solve y + 1 = 5", "y = 4"),
            ("2x=1", "x = 0.5"), ("2х + 1 = 7", "x = 3"),
        ):
            with self.subTest(text=text):
                self.assertEqual(calculate_local(text), result)
        self.assertEqual(calculate_local("x=x", "en"), "Infinitely many solutions.")
        self.assertEqual(calculate_local("2x=2x+1", "en"), "No solution.")
        self.assertEqual(calculate_local("2+2=4", "en"), "The equality is true.")
        self.assertEqual(calculate_local("2+2=5", "en"), "The equality is false.")

    def test_ordinary_messages_pass_through(self):
        for text in (
            "", "hello", "salom", "Привет", "Write Python code 2+2", "x",
            "I am 20 years old", "3", "+5", "2026-12-28", "12/28/2026",
            "12:30", "+998901234567", "+998 90 123 45 67", "+7 (999) 123-45-67",
            "998-90-123-45-67", "12.01.2025", "v1.2.3", "2+3 please explain",
            "x^2=4", "2x+3y=9", "sqrt(4)", "__import__('os').system('id')",
            "2+2\n3+3", "2"*513,
        ):
            with self.subTest(text=text):
                self.assertIsNone(calculate_local(text))

    def test_safe_errors_and_limits(self):
        self.assertIn("ноль", calculate_local("10/0"))
        self.assertIn("Nolga", calculate_local("10÷0", "uz"))
        self.assertIn("zero", calculate_local("1/(2-2)", "en"))
        self.assertIn("zero", calculate_local("0^-1", "en"))
        self.assertIn("error", calculate_local("3+*4", "en"))
        self.assertIn("error", calculate_local("(2+3", "en"))
        self.assertIn("error", calculate_local("2=3=4", "en"))
        self.assertIn("too large", calculate_local("2^1000", "en"))
        self.assertIn("too large", calculate_local("9"*40 + "+1", "en"))
        self.assertIn("too large", calculate_local("1+"*100 + "1", "en"))
        self.assertIn("too large", calculate_local("(2^64)^64", "en"))


if __name__ == "__main__":
    unittest.main()

