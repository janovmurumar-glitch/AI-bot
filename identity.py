"""Deterministic identity responses for AI AssistantUz.

This is intentionally a narrow intent recognizer, not a substring filter.
It answers only a direct, standalone request for the assistant's name or
identity (including Russian transliteration and Uzbek Cyrillic), so quoted
translations, other people's names and public model questions pass through.
"""
from __future__ import annotations

import re
import unicodedata

BRAND_NAME = "AI AssistantUz"

_REPLIES = {
    "ru": f"Меня зовут {BRAND_NAME}.",
    "uz": f"Mening ismim {BRAND_NAME}.",
    "en": f"My name is {BRAND_NAME}.",
}

_APOSTROPHES = str.maketrans({
    "‘": "'", "’": "'", "ʻ": "'", "ʼ": "'", "´": "'", "＇": "'",
})

# Only repeated, known politeness formulas are stripped. Arbitrary text
# (e.g. "translate", "переведи", "tarjima") is never stripped.
_RU_PREFIX = (
    r"(?:привет(?:ик|ствую)?|здравствуйте|здравствуй|доброе утро|добрый (?:день|вечер)|"
    r"пожалуйста|скажи(?:те)?(?: мне)?(?: пожалуйста)?|подскажи(?:те)?|"
    r"можешь(?: ли)?(?: сказать| подсказать)?|можно узнать|интересно|"
    r"ответь(?:те)?(?: пожалуйста)?|друг|бот)"
)
_RU_SUFFIX = r"(?:пожалуйста|плиз|спасибо|если можно|если не сложно|друг|бро|бот)"
_RU_LAT_PREFIX = (
    r"(?:privet(?:ik)?|privit|zdravstvuy(?:te)?|zdrastvuy(?:te)?|"
    r"pozhaluysta|pozhalusta|pozhaluista|pojaluysta|pojalusta|"
    r"skazhi(?:te)?(?: mne)?|skaji(?:te)?|podskazhi(?:te)?|"
    r"mozhesh(?: skazat)?|mojesh(?: skazat)?|mojno uznat|dru[gk]|bot)"
)
_RU_LAT_SUFFIX = r"(?:pozhaluysta|pozhalusta|pojaluysta|pliz|spasibo|drug|bro)"
_UZ_PREFIX = (
    r"(?:salom|assalom(?:u)?(?: alaykum)?|salom alaykum|iltimos|"
    r"ayt(?:ib)? ber(?:ing)?|ayt(?:ing)?|aytchi|aytingchi|menga|"
    r"xayrli (?:tong|kun|kech)|do'stim|bot)"
)
_UZ_SUFFIX = r"(?:iltimos|rahmat|raxmat|do'stim|aka|uka)"
_UZ_CYR_PREFIX = (
    r"(?:салом|ассалом(?:у)?(?: алайкум)?|илтимос|"
    r"айт(?:иб)? бер(?:инг)?|айт(?:инг)?|айтчи|айтингчи|менга|"
    r"хайрли (?:тонг|кун|кеч)|дўстим|дустим|бот)"
)
_UZ_CYR_SUFFIX = r"(?:илтимос|раҳмат|рахмат|дўстим|дустим|ака|ука)"
_EN_PREFIX = (
    r"(?:hello|hi|hey|good morning|good afternoon|good evening|please|"
    r"can you(?: please)? tell me|could you(?: please)? tell me|"
    r"would you(?: please)? tell me|may i ask|tell me|i'd like to know)"
)
_EN_SUFFIX = r"(?:please|thanks|thank you|if you don't mind)"

# Provider names listed only inside explicitly self-addressed questions.
# "What is ChatGPT?" and "Compare ChatGPT and Gemini" are not matches.
_MODEL = r"(?:chat\s*gpt|чат\s*гпт|чатгпт|gpt(?:[- ]?[345](?:\.\d+)?)?|гпт|gemini|джемини|claude|клод|openai|llama|groq|deepseek|copilot|ai\s*assistantuz)"
_MODEL_ALTS = rf"{_MODEL}(?:\s+(?:or|или|yoki|ёки)\s+{_MODEL})?"

