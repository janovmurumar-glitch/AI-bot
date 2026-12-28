"""Fast, offline calculator for short, unambiguous RU/UZ/EN requests.

Only the explicit arithmetic grammar below is evaluated. No Python eval, AST
execution, shell commands, model calls or third-party math dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
import re
import unicodedata

_MAX_INPUT = 512
_MAX_TOKENS = 128
_MAX_DIGITS = 32
_MAX_BITS = 512
_MAX_POWER = 64

_MESSAGES = {
    "ru": {"zero": "На ноль делить нельзя.", "large": "Слишком большое вычисление.",
           "invalid": "Проверь выражение: в нём есть ошибка.",
           "infinite": "Бесконечно много решений.", "none": "Нет решений.",
           "true": "Равенство верно.", "false": "Равенство неверно."},
    "uz": {"zero": "Nolga bo‘lish mumkin emas.", "large": "Hisoblash juda katta.",
           "invalid": "Ifodani tekshiring: unda xato bor.",
           "infinite": "Cheksiz ko‘p yechim bor.", "none": "Yechim yo‘q.",
           "true": "Tenglik to‘g‘ri.", "false": "Tenglik noto‘g‘ri."},
    "en": {"zero": "Division by zero is undefined.", "large": "The calculation is too large.",
           "invalid": "Please check the expression; it contains an error.",
           "infinite": "Infinitely many solutions.", "none": "No solution.",
           "true": "The equality is true.", "false": "The equality is false."},
}


class _Invalid(ValueError):
    pass


class _TooLarge(ValueError):
    pass


class _Unsupported(ValueError):
    """Recognizable mathematics outside this deliberately small local grammar."""


@dataclass(frozen=True)
class _Linear:
    a: Fraction = Fraction(0)
    b: Fraction = Fraction(0)


def _checked(a: Fraction, b: Fraction) -> _Linear:
    if any(abs(v.numerator).bit_length() > _MAX_BITS or v.denominator.bit_length() > _MAX_BITS
           for v in (a, b)):
        raise _TooLarge
    return _Linear(a, b)


def _constant(value: Fraction) -> _Linear:
    return _checked(Fraction(0), value)


def _add(left: _Linear, right: _Linear, sign: int = 1) -> _Linear:
    return _checked(left.a + sign * right.a, left.b + sign * right.b)


def _multiply(left: _Linear, right: _Linear) -> _Linear:
    if left.a and right.a:
        raise _Unsupported
    return _checked(left.a * right.b + right.a * left.b, left.b * right.b)


def _divide(left: _Linear, right: _Linear) -> _Linear:
    if right.a:
        raise _Unsupported
    if not right.b:
        raise ZeroDivisionError
    return _checked(left.a / right.b, left.b / right.b)


def _power(left: _Linear, right: _Linear) -> _Linear:
    if right.a or right.b.denominator != 1:
        raise _Unsupported
    exponent = right.b.numerator
    if abs(exponent) > _MAX_POWER:
        raise _TooLarge
    if left.a:
        if exponent == 1:
            return left
        if exponent == 0:
            return _constant(Fraction(1))
        raise _Unsupported
    return _constant(left.b ** exponent)


# All replacements are anchored to operator words or to an entire command.
# Numeric adjacency ("3karra5") is allowed, ordinary words aren't split.
# Unicode lookarounds protect a match embedded inside an unrelated word.
def _operator(pattern: str, replacement: str, text: str) -> str:
    return re.sub(r"(?<![^\W\d_])(?:" + pattern + r")(?![^\W\d_])",
                  replacement, text, flags=re.IGNORECASE)


_UZ_MULT = r"(?:ko'?paytir(?:ing|uv|ish|ilgan|gan|ib)?|ko'?payga|ko'?pauga|kopauga|kopayauga|karra|кўпайтир(?:инг|ув|иш|иб)?|купайтир(?:инг|ув|иш|иб)?|кўпауга|купауга|копауга|карра)"
_UZ_DIV = r"(?:bo'?l(?:ing|ish|uv|ib)?|бўл(?:инг|иш|ув)?|бул(?:инг|иш|ув)?)"
_UZ_ADD = r"(?:qo'?sh(?:ing|ish|uv|ib)?|қўш(?:инг|иш|ув)?|куш(?:инг|иш|ув)?)"
_UZ_SUB = r"(?:ayir(?:ing|ish|uv|ib)?|айир(?:инг|иш|ув)?)"

# Exclude likely stand-alone dates and clock times; explicit "calculate..."
# still permits mathematical use of the same numbers.
_DATE = re.compile(r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[./]\d{1,2}[./]\d{4})")
_CLOCK = re.compile(r"(?:[01]?\d|2[0-3]):[0-5]\d")
_PREFIX = re.compile(
    r"^(?:(?:please|пожалуйста)\s+)?(?:what(?:'s| is)|how much is|calculate|compute|evaluate|solve(?: the)?(?: equation)?|"
    r"сколько(?:\s+будет)?|посчитай(?:те)?|вычисли(?:те)?|реши(?:те)?(?:\s+уравнение)?|"
    r"skolko(?:\s+budet)?|poschita(?:y|i)(?:te)?|vychisli(?:te)?|reshi(?:te)?(?:\s+uravnenie)?|"
    r"hisobla(?:ng|b\s+ber)?|(?:tenglamani|misolni)\s+yech(?:ing|ib\s+ber)?|yech(?:ing|ib\s+ber)?|"
    r"ҳисобла(?:нг)?|хисобла(?:нг)?|(?:тенгламани|мисолни)\s+еч(?:инг)?|еч(?:инг)?)\s*:?\s+",
    flags=re.IGNORECASE,
)
_SUFFIX = re.compile(
    r"\s+(?:qancha(?:\s+bo'?ladi)?|necha(?:\s+bo'?ladi)?|nechiga\s+teng|"
    r"қанча(?:\s+бўлади)?|неча(?:\s+бўлади)?|сколько(?:\s+будет)?|skolko(?:\s+budet)?|equals(?:\s+what)?|please|пожалуйста|pozhaluysta|ber(?:ing)?|бер(?:инг)?)$",
    flags=re.IGNORECASE,
)


def _normalize(text: str) -> str:
    # Ordinary NFKC would turn 2² into 22, not 2^2.
    super_digits = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
    text = re.sub(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+", lambda m: "^(" + m.group().translate(super_digits) + ")", text)
    text = unicodedata.normalize("NFKC", text).strip().casefold()
    text = text.translate(str.maketrans({
        "−": "-", "–": "-", "—": "-", "×": "*", "·": "*", "∙": "*",
        "÷": "/", "’": "'", "‘": "'", "ʻ": "'", "ʼ": "'", "´": "'",
    }))
    text = text.strip(" \t?!")
    # A final full stop is punctuation; decimals retain their internal dots.
    text = text.rstrip(".").strip()
    if _DATE.fullmatch(text) or _CLOCK.fullmatch(text):
        return ""
    compact_digits = re.sub(r"\D", "", text)
    if (len(compact_digits) >= 8
            and (re.fullmatch(r"\+\d[\d\s().-]+", text)
                 or re.fullmatch(r"\d{2,3}(?:[- .()]\s*\d{2,4}){3,}", text))):
        return ""
    text = _PREFIX.sub("", text, count=1)
    text = _SUFFIX.sub("", text, count=1).strip()

    # Natural-language prefix arithmetic.
    for pattern, op, reverse in (
        (r"(?:multiply|умнож(?:ь|ить|ьте)|umnozh(?:it|i|te|ay))\s+(.+?)\s+(?:by|на|na)\s+(.+)", "*", False),
        (r"(?:divide|раздел(?:и|ить|ите)|razdel(?:it|i|ite))\s+(.+?)\s+(?:by|на|na)\s+(.+)", "/", False),
        (r"add\s+(.+?)\s+(?:and|to)\s+(.+)", "+", False),
        (r"subtract\s+(.+?)\s+from\s+(.+)", "-", True),
        (r"сложи(?:те)?\s+(.+?)\s+и\s+(.+)", "+", False),
        (r"вычти(?:те)?\s+(.+?)\s+из\s+(.+)", "-", True),
        (r"(.+?)\s*(?:ni|ни)\s+(.+?)\s*(?:ga|га)\s+" + _UZ_MULT, "*", False),
        (r"(.+?)\s*(?:ni|ни)\s+(.+?)\s*(?:ga|га)\s+" + _UZ_DIV, "/", False),
        (r"(.+?)\s*(?:ga|га)\s+(.+?)\s*(?:ni|ни)\s+" + _UZ_ADD, "+", False),
        (r"(.+?)\s*(?:ni|ни)\s+(.+?)\s*(?:ga|га)\s+" + _UZ_ADD, "+", False),
        (r"(.+?)\s*(?:dan|дан)\s+(.+?)\s*(?:ni|ни)\s+" + _UZ_SUB, "-", False),
    ):
        found = re.fullmatch(pattern, text)
        if found:
            first, second = found.group(1), found.group(2)
            if reverse:
                first, second = second, first
            text = f"({first}){op}({second})"
            break

    # Explicit percent-of phrases need /100 rather than a remainder operation.
    text = re.sub(r"(?<=\d)\s*(?:%|percent|процент(?:ов|а)?|procent(?:ov|a)?|foiz|фоиз)\s+(?:of|от|ot|dan)\s+", "/100*", text)
    text = _operator(
        _UZ_MULT + r"|times|multiplied\s+by|multiply\s+by|умнож(?:ить|ь|ьте|енное)\s+на|умножение\s+на|umnozh(?:it|i|te|ay)\s+na",
        "*", text)
    text = _operator(
        _UZ_DIV + r"|divided\s+by|divide\s+by|over|раздел(?:ить|и|ите|ённое)\s+на|делить\s+на|razdel(?:it|i|ite)\s+na|delit\s+na",
        "/", text)
    text = _operator(_UZ_ADD + r"|plus|plyus|plius|плюс", "+", text)
    text = _operator(_UZ_SUB + r"|minus|минус", "-", text)

    text = text.replace("**", "^")
    # x/х between numbers is an operator unless an equation declares a variable.
    if "=" not in text or text.endswith("="):
        text = re.sub(r"(?<=\d)\s*[xх]\s*(?=\d)", "*", text)
    text = text.translate(str.maketrans({"х": "x", "у": "y", "з": "z", ":": "/"}))
    text = re.sub(r"(?<![a-z.,])\,(?=\d)", ".", text)
    return text.strip()


_TOKEN = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)|[xyz+\-*/^()=%]")
_MATH_CHARS = re.compile(r"[0-9xyz+\-*/^()=.%\s]+")


class _Parser:
    def __init__(self, tokens: list[str]):
        self.tokens = tokens
        self.i = 0
        self.variable: str | None = None

    def peek(self) -> str:
        return self.tokens[self.i] if self.i < len(self.tokens) else ""

    def take(self) -> str:
        token = self.peek()
        if not token:
            raise _Invalid
        self.i += 1
        return token

    def expr(self) -> _Linear:
        result = self.term()
        while self.peek() in ("+", "-"):
            operator = self.take()
            result = _add(result, self.term(), 1 if operator == "+" else -1)
        return result

    def term(self) -> _Linear:
        result = self.unary()
        while True:
            operator = self.peek()
            if operator == "*":
                self.take()
                result = _multiply(result, self.unary())
            elif operator == "/":
                self.take()
                result = _divide(result, self.unary())
            elif operator in ("(", "x", "y", "z"):
                # Allow 2x and 3(x+1), but never adjacent numeric literals.
                result = _multiply(result, self.unary())
            else:
                return result

    def unary(self) -> _Linear:
        if self.peek() in ("+", "-"):
            operator = self.take()
            result = self.unary()
            return result if operator == "+" else _checked(-result.a, -result.b)
        return self.power()

    def power(self) -> _Linear:
        result = self.primary()
        # Postfix percent, e.g. 25% = 1/4. A remainder syntax is unsupported.
        if self.peek() == "%":
            self.take()
            result = _divide(result, _constant(Fraction(100)))
        if self.peek() == "^":
            self.take()
            result = _power(result, self.unary())
        return result

    def primary(self) -> _Linear:
        token = self.take()
        if token == "(":
            result = self.expr()
            if self.take() != ")":
                raise _Invalid
            return result
        if token in ("x", "y", "z"):
            if self.variable and token != self.variable:
                raise _Unsupported
            self.variable = token
            return _Linear(Fraction(1), Fraction(0))
        if token[0].isdigit() or token.startswith("."):
            if sum(char.isdigit() for char in token) > _MAX_DIGITS:
                raise _TooLarge
            try:
                return _constant(Fraction(token))
            except (ValueError, ZeroDivisionError) as exc:
                raise _Invalid from exc
        raise _Invalid


def _format(number: Fraction) -> str:
    if number.denominator == 1:
        return str(number.numerator)
    denominator = number.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        twos += 1
        denominator //= 2
    while denominator % 5 == 0:
        fives += 1
        denominator //= 5
    places = max(twos, fives)
    if denominator == 1 and places <= 20:
        scaled = abs(number.numerator) * 10 ** places // number.denominator
        digits = str(scaled).zfill(places + 1)
        value = digits[:-places] + "." + digits[-places:]
        return ("-" if number < 0 else "") + value.rstrip("0").rstrip(".")
    with localcontext() as context:
        context.prec = 12
        approx = Decimal(number.numerator) / Decimal(number.denominator)
        return f"{number.numerator}/{number.denominator} (≈ {approx:.10g})"


def calculate_local(text: str, lang: str = "ru") -> str | None:
    """Return an exact result/localized math error, or None for nonlocal tasks.

    Non-math requests and unsupported nonlinear/multivariable math remain on
    the regular bot path. Math-looking malformed expressions are handled
    locally rather than consuming an LLM request. Size limits apply before
    parsing, and every arithmetic operation is checked.
    """
    if not isinstance(text, str) or not text.strip() or len(text) > _MAX_INPUT:
        return None
    if "\n" in text.strip() or "\r" in text.strip():
        return None
    expression = _normalize(text)
    messages = _MESSAGES.get(lang, _MESSAGES["ru"])
    if (not expression or not _MATH_CHARS.fullmatch(expression)
            or not (re.search(r"\d", expression) or ("=" in expression and re.search(r"[xyz]", expression)))):
        return None
    # A mere number, phone number, or unsupported symbol does not trigger math.
    if not re.search(r"[*/^=%()+-]", expression):
        return None
    if re.fullmatch(r"\+?\d{5,}", expression):
        return None

    if expression.endswith("="):
        expression = expression[:-1].rstrip()
    tokens = _TOKEN.findall(expression)
    if "".join(tokens) != re.sub(r"\s+", "", expression):
        return None
    if len(tokens) > _MAX_TOKENS:
        return messages["large"]
    # Do not evaluate malformed sequences with no actual arithmetic operator.
    if not tokens or len(tokens) == 1 or (len(tokens) == 2 and tokens[0] in ("+", "-")):
        return None
    try:
        parser = _Parser(tokens)
        left = parser.expr()
        if parser.peek() == "=":
            parser.take()
            right = parser.expr()
            if parser.peek():
                raise _Invalid
            delta = _add(left, right, -1)
            if not parser.variable:
                return messages["true"] if delta.b == 0 else messages["false"]
            if not delta.a:
                return messages["infinite"] if not delta.b else messages["none"]
            solution = _constant(-delta.b / delta.a).b
            return f"{parser.variable} = {_format(solution)}"
        if parser.peek():
            raise _Invalid
        if parser.variable:
            raise _Unsupported
        pretty = expression.replace("*", "×").replace("/", "÷")
        return f"{pretty} = {_format(left.b)}"
    except _Unsupported:
        return None
    except ZeroDivisionError:
        return messages["zero"]
    except (_TooLarge, RecursionError):
        return messages["large"]
    except _Invalid:
        return messages["invalid"]