_RULES: tuple[tuple[str, str, str, str], ...] = (
    (
        "ru", _RU_PREFIX, _RU_SUFFIX,
        rf"(?:"
        r"как(?: же)? (?:тебя|вас) зовут|как зовут (?:тебя|вас)|(?:тебя|вас) как зовут|"
        r"как(?: тебя| вас) зовут|как(?: тебя| вас) (?:звать|называть)|"
        r"как (?:к тебе|к вам) обращать(?:ся)?|как (?:мне )?(?:тебя|вас) (?:звать|назвать)|"
        r"как (?:мне )?к (?:тебе|вам) обратиться|"
        r"какое (?:у тебя|у вас) имя|какое (?:тво[её]|ваше) имя|"
        r"как (?:тво[её]|ваше) имя|(?:тво[её]|ваше) имя|имя (?:тво[её]|ваше)|"
        r"назови(?:те)? (?:сво[её]|тво[её]|ваше) имя|"
        r"скажи(?:те)? (?:сво[её]|тво[её]|ваше) имя|"
        r"(?:скажи|назови|напиши)(?:те)? имя сво[её]|назови себя|"
        r"представься|представьтесь|назовись|кто (?:ты|вы)(?: такой| такая)?|"
        r"(?:ты|вы) кто(?: такой| такая)?|"
        rf"(?:ты|вы) (?:это )?{_MODEL_ALTS}|"
        rf"тебя зовут {_MODEL}"
        r")",
    ),
    (
        "ru", _RU_LAT_PREFIX, _RU_LAT_SUFFIX,
        rf"(?:"
        r"kak (?:tebya|tebia|teba|vas) (?:zovut|zavut|zovyt|zvati|zvat|nazyvat)|"
        r"kak (?:zovut|zavut|zovyt) (?:tebya|tebia|teba|vas)|"
        r"kak k (?:tebe|vam) (?:obrashatsya|obrashchatsya)|"
        r"kakoe u (?:tebya|tebia|vas) imya|"
        r"(?:tvoye|tvoe|tvoio|vashe) imya|imya (?:tvoye|tvoe|vashe)|"
        r"(?:nazovi|nazavy|nazovi te|skazhi|skaji) (?:svoe|svoye|svoyo|tvoe|vashe) imya|"
        r"(?:nazovi|skazhi|skaji|napishi) imya (?:svoe|svoye|tvoye|tvoe)|nazovi sebya|predstavsya|predstavtes|"
        r"kto (?:ty|ti|vy)|(?:ty|ti|vy) kto|"
        rf"(?:ty|ti|vy) (?:eto )?{_MODEL_ALTS}"
        r")",
    ),
    (
        "uz", _UZ_PREFIX, _UZ_SUFFIX,
        rf"(?:"
        r"(?:isming(?:iz)?|ismin|ismini|ismiz|ot(?:ing|in|ingiz)|noming(?:iz)?) (?:nima|qanaqa|qanday|qaysi)|"
        r"(?:isming(?:iz)?|ismini|isming(?:iz)?ni|noming(?:iz)?ni|oting(?:iz)?ni) (?:ber(?:ing|chi)?|ayt(?:ing|chi)?|et|aytib ber(?:ing)?|yoz(?:ing)?|yozib ber(?:ing)?)|"
        r"(?:isming(?:iz)?|noming(?:iz)?|oting(?:iz)?) (?:nima edi|kim)|"
        r"(?:sening|sizning) (?:isming(?:iz)?|noming(?:iz)?|oting(?:iz)?) (?:nima|qanaqa|qanday)|"
        r"(?:sen|siz) kim(?:san|siz)?|kimsan|kimsiz|"
        r"o'zingni tanishtir|o'zingizni tanishtiring|"
        rf"(?:sen|siz) {_MODEL_ALTS}(?:misan|misiz|mi)?"
        r")",
    ),
    (
        "uz", _UZ_CYR_PREFIX, _UZ_CYR_SUFFIX,
        rf"(?:"
        r"(?:исминг(?:из)?|исмини|исмин|исмиз|от(?:инг|ин|ингиз)|номинг(?:из)?) (?:нима|қанақа|канака|қандай|кандай|қайси|кайси)|"
        r"(?:исминг(?:из)?|исмини|исминг(?:из)?ни|номинг(?:из)?ни|отинг(?:из)?ни) (?:бер(?:инг|чи)?|айт(?:инг|чи)?|эт|айтиб бер(?:инг)?|ёз(?:инг)?|ёзиб бер(?:инг)?)|"
        r"(?:сенинг|сизнинг) (?:исминг(?:из)?|номинг(?:из)?|отинг(?:из)?) (?:нима|қанақа|канака|қандай|кандай)|"
        r"(?:сен|сиз) ким(?:сан|сиз)?|кимсан|кимсиз|"
        r"(?:ўзингни|узингни) таништир|(?:ўзингизни|узингизни) таништиринг|"
        rf"(?:сен|сиз) {_MODEL_ALTS}(?:мисан|мисиз|ми)?"
        r")",
    ),
    (
        "en", _EN_PREFIX, _EN_SUFFIX,
        rf"(?:"
        r"what(?: is|'s) (?:your|ur) name|what name do you (?:have|use)|your name|"
        r"what are you called|what(?: should| do| can) i call you|"
        r"how(?: should| do| can) i (?:call|address) you|"
        r"say your name|tell me your name|give me your name|state your name|"
        r"introduce yourself|who are you|what are you|"
        rf"are you {_MODEL_ALTS}|"
        rf"is your name {_MODEL}"
        r")",
    ),
)

# Remove recognized greetings/politeness even when separated by commas or
# question punctuation ("Привет! Как тебя зовут?").
_SEP = r"[\s,!.?…:;]+"
_TRAILING = " \t\r\n!?.,…:;😊🙂👋🙏😉"


def _clean(text: str) -> str:
    value = unicodedata.normalize("NFKC", text).translate(_APOSTROPHES).casefold()
    value = " ".join(value.split())
    return value.strip(_TRAILING)


def _candidates(value: str, prefix: str, suffix: str) -> set[str]:
    # Match at every stripping stage; "скажи своё имя" is itself a full
    # request, even though "скажи" is also a polite prefix to "как зовут".
    found = {value}
    frontier = {value}
    for _ in range(4):
        next_frontier = set()
        for candidate in frontier:
            for stripped in (
                re.sub(rf"^{prefix}{_SEP}", "", candidate, count=1),
                re.sub(rf"{_SEP}{suffix}$", "", candidate, count=1),
            ):
                stripped = stripped.strip(_TRAILING)
                if stripped and stripped not in found:
                    next_frontier.add(stripped)
        if not next_frontier:
            break
        found.update(next_frontier)
        frontier = next_frontier
    return found


def identity_language(text: str | None) -> str | None:
    """Return the direct name/identity request's language, or None."""
    if not text or len(text) > 180:
        return None
    # Quotes, code and URLs are not direct identity requests.
    if any(marker in text for marker in ('"', "«", "»", "“", "”", "\x60", "http://", "https://")):
        return None
    value = _clean(text)
    if not value:
        return None
    for language, prefix, suffix, core in _RULES:
        if any(re.fullmatch(core, candidate) for candidate in _candidates(value, prefix, suffix)):
            return language
    return None


def identity_reply(text: str | None, fallback_lang: str | None = None) -> str | None:
    """Return an exact localized brand answer to a direct identity request.

    The optional fallback argument supports the existing guard call pattern;
    it does not override the explicit language found in the identity question.
    """
    language = identity_language(text)
    return _REPLIES.get(language) if language else None

