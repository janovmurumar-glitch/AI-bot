from __future__ import annotations

import asyncio
import html
import io
import logging
import random
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import openpyxl
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)
from pypdf import PdfReader

from agents import analyze_image_bytes, process_user_question, transcribe_voice_bytes, transform_reply_text
from quota import daily_quota_enabled, request_units, reserve_quota, finish_quota, valid_stars_payment
import config as bot_config
from config import OWNER_ID
from language_detection import (SUPPORTED_LANGUAGES, detect_language, resolve_language,
                                normalize_russian_translit, is_contextual_reply)
from calculator import calculate_local
from identity import identity_language, identity_reply
from security_guard import (configured_secret_values, contains_private_material, private_request_reply,
                            public_quota_reply, refusal)
from media_safety import LimitedMediaBuffer, MediaLimitExceeded, validate_office_archive, MAX_EXTRACTED_CHARS

IDEAS_FORM_URL = "https://docs.google.com/forms/d/e/1FAIpQLScfO4pmPOyzhcjb_mBpD5RLnHv7cwa6RPoKbf8yfuupQUD9Zw/viewform"
IDEAS_ADMIN_URL = "https://docs.google.com/forms/d/1gW8FLEf9Mv-6yQ7ILTopwsLgkiWURLqiv9LAmqI3qRc/edit#responses"
from db import (
    add_chat_message,
    apply_referral,
    clear_chat_history,
    clear_stats_events,
    get_referral_summary,
    mark_ref_link_issued,
    set_user_mode,
    consume_bonus_request,
    adjust_bonus_requests,
    apply_stars_payment,
    get_user_by_id,
    get_users_for_quota,
    delete_user,
    get_user_quota_status,
    get_all_chat_ids,
    get_recent_messages,
    get_recent_users,
    get_setting,
    get_staff,
    get_buyers_summary,
    get_revenue_summary,
    get_stats_summary,
    get_ui_text,
    invalidate_caches,
    log_audit,
    log_event,
    set_user_ban,
    set_user_role,
    upsert_user,
)

router = Router()
logger = logging.getLogger(__name__)
_PRIVATE_VALUES = configured_secret_values(bot_config)

_RATE_BUCKETS: dict[int, list[float]] = {}
STAFF_ROLES = {"owner", "super_admin", "admin", "moderator", "support"}


def _is_staff(user: dict[str, Any]) -> bool:
    return user.get("role") in STAFF_ROLES or user.get("telegram_id") == OWNER_ID


def _is_owner(user: dict[str, Any]) -> bool:
    return user.get("role") == "owner" or user.get("telegram_id") == OWNER_ID


def _check_rate_limit(telegram_id: int, limit_per_min: int) -> bool:
    now = time.monotonic()
    bucket = [t for t in _RATE_BUCKETS.get(telegram_id, []) if now - t < 60.0]
    if len(bucket) >= limit_per_min:
        _RATE_BUCKETS[telegram_id] = bucket
        return False
    bucket.append(now)
    _RATE_BUCKETS[telegram_id] = bucket
    return True


def _language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇬🇧 English", callback_data="lang:en")],
        [InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang:ru")],
        [InlineKeyboardButton(text="🇺🇿 O‘zbekcha", callback_data="lang:uz")],
    ])


def _rating_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="1", callback_data="rate:1"),
        InlineKeyboardButton(text="2", callback_data="rate:2"),
        InlineKeyboardButton(text="3", callback_data="rate:3"),
        InlineKeyboardButton(text="4", callback_data="rate:4"),
        InlineKeyboardButton(text="5", callback_data="rate:5"),
    ]])


_MENU_BTN_SOLVED = {"✅ Вопрос решен", "✅ Savol hal", "✅ Question solved"}
_MENU_BTN_MODE = {"🎭 Режим", "🎭 Rejim", "🎭 Mode"}
_MENU_BTN_STATUS = {"📊 Статус", "📊 Holat", "📊 Status"}
_MENU_BTN_REF = {"🎁 +5 бонус", "🎁 +5 bonus", "🎁 +5 запросов", "🎁 +5 so‘rov", "🎁 +5 requests"}
_MENU_BTN_NEW = {"🧹 Новый чат", "🧹 Yangi chat", "🧹 New chat"}
_MENU_BTN_IDEAS = {"💡 Идеи", "💡 G‘oyalar", "💡 Ideas"}
_MENU_BTN_REPORT = {"🐞 Сбой", "🐞 Xatolik", "🐞 Report"}
_MENU_BTN_LANG = {"🌐 Язык", "🌐 Til", "🌐 Language"}
# Old reply keyboards may still be visible. Tapping their labels is an action,
# not a user preference to switch back to the language of that old keyboard.
_ALL_MENU_BUTTONS = (
    _MENU_BTN_SOLVED | _MENU_BTN_MODE | _MENU_BTN_STATUS | _MENU_BTN_REF
    | _MENU_BTN_NEW | _MENU_BTN_IDEAS | _MENU_BTN_REPORT | _MENU_BTN_LANG
)

_LANGUAGE_CHANGED = {
    "ru": "🌐 Язык переключён на русский.",
    "uz": "🌐 Til o‘zbekchaga o‘zgartirildi.",
    "en": "🌐 Language switched to English.",
}


def _localized(lang: str, ru: str, uz: str, en: str) -> str:
    return {"ru": ru, "uz": uz, "en": en}.get(lang, ru)

# Временный кэш ожидающих рефералов (если новый пользователь ещё не выбрал язык)
_PENDING_REFERRALS: dict[int, int] = {}
# Лёгкий кэш последних ответов ИИ для кнопок «Проще / Короче / Переведи / PDF / Word»
_LAST_ANSWER_CACHE: dict[tuple[int, int], str] = {}
_CACHE_MAX_ITEMS = 300


def _cache_answer(chat_id: int, message_id: int, text: str) -> None:
    if not text:
        return
    if len(_LAST_ANSWER_CACHE) >= _CACHE_MAX_ITEMS:
        oldest_key = next(iter(_LAST_ANSWER_CACHE))
        _LAST_ANSWER_CACHE.pop(oldest_key, None)
    _LAST_ANSWER_CACHE[(chat_id, message_id)] = text


def _quick_actions_keyboard(lang: str) -> InlineKeyboardMarkup:
    if lang == "uz":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💡 Oddiyroq", callback_data="qa:simpler"),
                InlineKeyboardButton(text="📝 Qisqaroq", callback_data="qa:shorter"),
            ],
            [
                InlineKeyboardButton(text="🇷🇺 RU", callback_data="qa:to_ru"),
                InlineKeyboardButton(text="🇺🇿 UZ", callback_data="qa:to_uz"),
                InlineKeyboardButton(text="🇬🇧 EN", callback_data="qa:to_en"),
            ],
            [
                InlineKeyboardButton(text="📄 PDF", callback_data="qa:export_pdf"),
                InlineKeyboardButton(text="📝 Word", callback_data="qa:export_docx"),
            ],
        ])
    if lang == "en":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💡 Simpler", callback_data="qa:simpler"),
                InlineKeyboardButton(text="📝 Shorter", callback_data="qa:shorter"),
            ],
            [
                InlineKeyboardButton(text="🇷🇺 RU", callback_data="qa:to_ru"),
                InlineKeyboardButton(text="🇺🇿 UZ", callback_data="qa:to_uz"),
                InlineKeyboardButton(text="🇬🇧 EN", callback_data="qa:to_en"),
            ],
            [
                InlineKeyboardButton(text="📄 PDF", callback_data="qa:export_pdf"),
                InlineKeyboardButton(text="📝 Word", callback_data="qa:export_docx"),
            ],
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💡 Проще", callback_data="qa:simpler"),
            InlineKeyboardButton(text="📝 Короче", callback_data="qa:shorter"),
        ],
        [
            InlineKeyboardButton(text="🇺🇿 UZ", callback_data="qa:to_uz"),
            InlineKeyboardButton(text="🇷🇺 RU", callback_data="qa:to_ru"),
            InlineKeyboardButton(text="🇬🇧 EN", callback_data="qa:to_en"),
        ],
        [
            InlineKeyboardButton(text="📄 PDF", callback_data="qa:export_pdf"),
            InlineKeyboardButton(text="📝 Word", callback_data="qa:export_docx"),
        ],
    ])


def _mode_labels(lang: str) -> dict[str, str]:
    if lang == "uz":
        return {
            "general": "🤖 Universal",
            "tutor": "🎓 Repetitor",
            "business": "💼 Ish / Xatlar",
            "translator": "🌐 Tarjimon",
            "coding": "💻 Kod / IT",
        }
    if lang == "en":
        return {
            "general": "🤖 General",
            "tutor": "🎓 Tutor",
            "business": "💼 Business",
            "translator": "🌐 Translator",
            "coding": "💻 Code / IT",
        }
    return {
        "general": "🤖 Универсальный",
        "tutor": "🎓 Репетитор",
        "business": "💼 Деловой",
        "translator": "🌐 Переводчик",
        "coding": "💻 Код / IT",
    }


def _modes_keyboard(lang: str, current_mode: str) -> InlineKeyboardMarkup:
    labels = _mode_labels(lang)
    rows = []
    order = ["general", "tutor", "business", "translator", "coding"]
    for key in order:
        mark = "✅ " if key == current_mode else ""
        rows.append([InlineKeyboardButton(text=f"{mark}{labels[key]}", callback_data=f"mode:{key}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _main_reply_keyboard(lang: str) -> ReplyKeyboardMarkup:
    if lang == "uz":
        rows = [
            [KeyboardButton(text="✅ Savol hal"), KeyboardButton(text="🎭 Rejim")],
            [KeyboardButton(text="📊 Holat"), KeyboardButton(text="🎁 +5 bonus"), KeyboardButton(text="🧹 Yangi chat")],
            [KeyboardButton(text="💡 G‘oyalar"), KeyboardButton(text="🐞 Xatolik"), KeyboardButton(text="🌐 Til")],
        ]
    elif lang == "en":
        rows = [
            [KeyboardButton(text="✅ Question solved"), KeyboardButton(text="🎭 Mode")],
            [KeyboardButton(text="📊 Status"), KeyboardButton(text="🎁 +5 bonus"), KeyboardButton(text="🧹 New chat")],
            [KeyboardButton(text="💡 Ideas"), KeyboardButton(text="🐞 Report"), KeyboardButton(text="🌐 Language")],
        ]
    else:
        rows = [
            [KeyboardButton(text="✅ Вопрос решен"), KeyboardButton(text="🎭 Режим")],
            [KeyboardButton(text="📊 Статус"), KeyboardButton(text="🎁 +5 бонус"), KeyboardButton(text="🧹 Новый чат")],
            [KeyboardButton(text="💡 Идеи"), KeyboardButton(text="🐞 Сбой"), KeyboardButton(text="🌐 Язык")],
        ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def _build_docx_bytes(title: str, text: str) -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading(title, level=1)
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("### "):
            doc.add_heading(s[4:].strip(), level=3)
        elif s.startswith("## "):
            doc.add_heading(s[3:].strip(), level=2)
        elif s.startswith("# "):
            doc.add_heading(s[2:].strip(), level=1)
        elif s.startswith(("- ", "* ")):
            doc.add_paragraph(s[2:].replace("**", ""), style="List Bullet")
        else:
            doc.add_paragraph(s.replace("**", ""))
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _find_unicode_font() -> str | None:
    import os
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\Arial.ttf",
        r"C:\Windows\Fonts\DejaVuSans.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _build_pdf_bytes(title: str, text: str) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_margins(15, 15, 15)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    use_unicode = False
    font_path = _find_unicode_font()
    if font_path:
        try:
            pdf.add_font("UniFont", "", font_path)
            use_unicode = True
        except TypeError:
            try:
                pdf.add_font("UniFont", "", font_path, uni=True)
                use_unicode = True
            except Exception:
                use_unicode = False
        except Exception:
            use_unicode = False

    def _safe_str(s: str) -> str:
        s = (s or "").replace("\r", "")
        # Заменяем редкие типографские дефисы/пробелы, которых нет в Windows Arial
        s = (
            s.replace("\u2011", "-")
            .replace("\u2010", "-")
            .replace("\u2012", "-")
            .replace("\u2212", "-")
            .replace("\u00a0", " ")
            .replace("\u200b", "")
            .replace("\u2060", "")
        )
        if use_unicode:
            return s
        return s.encode("latin-1", "replace").decode("latin-1")

    font_name = "UniFont" if use_unicode else "Helvetica"
    pdf.set_font(font_name, size=14)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(pdf.epw, 9, _safe_str(title), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    pdf.set_font(font_name, size=11)
    clean_body = (text or "").replace("**", "").replace("`", "")
    for raw_line in clean_body.splitlines():
        line = _safe_str(raw_line)
        if not line.strip():
            pdf.ln(3)
        else:
            pdf.set_x(pdf.l_margin)
            try:
                pdf.multi_cell(pdf.epw, 6.5, line, new_x="LMARGIN", new_y="NEXT")
            except Exception:
                # Резерв: если встретился редкий символ/эмодзи, убираем непечатные символы и повторяем
                fallback_line = re.sub(r"[^\x20-\x7E\u0400-\u04FF\u2010-\u2027«»№\s]", "", line)
                pdf.set_x(pdf.l_margin)
                pdf.multi_cell(pdf.epw, 6.5, fallback_line or " ", new_x="LMARGIN", new_y="NEXT")

    out = pdf.output()
    if isinstance(out, str):
        return out.encode("latin-1")
    return bytes(out)


def _admin_keyboard(is_owner: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
            InlineKeyboardButton(text="💰 Доход", callback_data="adm:revenue"),
        ],
        [
            InlineKeyboardButton(text="👥 Пользователи", callback_data="adm:users"),
            InlineKeyboardButton(text="🛍 Покупатели", callback_data="adm:buyers"),
        ],
        [
            InlineKeyboardButton(text="💡 Идеи которые были вам отправлены", callback_data="adm:ideas"),
        ],
        [
            InlineKeyboardButton(
                text="➕ Увеличение запросов (юзеры/админы)",
                callback_data="adm:quota_menu",
            ),
        ],
        [
            InlineKeyboardButton(text="➕/➖ Админы (меню)", callback_data="adm:roles_menu"),
            InlineKeyboardButton(text="💬 Переписки", callback_data="adm:chats"),
        ],
        [
            InlineKeyboardButton(text="👮 Список админов", callback_data="adm:admins"),
            InlineKeyboardButton(text="🔄 Обновить кэш", callback_data="adm:reload"),
        ],
    ]
    if is_owner:
        rows.append([InlineKeyboardButton(text="♻️ Сброс статистики", callback_data="adm:reset")])
    rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="adm:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _md_to_telegram_html(raw: str) -> str:
    escaped = html.escape(raw, quote=False)
    # **жирный** -> <b>жирный</b>
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped, flags=re.DOTALL)
    # `inline code` -> <code>inline code</code>
    escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
    return escaped.strip()



def _detect_file_export_request(text: str) -> str | None:
    """Определяет прямую просьбу пользователя создать и отправить PDF или Word (.docx)."""
    t = (text or "").lower()
    verbs = (
        r"(сделай|создай|сформируй|сгенерируй|оформи|переведи|конвертируй|сохрани|выгрузи|подготовь|собрать|собери|упакуй|запиши|"
        r"make|create|generate|convert|export|save|prepare|"
        r"qilib\s+ber|tayyorla|yarat|o‘tkaz|otkaz|сакла|ярат|тайёрла)"
    )
    wants_pdf = bool(re.search(
        rf"{verbs}.{{0,35}}\b(pdf|пдф)\b"
        rf"|\b(pdf|пдф)\b.{{0,25}}{verbs}"
        r"|\b(pdf|пдф)\s*(файл|fayl|file|документ|hujjat)?\s*$"
        r"|в\s+(формате\s+)?(pdf|пдф)\b",
        t,
    ))
    if wants_pdf:
        return "pdf"
    wants_docx = bool(re.search(
        rf"{verbs}.{{0,35}}\b(word|docx|ворд)\b"
        rf"|\b(word|docx|ворд)\b.{{0,25}}{verbs}"
        r"|в\s+(формате\s+)?(word|docx|ворд)\b",
        t,
    ))
    if wants_docx:
        return "docx"
    return None


def _is_bare_file_request(text: str) -> bool:
    """True, если пользователь просто написал 'сделай мне pdf' без текста и без темы."""
    cleaned = re.sub(
        r"\b(пожалуйста|мне|нам|сделай|создай|сформируй|сгенерируй|подготовь|оформи|"
        r"переведи|конвертируй|в|из|этого|это|данный|файл|документ|формате|pdf|пдф|word|docx|ворд|"
        r"make|create|generate|a|me|please|file|document|into|from|this|"
        r"menga|iltimos|qilib|ber|tayyorla|yarat|fayl|hujjat)\b",
        "",
        (text or "").lower(),
    )
    cleaned = re.sub(r"[^a-zа-яёўқғҳ0-9]+", "", cleaned)
    return len(cleaned) < 5


async def _send_html_chunks(
    message: Message,
    raw_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    cache_full_text: str | None = None,
) -> None:
    max_len = 3800
    rest = (raw_text or "").strip()
    if not rest:
        return
    while len(rest) > max_len:
        cut = rest.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = rest.rfind(" ", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunk = rest[:cut].strip()
        try:
            await message.answer(_md_to_telegram_html(chunk), parse_mode="HTML")
        except TelegramBadRequest:
            await message.answer(chunk)
        rest = rest[cut:].lstrip()
    if rest:
        try:
            sent = await message.answer(_md_to_telegram_html(rest), parse_mode="HTML", reply_markup=reply_markup)
        except TelegramBadRequest:
            sent = await message.answer(rest, reply_markup=reply_markup)
        if sent and cache_full_text:
            _cache_answer(sent.chat.id, sent.message_id, cache_full_text)


async def _send_code_block(message: Message, lang_tag: str, code: str, lang: str = "ru") -> None:
    clean_code = code.strip()
    if not clean_code:
        return
    safe_lang = html.escape((lang_tag or "text").strip().lower(), quote=True)
    # Для короткого кода (<= 256 символов) Telegram разрешает отдельную inline-кнопку копирования
    reply_markup = None
    if len(clean_code) <= 256:
        try:
            reply_markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=_localized(lang, "📋 Копировать код", "📋 Kodni nusxalash", "📋 Copy code"), copy_text=CopyTextButton(text=clean_code))]
            ])
        except Exception:
            reply_markup = None

    # Для длинного кода Telegram сам рисует встроенную кнопку Copy в углу блока <pre><code>
    if len(clean_code) <= 3800:
        html_code = f'<pre><code class="language-{safe_lang}">{html.escape(clean_code, quote=False)}</code></pre>'
        try:
            await message.answer(html_code, parse_mode="HTML", reply_markup=reply_markup)
            return
        except TelegramBadRequest:
            pass

    # Резервная отправка частями, если код длиннее 3800 символов
    rest = clean_code
    while len(rest) > 3800:
        cut = rest.rfind("\n", 0, 3800)
        if cut < 1900:
            cut = 3800
        part = rest[:cut]
        try:
            await message.answer(
                f'<pre><code class="language-{safe_lang}">{html.escape(part, quote=False)}</code></pre>',
                parse_mode="HTML",
            )
        except TelegramBadRequest:
            await message.answer(part)
        rest = rest[cut:].lstrip("\n")
    if rest:
        try:
            await message.answer(
                f'<pre><code class="language-{safe_lang}">{html.escape(rest, quote=False)}</code></pre>',
                parse_mode="HTML",
            )
        except TelegramBadRequest:
            await message.answer(rest)


async def _send_long(
    message: Message,
    text: str,
    attach_quick_actions: bool = False,
    lang: str = "ru",
) -> None:
    content = (text or "—").strip()
    kb = _quick_actions_keyboard(lang) if attach_quick_actions else None
    pattern = re.compile(r"```([a-zA-Z0-9_+#-]*)\s*\n(.*?)```", re.DOTALL)
    matches = list(pattern.finditer(content))
    if not matches:
        await _send_html_chunks(message, content, reply_markup=kb, cache_full_text=content if kb else None)
        return

    # 1. Сначала отправляем ВСЕ блоки кода — каждый в отдельном блоке с кнопкой копирования
    for m in matches:
        await _send_code_block(message, m.group(1), m.group(2), lang=lang)

    # 2. Затем отправляем объяснение (весь текст вне блоков кода) с аккуратным форматированием
    explanation = pattern.sub("", content)
    explanation = re.sub(r"\n{3,}", "\n\n", explanation).strip()
    if explanation:
        await _send_html_chunks(message, explanation, reply_markup=kb, cache_full_text=content if kb else None)
    elif kb:
        sent = await message.answer("⚙️", reply_markup=kb)
        if sent:
            _cache_answer(sent.chat.id, sent.message_id, content)


def _extract_docx_bytes(data: bytes) -> str:
    validate_office_archive(data)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    texts = [el.text for el in root.iter() if el.tag.endswith("}t") and el.text]
    return " ".join(texts).strip()[:MAX_EXTRACTED_CHARS]


def _extract_xlsx_bytes(data: bytes) -> str:
    validate_office_archive(data)
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    try:
        ws = wb.active
        lines = []
        total_chars = 0
        # Bound sparse or hostile worksheet dimensions before iterating.
        for row in ws.iter_rows(max_row=min(ws.max_row or 300, 300), max_col=min(ws.max_column or 100, 100), values_only=True):
            line = " | ".join("" if v is None else str(v)[:2_000] for v in row)
            lines.append(line[:MAX_EXTRACTED_CHARS - total_chars])
            total_chars += len(line) + 1
            if total_chars >= MAX_EXTRACTED_CHARS:
                break
        return "\n".join(lines)[:MAX_EXTRACTED_CHARS]
    finally:
        wb.close()


def _extract_pdf_bytes(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    parts = []
    remaining = MAX_EXTRACTED_CHARS
    for page in reader.pages[:25]:
        text = (page.extract_text() or "")[:remaining]
        parts.append(text)
        remaining -= len(text)
        if remaining <= 0:
            break
    return "\n\n".join(parts).strip()[:MAX_EXTRACTED_CHARS]


async def _save_history_after_delivery(user_id: int, prompt: str, answer: str, agent_key: str | None) -> None:
    # If memory persistence fails, retain the actual delivered answer and avoid
    # sending an erroneous duplicate error message or refunding a delivered result.
    try:
        await add_chat_message(user_id, "user", prompt, agent_key)
        await add_chat_message(user_id, "assistant", answer, agent_key)
    except Exception as exc:
        logger.warning("History save failed (type=%s)", type(exc).__name__)


# =====================================================================
# Мгновенные бесплатные ответы (0 токенов Gemini, не тратят лимит 24ч)
# =====================================================================
_LAST_INSTANT_REPLY: dict[tuple[int, str, str], int] = {}

INSTANT_PATTERNS: list[tuple[str, str, set[str]]] = [
    # (category, forced_lang_or_empty, phrases)
    ("greeting", "ru", {
        "привет", "приветик", "здарова", "здорово", "здравствуй", "здравствуйте",
        "хай", "хей", "ку", "прив", "доброе утро", "добрый день", "добрый вечер",
    }),
    ("greeting", "uz", {
        "salom", "assalom", "assalomu alaykum", "salom alaykum", "xayrli tong",
        "xayrli kun", "xayrli kech", "салом", "ассалому алайкум", "ассалом",
        "хайрли тонг", "хайрли кун", "хайрли кеч", "салам", "salam",
    }),
    ("greeting", "en", {
        "hello", "hi", "hey", "yo", "good morning", "good afternoon", "good evening",
        "greetings", "hiya", "sup",
    }),
    ("how_are_you", "ru", {
        "как дела", "как ты", "как сам", "как оно", "что нового", "как жизнь",
        "как поживаешь", "как поживаете", "как настроение", "как дела у тебя",
        "ты как", "что как",
    }),
    ("how_are_you", "uz", {
        "qalaysiz", "qalaysan", "ishlar qanday", "ahvolingiz qanday", "ahvoling qanday",
        "qandaysiz", "qandaysan", "nima gap", "nima yangilik", "tinchmisiz",
        "калайсиз", "калайсан", "ишлар кандай", "ахволингиз кандай", "нима гап",
    }),
    ("how_are_you", "en", {
        "how are you", "how are u", "hows it going", "how is it going",
        "whats up", "what is up", "how do you do", "you good", "how r u",
        "how have you been",
    }),
    ("thanks", "ru", {
        "спасибо", "спасибо большое", "большое спасибо", "благодарю", "спс",
        "сяп", "мерси", "огромное спасибо", "от души", "спасибо тебе",
    }),
    ("thanks", "uz", {
        "rahmat", "katta rahmat", "raxmat", "katta raxmat", "tashakkur",
        "rahmat sizga", "kattakon rahmat", "рахмат", "катта рахмат", "раҳмат",
        "ташаккур",
    }),
    ("thanks", "en", {
        "thank you", "thanks", "thx", "ty", "thank u", "thanks a lot",
        "thank you so much", "appreciate it", "much appreciated",
    }),
    ("bye", "ru", {
        "пока", "до свидания", "до встречи", "всего доброго", "спокойной ночи",
        "увидимся", "бывай", "бай", "покеда", "хорошего дня",
    }),
    ("bye", "uz", {
        "xayr", "hayr", "korishguncha", "ko'rishguncha", "xayrli tun",
        "sog boling", "sog' bo'ling", "omon boling", "хайр", "кўришгунча",
        "хайрли тун", "соғ бўлинг",
    }),
    ("bye", "en", {
        "bye", "goodbye", "bye bye", "see you", "see ya", "good night",
        "take care", "later", "cya", "have a good day",
    }),
    ("who_are_you", "ru", {
        "кто ты", "что ты", "что ты умеешь", "чем можешь помочь", "чем поможешь",
        "расскажи о себе", "ты кто", "что умеешь",
    }),
    ("who_are_you", "uz", {
        "kimsan", "kimsiz", "nima qila olasan", "nima qila olasiz",
        "ozing haqingda", "o'zing haqingda", "sen kimsan", "siz kimsiz",
    }),
    ("who_are_you", "en", {
        "who are you", "what are you", "what can you do", "help me",
        "tell me about yourself", "who r u",
    }),
    ("ok_ack", "ru", {
        "ок", "окей", "хорошо", "ладно", "понял", "поняла", "понятно",
        "ясно", "да", "ага", "угу", "ало", "алло", "отлично", "супер", "круто",
    }),
    ("ok_ack", "uz", {
        "ok", "okay", "yaxshi", "hop", "xo'p", "xop", "tushundim", "tushunarli",
        "ha", "aha", "mayli", "zo'r", "zor", "alo", "алло", "яхши", "хўп", "тушундим",
    }),
    ("ok_ack", "en", {
        "ok", "okay", "alright", "got it", "understood", "cool", "great",
        "awesome", "nice", "yes", "yeah", "yep", "sure", "fine",
    }),
    ("mood_good", "ru", {
        "нормально", "норм", "нормас", "всё норм", "все норм", "всё нормально",
        "все нормально", "всё хорошо", "все хорошо", "всё отлично", "все отлично",
        "всё супер", "все супер", "неплохо", "потихоньку", "пойдет", "пойдёт",
        "сойдет", "сойдёт", "так себе", "бывало и лучше", "жить можно", "замечательно",
        "прекрасно", "шикарно", "великолепно", "у меня всё хорошо", "у меня все хорошо",
        "у меня нормально", "у меня отлично",
    }),
    ("mood_good", "uz", {
        "norm", "normal", "normalno", "hammasi yaxshi", "hammasi zor", "hammasi zo'r",
        "hammasi joyida", "yaxshiman", "zo'rman", "zorman", "tinch", "tinchlik",
        "yomon emas", "binoyidek", "o'rtacha", "ortacha", "shukr", "xudoga shukr",
        "яхшиман", "хаммаси яхши", "хаммаси жойида", "ёмон эмас", "шукр", "тинчлик",
        "нормално", "нормально",
    }),
    ("mood_good", "en", {
        "normal", "not bad", "all good", "im good", "i am good", "im fine",
        "i am fine", "doing good", "doing well", "doing great", "pretty good",
        "so so", "could be better", "going well", "everything is good",
    }),
]

INSTANT_REPLIES: dict[str, dict[str, list[str]]] = {
    "greeting": {
        "ru": [
            "Привет! Чем помочь сегодня?",
            "Привет! Пишите задачу или вопрос — разберёмся.",
            "Здравствуйте! Рад помочь с учёбой и кодом.",
            "Привет! Что будем решать?",
            "Привет! Готов к любым вопросам по математике, физике, коду и другим предметам.",
            "Здравствуй! Присылай текст, фото или файл задания.",
            "Привет-привет! С чего начнём?",
            "Добро пожаловать! Какой вопрос на повестке?",
            "Привет! Напиши задачу — объясню коротко или подробно.",
            "Хей! Я на связи, слушаю тебя.",
            "Привет! Задавай свой вопрос, помогу за секунды.",
        ],
        "uz": [
            "Salom! Bugun qanday yordam bera olaman?",
            "Salom! Savolingizni yoki masalangizni yozing.",
            "Assalomu alaykum! O‘qish va kod bo‘yicha yordamga tayyorman.",
            "Salom! Nima yechamiz bugun?",
            "Assalomu alaykum! Xush kelibsiz, savolingizni bering.",
            "Salom! Rasm, fayl yoki matn yuborishingiz mumkin.",
            "Salom-salom! Nimadan boshlaymiz?",
            "Salom! Matematika, fizika, C++ — istalgan mavzuda yozing.",
            "Assalomu alaykum! Qaysi fandan yordam kerak?",
            "Salom! Men shu yerdaman, bemalol yozing.",
            "Salom! Savolingizni kutmoqdaman.",
        ],
        "en": [
            "Hi! How can I help you today?",
            "Hello! Send me a question, task, or code snippet.",
            "Hey! Ready to help with studies or programming.",
            "Hi there! What are we solving today?",
            "Hello! Feel free to send text, a photo, or a file.",
            "Hey! What subject or problem is on your mind?",
            "Hi! Good to see you — ask away.",
            "Hello! I'm here and ready whenever you are.",
            "Hey there! Need help with math, physics, or coding?",
            "Hi! Drop your question and let's figure it out.",
            "Hello! Let's get started — what do you need?",
        ],
    },
    "how_are_you": {
        "ru": [
            "Хорошо, спасибо! А у вас как?",
            "Отлично, готов решать задачи! Как сам?",
            "Всё супер, работаю на полную! Как твои дела?",
            "Прекрасно, спасибо, что спросил! Чем займёмся?",
            "Бодро и без лагов! Как проходит день?",
            "Замечательно! У тебя всё хорошо?",
            "Нормально, сижу и жду интересную задачку. Как у тебя?",
            "Лучше не бывает! Что сегодня изучаем?",
            "Отличное настроение! Как дела с учёбой?",
            "Всё отлично, спасибо! Расскажи, как сам.",
            "На все сто! Готов помочь, как твои дела?",
        ],
        "uz": [
            "Yaxshi, rahmat! O‘zingiz qalaysiz?",
            "A’lo, masala yechishga tayyorman! Sizda qanday?",
            "Hammasi zo‘r! Ishlaringiz qanday ketyapti?",
            "Rahmat, yaxshi! Kuningiz qanday o‘tyapti?",
            "Zo‘r, rahmat! O‘qishlaringiz yaxshimi?",
            "Ajoyib! Sizga qanday yordam bera olaman?",
            "Yaxshi, qiziq savol kutib o‘tiribman. O‘zingizda nima gap?",
            "Hammasi joyida, rahmat! Bugun nima o‘rganamiz?",
            "Juda yaxshi! Kayfiyatlaringiz qanday?",
            "Tinch va a’lo! Siz qalaysiz?",
            "Hammasi a’lo darajada! Nima yordam kerak?",
        ],
        "en": [
            "Doing great, thanks! How about you?",
            "All good and ready to help! How are you doing?",
            "Pretty awesome! How is your day going?",
            "Great, thanks for asking! What are you working on?",
            "Feeling sharp and ready for any problem! How are you?",
            "Everything's running smoothly! How are things on your end?",
            "Good! Waiting for a fun question. How about yourself?",
            "Wonderful, thank you! What can we tackle today?",
            "Can't complain! How are your studies going?",
            "I'm doing well! Tell me how you're doing.",
            "100% ready! How's your mood today?",
        ],
    },
    "thanks": {
        "ru": [
            "Пожалуйста! Обращайся ещё.",
            "Всегда рад помочь!",
            "Не за что! Если будут ещё вопросы — пиши.",
            "Рад, что пригодилось! Удачи!",
            "На здоровье! Всегда на связи.",
            "Без проблем! Обращайся в любое время.",
            "Пожалуйста! Успехов в учёбе!",
            "Очень рад помочь! Что-нибудь ещё?",
            "Пожалуйста! Если нужно разобрать подробнее — дай знать.",
            "Всегда к твоим услугам!",
            "Пожалуйста! Заглядывай ещё.",
        ],
        "uz": [
            "Arzimaydi! Yana murojaat qiling.",
            "Doimo yordam berishdan xursandman!",
            "Salomat bo‘ling! Yana savol bo‘lsa yozing.",
            "Foydasi tekkanidan xursandman! Omad!",
            "Hechqisi yo‘q! Istalgan vaqtda yozing.",
            "Arzimaydi! O‘qishlaringizga omad!",
            "Yordam bera olganimdan mamnunman!",
            "Doim tayyorman! Yana kerak bo‘lsa ayting.",
            "Arzimaydi! Yana qanday savol bor?",
            "Sog‘ bo‘ling! Xizmatingizga tayyorman.",
            "Bajonidil! Yana keling.",
        ],
        "en": [
            "You're welcome! Anytime.",
            "Happy to help! Reach out whenever you need.",
            "No problem at all! Good luck!",
            "Glad that helped! Let me know if you have more questions.",
            "My pleasure! Always here to help.",
            "Anytime! Wishing you great results.",
            "You're very welcome! Anything else I can do?",
            "No worries at all! Keep up the great work.",
            "Glad I could assist! Come back anytime.",
            "You got it! Happy studying.",
            "Always a pleasure!",
        ],
    },
    "bye": {
        "ru": [
            "Пока! Удачи и до встречи!",
            "До скорого! Возвращайся, если появятся вопросы.",
            "Всего доброго! Хорошего дня!",
            "Пока-пока! Успехов во всём!",
            "До встречи! Буду рад помочь снова.",
            "Счастливо! Отдыхай и возвращайся.",
            "Пока! Хорошего настроения!",
            "До связи! Не стесняйся писать в любое время.",
            "Всего наилучшего! Увидимся!",
            "Удачи! До следующего вопроса.",
            "Пока! Пусть всё получится.",
        ],
        "uz": [
            "Xayr! Omad va ko‘rishguncha!",
            "Ko‘rishguncha! Savol bo‘lsa yana yozing.",
            "Sog‘ bo‘ling! Kuningiz yaxshi o‘tsin!",
            "Xayr! O‘qishlaringizga omad!",
            "Salomat bo‘ling! Yana kutaman.",
            "Yaxshi dam oling! Tez orada ko‘rishamiz.",
            "Xayr! Kayfiyatingiz doim a’lo bo‘lsin!",
            "Omon bo‘ling! Istalgan vaqtda yozing.",
            "Xayr! Barcha ishlaringiz baroridan kelsin!",
            "Ko‘rishguncha! Omad yor bo‘lsin!",
            "Sog‘-salomat bo‘ling!",
        ],
        "en": [
            "Bye! Take care and see you soon!",
            "Goodbye! Come back anytime you have questions.",
            "See you later! Wishing you a great day!",
            "Bye-bye! Best of luck with everything!",
            "Catch you later! Happy to help again soon.",
            "Take care! Have an awesome one!",
            "Goodbye! Keep doing great!",
            "See ya! Feel free to drop by anytime.",
            "All the best! Until next time!",
            "Good luck! Talk to you soon.",
            "Bye! Rest well!",
        ],
    },
    "who_are_you": {
        "ru": [
            "Я твой учебный AI-помощник: решаю задачи, проверяю код (C++, Python и др.), читаю фото и файлы.",
            "Я AI AssistantUz — помогаю с математикой, физикой, экономикой, программированием и тестами.",
            "Я умный бот для учёбы: могу объяснить тему коротко, подробно или сразу дать готовый код.",
            "Меня зовут AI AssistantUz. Скидывай задачу текстом, фото или PDF — разберёмся!",
            "Я бот-помощник по учёбе и коду. Работаю на русском, узбекском и английском.",
            "Я твой карманный репетитор по точным наукам и программированию.",
            "Я AI-ассистент: умею писать и проверять код, решать уравнения и делать планы презентаций.",
            "Помощник по учёбе: от школьных тестов до задач по C++ и экономике.",
            "Я бот, который помогает учиться быстрее. Попробуй задать любую задачу!",
            "AI AssistantUz на связи — спрашивай по любому предмету.",
        ],
        "uz": [
            "Men AI AssistantUz — o‘quv yordamchisiman: masala yechaman, kod yozaman va rasm/fayl o‘qiyman.",
            "Men matematika, fizika, iqtisodiyot, dasturlash va testlarda yordam beruvchi AI-botman.",
            "Savolingizni matn, rasm yoki fayl ko‘rinishida yuboring — tushuntirib beraman!",
            "Men o‘zbek, rus va ingliz tillarida ishlaydigan aqlli o‘quv yordamchisiman.",
            "Kod (C++, Python, SQL), tenglamalar va taqdimot rejalari — hammasi qo‘limdan keladi.",
            "Men sizning o‘qish va dasturlash bo‘yicha shaxsiy yordamchingizman.",
            "Testlardan tortib murakkab masalalargacha yordam beraman.",
            "Istalgan fandan savol bering — qisqa yoki to‘liq tushuntirib beraman.",
            "AI AssistantUz — tez va qulay o‘rganish uchun yordamchi.",
            "Men doim yoningizdaman — savol yozing!",
        ],
        "en": [
            "I'm AI AssistantUz — your study helper for math, physics, coding, photos, and files.",
            "I'm an educational AI bot that solves tasks, explains concepts, and writes code.",
            "Send me a question, photo, or PDF — I can give a quick answer or a full step-by-step solution.",
            "I help with math, physics, economics, C++, Python, SQL, tests, and more.",
            "I'm your study companion working in Russian, Uzbek, and English.",
            "Think of me as a pocket tutor for science, languages, and programming.",
            "I can write and explain code, solve equations, and outline presentations.",
            "Ask me anything about school or university subjects — I'm here to help.",
            "I'm AI AssistantUz, built to make studying faster and clearer.",
            "Just drop a problem and let's solve it together!",
        ],
    },
    "ok_ack": {
        "ru": [
            "Договорились! Если что — я здесь.",
            "Отлично! Какой следующий вопрос?",
            "Хорошо, жду следующую задачу!",
            "Супер! Продолжаем, когда будешь готов.",
            "Понял! Пиши, если понадобится помощь.",
            "Замечательно! Что дальше?",
            "Окей! Всегда на связи.",
            "Класс! Если нужно разобрать ещё что-то — скидывай.",
            "Принято! Я рядом.",
            "Отлично, двигаемся дальше!",
            "Хорошо! Обращайся в любой момент.",
        ],
        "uz": [
            "Kelishdik! Kerak bo‘lsa shu yerdaman.",
            "Ajoyib! Keyingi savolingiz qanday?",
            "Yaxshi, keyingi masalani kutmoqdaman!",
            "Zo‘r! Tayyor bo‘lganda yozing.",
            "Tushundim! Yordam kerak bo‘lsa murojaat qiling.",
            "Yaxshi! Endi nima qilamiz?",
            "Xo‘p! Doim aloqadaman.",
            "A’lo! Yana biror narsa kerak bo‘lsa yuboring.",
            "Qabul qilindi! Men shu yerdaman.",
            "Yaxshi, davom etamiz!",
            "Xo‘p bo‘ladi! Istalgan vaqtda yozing.",
        ],
        "en": [
            "Sounds good! I'm right here if you need me.",
            "Great! What's the next question?",
            "Got it! Ready whenever you are.",
            "Awesome! Let me know what's next.",
            "Alright! Just send your next task.",
            "Cool! Always here to help.",
            "Perfect! Moving on whenever you want.",
            "Nice! Feel free to ask anything else.",
            "Noted! I'm standing by.",
            "Great, let's keep going!",
            "Okay! Drop a message anytime.",
        ],
    },
    "mood_good": {
        "ru": [
            "Рад слышать! Чем сегодня займёмся?",
            "Отлично, что всё в порядке! Есть какая-нибудь задачка?",
            "Хорошо! Я на связи — пиши, если нужно что-то решить или разобрать.",
            "Нормально — это уже здорово! Нужна помощь с учёбой или кодом?",
            "Супер! Если появится вопрос — просто скидывай сюда.",
            "Приятно слышать! Может, разберём интересную задачу?",
            "Так держать! Чем могу быть полезен прямо сейчас?",
            "Классно! Настроение рабочее? Пиши, что нужно сделать.",
            "Рад, что у тебя всё хорошо! Я готов помочь в любую секунду.",
            "Понял тебя! Когда будешь готов — задавай вопрос или присылай фото.",
            "Отличный настрой! С какого предмета начнём?",
        ],
        "uz": [
            "Buni eshitishdan xursandman! Bugun nima qilamiz?",
            "Hammasi joyida bo‘lgani yaxshi! Qanday savol yoki masala bor?",
            "Ajoyib! Yordam kerak bo‘lsa bemalol yozing.",
            "Yaxshi kayfiyat! O‘qish yoki kod bo‘yicha yordam kerakmi?",
            "Zo‘r! Qiziq biror masala yechamizmi?",
            "Shunday davom eting! Hozir qanday yordam bera olaman?",
            "Xursandman! Matn, rasm yoki fayl yuborishingiz mumkin.",
            "A’lo! Tayyor bo‘lganda savolingizni bering.",
            "Tinch va yaxshi bo‘lsa juda zo‘r! Qaysi fandan boshlaymiz?",
            "Qabul qilindi! Men shu yerdaman, istagan vaqtda yozing.",
            "Ajoyib kayfiyat! Nimani ko‘rib chiqamiz?",
        ],
        "en": [
            "Glad to hear that! What are we working on today?",
            "Good to know everything's okay! Got any task to solve?",
            "Nice! I'm right here whenever you need help.",
            "Sounds good! Need a hand with studying or coding?",
            "Awesome! Feel free to drop a question or photo anytime.",
            "Happy to hear you're doing well! Want to tackle a problem?",
            "Keep it up! How can I help you right now?",
            "Great! Ready when you are — just send your question.",
            "Solid! Let me know what subject we should start with.",
            "Got it! I'm standing by whenever you need assistance.",
            "Nice vibe! What can I do for you today?",
        ],
    },
}


def get_instant_reply_info(telegram_id: int, raw_text: str, default_lang: str) -> tuple[str, str, str] | None:
    if not raw_text or is_contextual_reply(raw_text):
        return None
    # Не перехватываем сообщения с числами, формулами или длинные вопросы
    if len(raw_text) > 40 or any(ch in raw_text for ch in "0123456789=+*/^<>"):
        return None
    normalized = normalize_russian_translit(raw_text, default_lang)
    cleaned = re.sub(r"[^a-zа-яёўқғҳ'‘’\s]", " ", normalized.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned.split()) > 4:
        return None

    matched_cat = None
    matched_lang = None
    for cat, lang_code, phrases in INSTANT_PATTERNS:
        if cleaned in phrases:
            matched_cat = cat
            matched_lang = lang_code
            break

    if not matched_cat:
        return None

    use_lang = resolve_language(raw_text, default_lang)
    options = INSTANT_REPLIES.get(matched_cat, {}).get(use_lang) or INSTANT_REPLIES[matched_cat]["ru"]
    state_key = (telegram_id, matched_cat, use_lang)
    last_idx = _LAST_INSTANT_REPLY.get(state_key, -1)

    indices = [i for i in range(len(options)) if i != last_idx] or [0]
    pick = random.choice(indices)
    _LAST_INSTANT_REPLY[state_key] = pick
    return options[pick], matched_cat, use_lang


def get_instant_reply(telegram_id: int, raw_text: str, default_lang: str) -> str | None:
    info = get_instant_reply_info(telegram_id, raw_text, default_lang)
    return info[0] if info else None


async def _notify_referral_awarded(bot: Bot, message: Message, lang: str, res: dict[str, Any]) -> None:
    if not res.get("awarded"):
        return
    bonus = int(res.get("bonus_each") or 5)
    user_txt = {
        "ru": f"🎁 Вы перешли по приглашению! Вам начислено <b>+{bonus}</b> бонусных запросов.",
        "uz": f"🎁 Taklif havolasi orqali kirdingiz! Sizga <b>+{bonus}</b> bonus so‘rov qo‘shildi.",
        "en": f"🎁 You joined via an invite link! You received <b>+{bonus}</b> bonus requests.",
    }.get(lang, f"🎁 Вам начислено +{bonus} бонусных запросов.")
    await message.answer(user_txt, parse_mode="HTML")
    ref_id = res.get("referrer_id")
    if ref_id:
        try:
            await bot.send_message(
                ref_id,
                f"🎉 По вашей ссылке присоединился новый пользователь! Вам начислено <b>+{bonus}</b> бонусных запросов.",
                parse_mode="HTML",
            )
        except Exception:
            pass



def _short_welcome_text(lang: str, name: str) -> str:
    n = f", {name}" if name else ""
    if lang == "uz":
        return (
            "✅ Til: <b>O‘zbekcha</b>\n\n"
            f"Salom{n}! Men <b>AI AssistantUz</b>.\n"
            "Savollarga javob beraman, masalalar yechaman, kod yozaman, rasm/PDF/Word/Excel "
            "va ovozli xabarlarni o‘qiyman, tayyor PDF/Word fayl yasayman.\n\n"
            "Savolingizni yozing 👇"
        )
    if lang == "en":
        return (
            "✅ Language: <b>English</b>\n\n"
            f"Hi{n}! I'm <b>AI AssistantUz</b>.\n"
            "I answer questions, solve problems, write code, read photos/PDF/Word/Excel "
            "and voice messages, and create ready PDF/Word files.\n\n"
            "Just send your question 👇"
        )
    return (
        "✅ Язык: <b>Русский</b>\n\n"
        f"Привет{n}! Я <b>AI AssistantUz</b>.\n"
        "Отвечаю на вопросы, решаю задачи, пишу код, читаю фото/PDF/Word/Excel "
        "и голосовые, а также создаю готовые PDF/Word файлы.\n\n"
        "Просто напишите вопрос 👇"
    )


async def _sync_user_menu_commands(bot: Bot, chat_id: int, lang: str) -> None:
    """Меняет подписи синей кнопки Menu персонально для пользователя под выбранный язык."""
    if lang == "uz":
        cmds = [
            BotCommand(command="new", description="🧹 Yangi chat"),
            BotCommand(command="mode", description="🎭 AI rejimlar"),
            BotCommand(command="ref", description="🎁 +5 bonus so‘rov"),
            BotCommand(command="solved", description="✅ Savol hal"),
            BotCommand(command="status", description="📊 Holat va tarif"),
            BotCommand(command="ideas", description="💡 G‘oyalar"),
            BotCommand(command="report", description="🐞 Xatolik haqida"),
            BotCommand(command="coms", description="📜 Barcha buyruqlar"),
            BotCommand(command="language", description="🌐 Tilni o‘zgartirish"),
            BotCommand(command="start", description="🔄 Qayta boshlash"),
        ]
    elif lang == "en":
        cmds = [
            BotCommand(command="new", description="🧹 New chat"),
            BotCommand(command="mode", description="🎭 AI modes"),
            BotCommand(command="ref", description="🎁 +5 bonus requests"),
            BotCommand(command="solved", description="✅ Question solved"),
            BotCommand(command="status", description="📊 Status & plan"),
            BotCommand(command="ideas", description="💡 Ideas"),
            BotCommand(command="report", description="🐞 Report an issue"),
            BotCommand(command="coms", description="📜 All commands"),
            BotCommand(command="language", description="🌐 Change language"),
            BotCommand(command="start", description="🔄 Start over"),
        ]
    else:
        cmds = [
            BotCommand(command="new", description="🧹 Новый чат"),
            BotCommand(command="mode", description="🎭 Режимы ИИ"),
            BotCommand(command="ref", description="🎁 +5 бонусных запросов"),
            BotCommand(command="solved", description="✅ Вопрос решен"),
            BotCommand(command="status", description="📊 Статус и тариф"),
            BotCommand(command="ideas", description="💡 Идеи"),
            BotCommand(command="report", description="🐞 Сообщить о сбое"),
            BotCommand(command="coms", description="📜 Все команды"),
            BotCommand(command="language", description="🌐 Сменить язык"),
            BotCommand(command="start", description="🔄 Начать заново"),
        ]
    try:
        await bot.set_my_commands(cmds, scope=BotCommandScopeChat(chat_id=chat_id))
    except Exception:
        pass


@router.message(Command("start"))
async def cmd_start(message: Message, bot: Bot) -> None:
    u = message.from_user
    if not u:
        return
    # Разбираем реферальную ссылку: /start ref_123456789
    ref_id: int | None = None
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip().startswith("ref_"):
        raw_ref = parts[1].strip()[4:]
        if raw_ref.isdigit() and int(raw_ref) != u.id:
            ref_id = int(raw_ref)

    await upsert_user(u.id, message.chat.id, u.first_name or "", u.username or "", count_message=False)
    await log_event("message", telegram_id=u.id, meta={"cmd": "/start", "ref": ref_id})
    if ref_id:
        _PENDING_REFERRALS[u.id] = ref_id
    # На /start всегда сначала только выбор языка — короткое описание и меню приходят ПОСЛЕ выбора
    await message.answer(
        "🌐 Choose your language / Выберите язык / Tilni tanlang:",
        reply_markup=_language_keyboard(),
    )


@router.message(Command("language"))
async def cmd_language(message: Message) -> None:
    await message.answer(
        "🌐 Choose your language / Выберите язык / Tilni tanlang:",
        reply_markup=_language_keyboard(),
    )


@router.callback_query(F.data.startswith("lang:"))
async def cb_language(callback: CallbackQuery, bot: Bot) -> None:
    lang = (callback.data or "").split(":", 1)[1]
    if lang not in ("ru", "en", "uz") or not callback.from_user or not callback.message:
        await callback.answer()
        return
    await upsert_user(
        callback.from_user.id,
        callback.message.chat.id,
        callback.from_user.first_name or "",
        callback.from_user.username or "",
        set_language=lang,
        count_message=False,
    )
    await log_event("callback", telegram_id=callback.from_user.id, meta={"cb": f"lang:{lang}"})
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await _sync_user_menu_commands(bot, callback.message.chat.id, lang)
    short_welcome = _short_welcome_text(lang, callback.from_user.first_name or "")
    await callback.message.answer(
        short_welcome,
        parse_mode="HTML",
        reply_markup=_main_reply_keyboard(lang),
    )
    pending_ref = _PENDING_REFERRALS.pop(callback.from_user.id, None)
    if pending_ref:
        res = await apply_referral(callback.from_user.id, pending_ref, bonus_each=5)
        await _notify_referral_awarded(bot, callback.message, lang, res)


def _plans_keyboard(lang: str) -> InlineKeyboardMarkup:
    label = {"ru": "💎 Тарифы", "uz": "💎 Tariflar", "en": "💎 Plans"}.get(lang, "💎 Тарифы")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data="plan:info")]
    ])


def _quota_limit_text(lang: str, daily_limit: int) -> str:
    if daily_quota_enabled():
        return {
            "ru": f"⏳ Дневной лимит ({daily_limit} баллов) исчерпан. Сброс в 00:00 по Ташкенту. Статус: /status",
            "uz": f"⏳ Kunlik limit ({daily_limit} ball) tugadi. Toshkent vaqti bilan 00:00 da yangilanadi. /status",
            "en": f"⏳ Daily limit ({daily_limit} units) reached. Resets at midnight Tashkent time. /status",
        }.get(lang, "⏳ Daily quota reached. /status")
    return {
        "ru": f"⏳ Ваш лимит на 24 часа ({daily_limit} запросов) исчерпан. Статус: /status",
        "uz": f"⏳ 24 soatlik limitingiz ({daily_limit} ta so‘rov) tugadi. /status",
        "en": f"⏳ Your 24h limit ({daily_limit} requests) is reached. /status",
    }.get(lang, "⏳ Request quota reached. /status")


def _format_status_message(q: dict[str, Any], lang: str) -> str:
    if q.get("window") == "tashkent_day":
        plan = html.escape(str(q["plan"]).upper())
        used = q["used_24h"]
        limit = q["daily_limit"]
        remaining = q["remaining_24h"]
        bonus = q["bonus_requests"]
        unlimited = q["is_unlimited"]
        expiry = html.escape(str(q.get("plan_expires_at") or "")[:10])
        if lang == "uz":
            title, exp = "📊 <b>Sizning holatingiz</b>", f"\n📅 Amal qilish muddati: {expiry}" if expiry else ""
            used_line = f"📈 Bugun: {used} / {'cheksiz' if unlimited else limit} ball"
            remaining_line = f"⏳ Qoldi: {'cheksiz' if unlimited else remaining} ball"
            footer = f"🎁 Bonus: {bonus} ball\n🕛 Har kuni 00:00 da (Toshkent) yangilanadi."
        elif lang == "en":
            title, exp = "📊 <b>Your status</b>", f"\n📅 Valid until: {expiry}" if expiry else ""
            used_line = f"📈 Today: {used} / {'unlimited' if unlimited else limit} units"
            remaining_line = f"⏳ Remaining: {'unlimited' if unlimited else remaining} units"
            footer = f"🎁 Bonus: {bonus} units\n🕛 Resets at midnight (Tashkent)."
        else:
            title, exp = "📊 <b>Ваш статус</b>", f"\n📅 Активен до: {expiry}" if expiry else ""
            used_line = f"📈 Сегодня: {used} / {'безлимит' if unlimited else limit} баллов"
            remaining_line = f"⏳ Осталось: {'безлимит' if unlimited else remaining} баллов"
            footer = f"🎁 Бонус: {bonus} баллов\n🕛 Сброс каждый день в 00:00 (Ташкент)."
        return f"{title}\n\n⭐ <b>{plan}</b>{exp}\n{used_line}\n{remaining_line}\n{footer}"
    plan_names = {
        "free": "Free (Бесплатный)",
        "student": "Student",
        "pro": "Pro",
    }
    plan_title = plan_names.get(q["plan"], q["plan"].upper())
    expires = ""
    if q.get("plan_expires_at"):
        expires_date = str(q["plan_expires_at"])[:10]
        expires = {
            "ru": f"\n📅 Активен до: <b>{expires_date}</b>",
            "uz": f"\n📅 Amal qilish muddati: <b>{expires_date}</b>",
            "en": f"\n📅 Valid until: <b>{expires_date}</b>",
        }.get(lang, f"\n📅 Активен до: <b>{expires_date}</b>")

    if q["is_unlimited"]:
        if lang == "uz":
            return (
                f"📊 <b>Sizning holatingiz</b>\n\n"
                f"⭐ Tarif: <b>{plan_title} (OWNER — cheksiz)</b>\n"
                f"💬 Oxirgi 24 soatda: <b>{q['used_24h']}</b> so‘rov\n"
                f"♾ Qolgan limit: <b>Cheksiz</b>"
            )
        if lang == "en":
            return (
                f"📊 <b>Your status</b>\n\n"
                f"⭐ Plan: <b>{plan_title} (OWNER — unlimited)</b>\n"
                f"💬 Used in last 24h: <b>{q['used_24h']}</b> requests\n"
                f"♾ Remaining: <b>Unlimited</b>"
            )
        return (
            f"📊 <b>Ваш статус</b>\n\n"
            f"⭐ Тариф: <b>{plan_title} (OWNER — безлимит)</b>\n"
            f"💬 За последние 24 часа: <b>{q['used_24h']}</b> запросов\n"
            f"♾ Осталось: <b>Безлимит</b>"
        )

    bonus_line = ""
    if q["bonus_requests"] > 0:
        bonus_line = {
            "ru": f"\n🎁 Бонусные запросы: <b>{q['bonus_requests']}</b>",
            "uz": f"\n🎁 Bonus so‘rovlar: <b>{q['bonus_requests']}</b>",
            "en": f"\n🎁 Bonus requests: <b>{q['bonus_requests']}</b>",
        }.get(lang, f"\n🎁 Бонусные запросы: <b>{q['bonus_requests']}</b>")

    if lang == "uz":
        return (
            f"📊 <b>Sizning holatingiz</b>\n\n"
            f"⭐ Tarif: <b>{plan_title}</b>{expires}\n"
            f"📈 Oxirgi 24 soatda ishlatildi: <b>{q['used_24h']} / {q['daily_limit']}</b>\n"
            f"⏳ Qolgan limit (24 soat): <b>{q['remaining_24h']}</b>{bonus_line}"
        )
    if lang == "en":
        return (
            f"📊 <b>Your status</b>\n\n"
            f"⭐ Plan: <b>{plan_title}</b>{expires}\n"
            f"📈 Used in last 24h: <b>{q['used_24h']} / {q['daily_limit']}</b>\n"
            f"⏳ Remaining (24h): <b>{q['remaining_24h']}</b>{bonus_line}"
        )
    return (
        f"📊 <b>Ваш статус</b>\n\n"
        f"⭐ Тариф: <b>{plan_title}</b>{expires}\n"
        f"📈 Использовано за 24 часа: <b>{q['used_24h']} / {q['daily_limit']}</b>\n"
        f"⏳ Осталось на 24 часа: <b>{q['remaining_24h']}</b>{bonus_line}"
    )


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    u = message.from_user
    if not u:
        return
    user = await upsert_user(u.id, message.chat.id, u.first_name or "", u.username or "", count_message=False)
    lang = user.get("language") or "ru"
    q = await get_user_quota_status(user)
    await message.answer(
        _format_status_message(q, lang),
        parse_mode="HTML",
        reply_markup=_plans_keyboard(lang),
    )


@router.callback_query(F.data == "plan:info")
async def cb_plan_info(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user = await upsert_user(callback.from_user.id, callback.message.chat.id)
    lang = user.get("language") or "ru"
    await callback.answer()
    if daily_quota_enabled():
        text = {
            "ru": "💎 <b>Тарифы</b>\n\nFree — 10 баллов/день\nStudent — 30 баллов/день (185 ⭐ / 30 дней)\nPro — 65 баллов/день (380 ⭐ / 30 дней)\nДополнительные 150 баллов (80 ⭐).\n\nТекст и быстрые AI-действия — 1 балл, фото, голос, файлы и создание нового документа — 2. Ошибки с недоставленным ответом не списывают баллы. Сброс в 00:00 по Ташкенту. Оплата пока в закрытом тестировании.",
            "uz": "💎 <b>Tariflar</b>\n\nFree — kuniga 10 ball\nStudent — kuniga 30 ball (185 ⭐ / 30 kun)\nPro — kuniga 65 ball (380 ⭐ / 30 kun)\nYana 150 ball (80 ⭐).\n\nMatn va AI tezkor harakatlari — 1 ball, rasm, ovoz, fayl va yangi hujjat — 2. Yetkazilmagan javob uchun ball olinmaydi. Yangilanish 00:00 Toshkent vaqti. To‘lov yopiq testda.",
            "en": "💎 <b>Plans</b>\n\nFree — 10 units/day\nStudent — 30 units/day (185 ⭐ / 30 days)\nPro — 65 units/day (380 ⭐ / 30 days)\nExtra 150 units (80 ⭐).\n\nText and AI quick actions cost 1 unit, photo, voice, files and new AI documents cost 2. Undelivered replies are not charged. Reset at midnight Tashkent time. Payments remain in closed beta.",
        }.get(lang, "Free 10 / Student 30 / Pro 65 units")
        await callback.message.answer(text, parse_mode="HTML")
        return
    if lang == "uz":
        text = (
            "💎 <b>Tariflar</b>\n\n"
            "• <b>Free</b> — 0 so‘m (kuniga 10 so‘rov)\n"
            "• <b>Student</b> — 29 000 so‘m/oy (kuniga 30 so‘rov, rasm)\n"
            "• <b>Pro</b> — 59 000 so‘m/oy (kuniga 65 so‘rov, fayllar va to‘liq yechim)\n"
            "• <b>+100 so‘rov paketi</b> — 12 000 so‘m (bir martalik)\n\n"
            "To‘lov tizimi tez orada ulanadi."
        )
    elif lang == "en":
        text = (
            "💎 <b>Plans</b>\n\n"
            "• <b>Free</b> — free (10 requests / 24h)\n"
            "• <b>Student</b> — 29,000 UZS/mo (30 requests / 24h, photos)\n"
            "• <b>Pro</b> — 59,000 UZS/mo (65 requests / 24h, files & full mode)\n"
            "• <b>+100 requests pack</b> — 12,000 UZS (one-time)\n\n"
            "Payment integration is coming soon."
        )
    else:
        text = (
            "💎 <b>Тарифы</b>\n\n"
            "• <b>Free</b> — 0 сум (10 запросов / 24 ч)\n"
            "• <b>Student</b> — 29 000 сум/мес (30 запросов / 24 ч, фото)\n"
            "• <b>Pro</b> — 59 000 сум/мес (65 запросов / 24 ч, файлы и режим 3)\n"
            "• <b>Пакет +100 запросов</b> — 12 000 сум (разово)\n\n"
            "Оплата скоро будет подключена."
        )
    await callback.message.answer(text, parse_mode="HTML")


@router.message(Command("whoami"))
async def cmd_whoami(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id, message.from_user.first_name or "", message.from_user.username or "")
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}\nРоль: {user['role']}\nЯзык: {user['language'] or '—'}")



# Закрытое тестирование оплаты Telegram Stars (XTR): только владелец и тестер 8325057454
STARS_TESTER_IDS = {8325057454, 7074919546}

STARS_PRODUCTS: dict[str, dict[str, Any]] = {
    "test_1star": {
        "title": "Тест оплаты (+10 запросов)",
        "description": "Тестовая покупка для проверки оплаты Telegram Stars. Начисляет +10 доп. запросов.",
        "stars": 1,
        "button": "🧪 Тест оплаты (+10 запр.) — 1 ⭐",
    },
    "student": {
        "title": "Тариф Student (30 дней)",
        "description": "30 запросов каждые 24 часа и решение задач по фото на 30 дней.",
        "stars": 185,
        "button": "🎓 Student (30/день) — 185 ⭐",
    },
    "pro": {
        "title": "Тариф Pro (30 дней)",
        "description": "65 запросов каждые 24 часа, фото, файлы и приоритетные решения на 30 дней.",
        "stars": 380,
        "button": "🚀 Pro (65/день) — 380 ⭐",
    },
    "pack_150": {
        "title": "Пакет +150 запросов",
        "description": "Разовый пакет +150 дополнительных запросов (не сгорают).",
        "stars": 80,
        "button": "➕ Пакет +150 запросов — 80 ⭐",
    },
}


if daily_quota_enabled():
    STARS_PRODUCTS["student"].update(title="Student (30 дней)", description="30 баллов в день на 30 дней, текст 1, медиа и документы 2 балла.")
    STARS_PRODUCTS["pro"].update(title="Pro (30 дней)", description="65 баллов в день на 30 дней, текст 1, медиа и документы 2 балла.")
    STARS_PRODUCTS["pack_150"].update(title="Пакет +150 баллов", description="150 дополнительных баллов (не сгорают).", button="➕ +150 баллов — 80 ⭐")
    STARS_PRODUCTS["test_1star"].update(title="Тест (+10 баллов)", description="Тест Telegram Stars: 10 дополнительных баллов.", button="🧪 +10 баллов — 1 ⭐")


def _can_test_stars(user: dict[str, Any], telegram_id: int) -> bool:
    return _is_owner(user) or telegram_id in STARS_TESTER_IDS


def _buy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=STARS_PRODUCTS["test_1star"]["button"], callback_data="buy:test_1star")],
        [InlineKeyboardButton(text=STARS_PRODUCTS["student"]["button"], callback_data="buy:student")],
        [InlineKeyboardButton(text=STARS_PRODUCTS["pro"]["button"], callback_data="buy:pro")],
        [InlineKeyboardButton(text=STARS_PRODUCTS["pack_150"]["button"], callback_data="buy:pack_150")],
    ])


@router.message(Command("buy"))
async def cmd_buy(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    if not _can_test_stars(user, message.from_user.id):
        await message.answer("💳 Платёжная система сейчас находится в тестировании и скоро будет доступна!")
        return
    await message.answer(
        "⭐ <b>Оплата через Telegram Stars (тестовый режим)</b>\n\n"
        "Выберите тариф или тестовый пакет (доступно только владельцу и тестеру):",
        parse_mode="HTML",
        reply_markup=_buy_keyboard(),
    )


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user = await upsert_user(callback.from_user.id, callback.message.chat.id)
    if not _can_test_stars(user, callback.from_user.id):
        await callback.answer("⛔ Раздел сейчас в закрытом тестировании.", show_alert=True)
        return
    product_key = (callback.data or "").split(":", 1)[1].strip()
    prod = STARS_PRODUCTS.get(product_key)
    if not prod:
        await callback.answer("Неизвестный товар", show_alert=True)
        return
    await callback.answer()
    await bot.send_invoice(
        chat_id=callback.message.chat.id,
        title=prod["title"],
        description=prod["description"],
        payload=f"stars:{product_key}:{callback.from_user.id}",
        provider_token="",  # Для Telegram Stars (XTR) всегда пустая строка!
        currency="XTR",
        prices=[LabeledPrice(label=prod["title"], amount=int(prod["stars"]))],
    )


@router.pre_checkout_query()
async def handle_pre_checkout(query: PreCheckoutQuery) -> None:
    product = valid_stars_payment(
        STARS_PRODUCTS, query.invoice_payload, query.currency, query.total_amount, query.from_user.id,
    )
    if product is None:
        await query.answer(ok=False, error_message="Некорректный товар, плательщик или сумма.")
        return
    try:
        user = await get_user_by_id(query.from_user.id)
    except Exception:
        await query.answer(ok=False, error_message="Проверка оплаты временно недоступна.")
        return
    if not user or not _can_test_stars(user, query.from_user.id):
        await query.answer(ok=False, error_message="Оплата в закрытом тестировании.")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def handle_successful_payment(message: Message) -> None:
    if not message.from_user or not message.successful_payment:
        return
    sp = message.successful_payment
    product_key = valid_stars_payment(
        STARS_PRODUCTS, sp.invoice_payload, sp.currency, sp.total_amount, message.from_user.id,
    )
    if product_key is None or not sp.telegram_payment_charge_id:
        await message.answer("⚠️ Платёж требует ручной проверки. Обратитесь в поддержку.")
        return
    try:
        res = await apply_stars_payment(
            telegram_id=message.from_user.id,
            product_key=product_key,
            stars_amount=int(sp.total_amount),
            charge_id=sp.telegram_payment_charge_id,
        )
    except Exception:
        await message.answer("⚠️ Оплата получена, но активация требует проверки. Обратитесь в поддержку.")
        return
    if res.get("kind") == "duplicate":
        await message.answer("✅ Этот платёж уже зарегистрирован. Проверьте тариф: /status")
        return
    await log_audit(
        message.from_user.id,
        "stars_payment",
        target_id=message.from_user.id,
        details={"product": product_key, "stars": sp.total_amount},
    )
    if res.get("kind") == "plan":
        await message.answer(
            f"✅ Оплата прошла успешно ({sp.total_amount} ⭐)!\n"
            f"Активирован тариф <b>{res['plan'].upper()}</b> до <b>{res['expires_at']}</b>.\n"
            "Проверить статус: /status",
            parse_mode="HTML",
        )
    else:
        await message.answer(
            f"✅ Оплата прошла успешно ({sp.total_amount} ⭐)!\n"
            f"Начислено: <b>+{res['added']} запросов</b> (всего доп. запросов: {res['total_bonus']}).\n"
            "Проверить статус: /status",
            parse_mode="HTML",
        )


@router.message(Command("ideas"))
async def cmd_ideas(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    if lang == "en":
        btn_text = "💡 Submit an idea"
        text = (
            "You can leave your ideas using the link below — your feedback truly matters to us. "
            "Thank you for helping us improve!\n\n"
            f"{IDEAS_FORM_URL}"
        )
    elif lang == "uz":
        btn_text = "💡 G‘oya qoldirish"
        text = (
            "O‘z g‘oyalaringizni quyidagi havola orqali qoldirishingiz mumkin — sizning fikringiz biz uchun juda muhim. "
            "Botni yaxshilashda yordam berganingiz uchun rahmat!\n\n"
            f"{IDEAS_FORM_URL}"
        )
    else:
        btn_text = "💡 Оставить идею"
        text = (
            "Вы можете оставить идеи здесь по ссылке — ваш выбор нам очень нужен. "
            "Спасибо вам, что помогаете нам в улучшениях!\n\n"
            f"{IDEAS_FORM_URL}"
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=btn_text, url=IDEAS_FORM_URL),
    ]])
    await message.answer(text, reply_markup=kb)


@router.message(Command("report"))
async def cmd_report(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    if lang == "en":
        btn_text = "📩 Contact admin"
        text = (
            "🐞 If you encounter an error or issue, please contact the system administrator "
            "with a screenshot — here is their direct chat: @umuradu"
        )
    elif lang == "uz":
        btn_text = "📩 Adminga yozish"
        text = (
            "🐞 Agar botda nosozlik yoki xatolikka duch kelsangiz, skrinshot bilan "
            "tizim administratoriga murojaat qiling — uning shaxsiy chati: @umuradu"
        )
    else:
        btn_text = "📩 Написать админу"
        text = (
            "🐞 Если вы столкнулись со сбоем, прошу обратиться к системному администратору "
            "со скриншотом — вот его личка: @umuradu"
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=btn_text, url="https://t.me/umuradu"),
    ]])
    await message.answer(text, reply_markup=kb)


def _rating_prompt_text(lang: str) -> str:
    return {
        "ru": "Рад, что вопрос решён! ✅\n\nОцените работу бота от 1 до 5:\n1 — очень плохо, 5 — очень хорошо",
        "uz": "Savolingiz hal bo‘lganidan xursandman! ✅\n\nBot ishini 1 dan 5 gacha baholang:\n1 — juda yomon, 5 — juda yaxshi",
        "en": "Glad your question is solved! ✅\n\nRate the bot from 1 to 5:\n1 — very bad, 5 — very good",
    }.get(lang, "Рад, что вопрос решён! ✅\n\nОцените работу бота от 1 до 5:\n1 — очень плохо, 5 — очень хорошо")


_SOLVED_PHRASES = {
    "вопрос решен", "вопрос решён", "вопрос решился", "вопрос закрыт",
    "проблема решена", "задача решена", "все решено", "всё решено",
    "savol hal", "savol hal bo'ldi", "savol hal bo‘ldi", "savol hal boldi",
    "muammo hal", "muammo hal bo'ldi", "muammo hal bo‘ldi", "muammo hal boldi",
    "masala hal", "masala hal bo'ldi", "masala hal bo‘ldi", "masala hal boldi",
    "савол хал", "савол ҳал", "муаммо хал", "муаммо ҳал", "масала хал", "масала ҳал",
    "question solved", "issue solved", "problem solved", "solved", "resolved",
}


def _is_solved_trigger(text: str) -> bool:
    norm = re.sub(r"[^a-zа-яёўқғҳ0-9‘'\s]", "", (text or "").lower())
    norm = " ".join(norm.split())
    return norm in _SOLVED_PHRASES


@router.message(Command("solved"))
async def cmd_solved(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    await message.answer(_rating_prompt_text(lang), reply_markup=_rating_keyboard())


async def _purge_recent_chat_messages(bot: Bot, chat_id: int, current_msg_id: int, max_scan: int = 100) -> None:
    """Удаляет сообщения в чате за последние 48 ч (лимит Telegram Bot API) батчами по 100."""
    ids = [mid for mid in range(current_msg_id, max(0, current_msg_id - max_scan), -1)]
    if not ids:
        return
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=batch)
        except Exception:
            for mid in batch:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=mid)
                except Exception:
                    pass


@router.message(Command("new"))
async def cmd_new_chat(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    await clear_chat_history(message.from_user.id)
    # Удаляем последние сообщения (до 48 ч — ограничение Telegram Bot API)
    await _purge_recent_chat_messages(bot, message.chat.id, message.message_id, max_scan=100)
    # Очищаем кэш ответов для этого чата
    for k in [key for key in _LAST_ANSWER_CACHE if key[0] == message.chat.id]:
        _LAST_ANSWER_CACHE.pop(k, None)
    text = {
        "ru": "🧹 Новый чат начат! История диалога и последние сообщения очищены.",
        "uz": "🧹 Yangi chat boshlandi! Suhbat tarixi va oxirgi xabarlar tozalandi.",
        "en": "🧹 New chat started! Conversation history and recent messages have been cleared.",
    }.get(lang, "🧹 Новый чат начат! История диалога очищена.")
    await message.answer(text, reply_markup=_main_reply_keyboard(lang))


@router.message(Command("mode"))
async def cmd_mode(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    cur_mode = str(user.get("active_mode") or "general")
    cur_label = _mode_labels(lang).get(cur_mode, _mode_labels(lang)["general"])
    text = {
        "ru": f"🎭 <b>Выберите режим работы бота</b>\nСейчас активен: <b>{cur_label}</b>",
        "uz": f"🎭 <b>Bot ishlash rejimini tanlang</b>\nHozir faol: <b>{cur_label}</b>",
        "en": f"🎭 <b>Choose AI assistant mode</b>\nCurrently active: <b>{cur_label}</b>",
    }.get(lang, f"🎭 Сейчас активен: <b>{cur_label}</b>")
    await message.answer(text, parse_mode="HTML", reply_markup=_modes_keyboard(lang, cur_mode))


@router.callback_query(F.data.startswith("mode:"))
async def cb_mode(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        return
    selected = callback.data.split(":", 1)[1].strip()
    user = await upsert_user(
        callback.from_user.id,
        callback.message.chat.id if callback.message else callback.from_user.id,
    )
    lang = user.get("language") or "ru"
    saved_mode = await set_user_mode(callback.from_user.id, selected)
    await log_event("mode_change", telegram_id=callback.from_user.id, meta={"mode": saved_mode})
    label = _mode_labels(lang).get(saved_mode, saved_mode)
    await callback.answer(f"{label}")
    if callback.message:
        try:
            await callback.message.edit_text(
                {
                    "ru": f"🎭 Режим переключён: <b>{label}</b>",
                    "uz": f"🎭 Rejim o‘zgartirildi: <b>{label}</b>",
                    "en": f"🎭 Mode switched: <b>{label}</b>",
                }.get(lang, f"🎭 Режим: <b>{label}</b>"),
                parse_mode="HTML",
                reply_markup=_modes_keyboard(lang, saved_mode),
            )
        except Exception:
            pass


@router.message(Command("ref"))
async def cmd_ref(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    await mark_ref_link_issued(message.from_user.id)
    me = await bot.get_me()
    bot_username = me.username or "multiagentuz_bot"
    ref_link = f"https://t.me/{bot_username}?start=ref_{message.from_user.id}"
    stats = await get_referral_summary(message.from_user.id)
    if lang == "uz":
        text = (
            "🎁 <b>Do‘stlarni taklif qiling — ikkalangizga +5 so‘rov!</b>\n\n"
            f"Shaxsiy havolangiz:\n<code>{ref_link}</code>\n\n"
            f"👥 Taklif qilinganlar: <b>{stats['referral_count']}</b>\n"
            f"✨ Olingan bonuslar: <b>{stats['referral_bonus_earned']}</b>\n"
            f"💎 Hozirgi bonus balans: <b>{stats['bonus_requests']}</b>"
        )
        btn_share = "📤 Havolani ulashish"
    elif lang == "en":
        text = (
            "🎁 <b>Invite friends — both get +5 bonus requests!</b>\n\n"
            f"Your personal link:\n<code>{ref_link}</code>\n\n"
            f"👥 Friends invited: <b>{stats['referral_count']}</b>\n"
            f"✨ Bonus requests earned: <b>{stats['referral_bonus_earned']}</b>\n"
            f"💎 Current bonus balance: <b>{stats['bonus_requests']}</b>"
        )
        btn_share = "📤 Share link"
    else:
        text = (
            "🎁 <b>Приглашайте друзей — оба получите по +5 запросов!</b>\n\n"
            f"Ваша личная ссылка:\n<code>{ref_link}</code>\n\n"
            f"👥 Приглашено друзей: <b>{stats['referral_count']}</b>\n"
            f"✨ Заработано бонусов: <b>{stats['referral_bonus_earned']}</b>\n"
            f"💎 Текущий бонусный баланс: <b>{stats['bonus_requests']}</b>"
        )
        btn_share = "📤 Поделиться ссылкой"
    share_url = f"https://t.me/share/url?url={ref_link}&text=AI%20AssistantUz%20%E2%80%94%20%2B5%20free%20requests!"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=btn_share, url=share_url)],
    ])
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("qa:"))
async def cb_quick_action(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    action = callback.data.split(":", 1)[1].strip()
    key = (callback.message.chat.id, callback.message.message_id)
    original = _LAST_ANSWER_CACHE.get(key) or (callback.message.text or "").strip()
    user = await upsert_user(callback.from_user.id, callback.message.chat.id)
    lang = user.get("language") or "ru"
    if not original:
        await callback.answer("Текст ответа не найден, отправьте вопрос ещё раз.", show_alert=True)
        return

    if user.get("status") in {"banned", "muted"} and not _is_owner(user):
        await callback.answer("⛔", show_alert=True)
        return
    if not _is_staff(user):
        if await get_setting("maintenance_mode", False) or not _check_rate_limit(callback.from_user.id, int(await get_setting("rate_limit_per_minute", 20))):
            await callback.answer("⏳", show_alert=True)
            return
    if contains_private_material(original, secret_values=_PRIVATE_VALUES):
        await callback.answer("⛔", show_alert=True)
        await callback.message.answer(refusal(lang))
        await log_event("security_guard", telegram_id=callback.from_user.id)
        return
    if action == "export_docx":
        await callback.answer("Готовлю Word (.docx)...")
        try:
            data = _build_docx_bytes("AI AssistantUz", original)
            await callback.message.answer_document(
                BufferedInputFile(data, filename="AI_AssistantUz_answer.docx"),
                caption="📝 Готовый документ Word (.docx)",
            )
            await log_event("file_export", telegram_id=callback.from_user.id, meta={"format": "docx"})
        except Exception as exc:
            await callback.message.answer(await get_ui_text("error_generic", lang))
        return

    if action == "export_pdf":
        await callback.answer("Готовлю PDF...")
        try:
            data = _build_pdf_bytes("AI AssistantUz", original)
            await callback.message.answer_document(
                BufferedInputFile(data, filename="AI_AssistantUz_answer.pdf"),
                caption="📄 Готовый файл PDF",
            )
            await log_event("file_export", telegram_id=callback.from_user.id, meta={"format": "pdf"})
        except Exception as exc:
            await callback.message.answer(await get_ui_text("error_generic", lang))
        return

    # Offline exports above remain free; transformations consume AI units.
    await callback.answer("⏳")
    quota_v2 = daily_quota_enabled()
    request_key = f"callback:{callback.id}"
    reserved = delivered = False
    used_bonus = False
    quota = {}
    try:
        if quota_v2:
            response = await reserve_quota(callback.from_user.id, request_key, 1)
            if response.get("status") == "duplicate":
                return
            if response.get("status") != "reserved":
                if response.get("status") == "denied":
                    await callback.message.answer(_quota_limit_text(lang, response["daily_limit"]), reply_markup=_plans_keyboard(lang))
                    return
                raise RuntimeError("Invalid quota reservation result")
            reserved = True
        else:
            quota = await get_user_quota_status(user)
            if not quota["is_unlimited"] and quota["remaining_24h"] <= 0:
                if quota["bonus_requests"] <= 0:
                    await callback.message.answer(_quota_limit_text(lang, quota["daily_limit"]), reply_markup=_plans_keyboard(lang))
                    return
                used_bonus = True
        new_text, usage = await transform_reply_text(original, action, lang)
        if not new_text or not new_text.strip():
            await callback.message.answer(await get_ui_text("empty_answer", lang))
            return
        if usage:
            await log_event("token_usage", telegram_id=callback.from_user.id, agent_key=f"qa:{action}", meta=usage)
        await _send_long(callback.message, new_text, attach_quick_actions=(len(new_text) >= 120), lang=lang)
        delivered = True
        if not quota_v2:
            await log_event("ai_request", telegram_id=callback.from_user.id, agent_key=f"qa:{action}")
            if used_bonus:
                await consume_bonus_request(callback.from_user.id, quota["bonus_requests"])
    except Exception:
        await callback.message.answer(await get_ui_text("error_generic", lang))
    finally:
        if reserved:
            await finish_quota(callback.from_user.id, request_key, delivered)


@router.message(Command("coms"))
async def cmd_coms(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(
        message.from_user.id,
        message.chat.id,
        message.from_user.first_name or "",
        message.from_user.username or "",
        count_message=False,
    )
    lang = user.get("language") or "ru"
    is_staff = _is_staff(user)
    is_owner = _is_owner(user)
    can_buy = _can_access_buy(message.from_user.id) if "_can_access_buy" in globals() else (is_owner or message.from_user.id in {8325057454, 7074919546})

    if lang == "uz":
        lines = [
            "📜 <b>Siz uchun mavjud buyruqlar:</b>",
            "",
            "• /new — suhbat tarixini tozalaydi va oxirgi 48 soat ichidagi xabarlarni o‘chiradi",
            "• /mode — AI rejimini tanlash (Universal, Repetitor, Ish, Tarjimon, Kod)",
            "• /ref — shaxsiy taklif havolasi (har ikkalangizga +5 bonus so‘rov)",
            "• /solved — bot ishini 1 dan 5 gacha baholash oynasini ochadi",
            "• /status — tarifingiz, qolgan so‘rovlar, faol rejim va do‘stlar soni",
            "• /ideas — botni yaxshilash bo‘yicha g‘oya yuborish",
            "• /report — xatolik haqida skrinshot bilan adminga xabar berish",
            "• /language — til va menyu yozuvlarini o‘zgartirish",
            "• /start — botni qayta boshlash va tilni tanlash",
            "• /coms — barcha mavjud buyruqlar ro‘yxati",
        ]
        if can_buy:
            lines.append("• /buy — tariflar va Telegram Stars orqali to‘lov (test)")
        if is_staff:
            lines.extend([
                "",
                "👮 <b>Admin buyruqlari:</b>",
                "• /admin — qulay tugmali admin-panel (statistika, daromad, xaridorlar, yozishmalar)",
                "• /stats — foydalanuvchilar, o‘rtacha javob vaqti va reyting statistikasi",
                "• /revenue — bugungi tokenlar, xarajatlar, to‘lovlar va sof foyda",
                "• /users — oxirgi foydalanuvchilar ro‘yxati",
                "• /admins — administratorlar ro‘yxati",
                "• /ban — foydalanuvchini bloklash",
                "• /unban — blokdan chiqarish",
                "• /broadcast — barcha foydalanuvchilarga xabar yuborish",
            ])
        if is_owner:
            lines.extend([
                "",
                "👑 <b>Faqat egasi (Owner) uchun:</b>",
                "• /addadmin — foydalanuvchiga admin huquqini berish (yoki /admin menyusi orqali)",
                "• /removeadmin — admin huquqini olib tashlash (yoki /admin menyusi orqali)",
                "• /deluser — foydalanuvchini bazadan o‘chirish",
                "• /resetstats — hodisalar statistikasini nolga tushirish",
                "• /admin → <i>➕/➖ Админы</i> va <i>➕ Увеличение запросов</i> tugmalari",
            ])
    elif lang == "en":
        lines = [
            "📜 <b>Available commands for your role:</b>",
            "",
            "• /new — clears chat history and deletes recent messages from the last 48 hours",
            "• /mode — switch AI mode (General, Tutor, Business, Translator, Code)",
            "• /ref — personal invite link (+5 bonus requests for both of you)",
            "• /solved — opens the 1–5 rating scale for the bot",
            "• /status — your plan, remaining requests, active mode, and invites",
            "• /ideas — submit an idea to improve the bot",
            "• /report — report a bug with a screenshot to the admin",
            "• /language — change language and menu labels",
            "• /start — restart the bot and choose language",
            "• /coms — show this list of available commands",
        ]
        if can_buy:
            lines.append("• /buy — plans and Telegram Stars checkout (beta)")
        if is_staff:
            lines.extend([
                "",
                "👮 <b>Admin commands:</b>",
                "• /admin — button-based admin panel (stats, revenue, buyers, chats)",
                "• /stats — users, average response time, and rating overview",
                "• /revenue — today's tokens, API cost, payments, and net profit",
                "• /users — list of recent users",
                "• /admins — list of administrators",
                "• /ban — ban a user",
                "• /unban — unban a user",
                "• /broadcast — send a broadcast message to all users",
            ])
        if is_owner:
            lines.extend([
                "",
                "👑 <b>Owner-only commands:</b>",
                "• /addadmin — promote a user to admin (also available as buttons in /admin)",
                "• /removeadmin — remove admin rights (also available as buttons in /admin)",
                "• /deluser — delete a user from the database",
                "• /resetstats — reset event statistics",
                "• /admin → <i>➕/➖ Админы</i> and <i>➕ Увеличение запросов</i> buttons",
            ])
    else:
        lines = [
            "📜 <b>Доступные вам команды:</b>",
            "",
            "• /new — очищает историю и удаляет сообщения в чате за последние 48 часов",
            "• /mode — выбор режима ИИ (Универсальный, Репетитор, Деловой, Переводчик, Код)",
            "• /ref — реферальная ссылка (+5 бонусных запросов вам и другу)",
            "• /solved — открывает шкалу оценки работы бота (1–5)",
            "• /status — тариф, остаток запросов, текущий режим и приглашённые друзья",
            "• /ideas — отправить идею по улучшению бота",
            "• /report — сообщить о сбое (со скриншотом)",
            "• /language — сменить язык интерфейса и меню",
            "• /start — перезапустить бота и выбрать язык",
            "• /coms — показать список всех доступных команд",
        ]
        if can_buy:
            lines.append("• /buy — тарифы и оплата через Telegram Stars (тест)")
        if is_staff:
            lines.extend([
                "",
                "👮 <b>Команды администратора:</b>",
                "• /admin — админ-панель с кнопками (статистика, доход, покупатели, переписки)",
                "• /stats — пользователи, среднее время ответа ИИ и средняя оценка",
                "• /revenue — токены за день, расходы, оплаты и чистая прибыль",
                "• /users — список последних пользователей",
                "• /admins — список администраторов",
                "• /ban — заблокировать пользователя",
                "• /unban — разблокировать пользователя",
                "• /broadcast — рассылка сообщения всем пользователям",
            ])
        if is_owner:
            lines.extend([
                "",
                "👑 <b>Только для владельца (Owner):</b>",
                "• /addadmin — назначить админа (или кнопками в /admin)",
                "• /removeadmin — снять админа (или кнопками в /admin)",
                "• /deluser — удалить пользователя из базы",
                "• /resetstats — сбросить статистику событий",
                "• /admin → кнопки <i>➕/➖ Админы (меню)</i> и <i>➕ Увеличение запросов</i>",
            ])

    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id, message.from_user.first_name or "", message.from_user.username or "")
    if not _is_staff(user):
        await message.answer("⛔ Доступ только для администраторов.")
        return
    role_label = "👑 владелец" if _is_owner(user) else f"👮 {user['role']}"
    text = (
        f"🛠 Админ-панель ({role_label})\n\n"
        "Команды:\n"
        "/stats — статистика\n"
        "/revenue — доход и токены\n"
        "/users — последние пользователи\n"
        "/admins — список админов\n"
        "/ban ID [часы] [причина] — бан\n"
        "/unban ID — разбан\n"
        "/broadcast текст — рассылка\n"
    )
    if _is_owner(user):
        text += (
            "\n👑 Только владелец:\n"
            "/addadmin ID — назначить админа\n"
            "/removeadmin ID — снять админа\n"
            "/deluser ID — удалить пользователя из БД\n"
            "/resetstats — сбросить статистику"
        )
    await message.answer(text, reply_markup=_admin_keyboard(_is_owner(user)))


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    s = await get_stats_summary()
    td = s["today"]
    avg_rt = s.get("avg_response_sec")
    rt_text = f"{avg_rt:.2f} сек ({s.get('response_count', 0)} отв.)" if avg_rt is not None else "пока нет данных"
    avg_rate = s.get("avg_rating")
    rate_text = f"{avg_rate:.2f} / 5 ({s.get('rating_count', 0)} оценок)" if avg_rate is not None else "пока нет оценок"
    await message.answer(
        f"📊 Статистика (Supabase)\n\n"
        f"Пользователей: {s['total_users']}\n"
        f"Забанено: {s['banned']} | В муте: {s['muted']}\n"
        f"Команда (роли): {s['staff']}\n"
        f"Всего сообщений: {s['total_messages']}\n\n"
        f"⏱ Среднее время ответа: {rt_text}\n"
        f"⭐ Средняя оценка бота: {rate_text}\n\n"
        f"Сегодня ({td.get('day', '—')}): событий {td.get('total_events', 0)}, "
        f"запросов к ИИ {td.get('ai_requests', 0)}, ошибок {td.get('errors', 0)}"
    )


@router.message(Command("users"))
async def cmd_users(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    rows = await get_recent_users(10)
    lines = [
        f"• {r.get('first_name') or '—'} "
        f"{('@' + r['username']) if r.get('username') else ''} "
        f"({r['telegram_id']}) [{r['role']}/{r['status']}]"
        for r in rows
    ]
    await message.answer("👥 Последние активные:\n\n" + ("\n".join(lines) or "—"))


@router.message(Command("admins"))
async def cmd_admins(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    staff = await get_staff()
    lines = [f"• {r['role'].upper()}: {r.get('first_name') or '—'} ({r['telegram_id']})" for r in staff]
    await message.answer("👮 Администраторы:\n\n" + ("\n".join(lines) or "—"))


@router.message(Command("addadmin"))
async def cmd_addadmin(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_owner(user):
        await message.answer("⛔ Только владелец может назначать админов.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /addadmin TELEGRAM_ID")
        return
    tid = int(parts[1])
    await set_user_role(tid, "admin")
    await log_audit(message.from_user.id, "add_admin", tid)
    await message.answer(f"✅ Пользователь {tid} назначен admin.")


@router.message(Command("removeadmin"))
async def cmd_removeadmin(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_owner(user):
        await message.answer("⛔ Только владелец может снимать админов.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /removeadmin TELEGRAM_ID")
        return
    tid = int(parts[1])
    if tid == OWNER_ID:
        await message.answer("⛔ Нельзя снять роль владельца.")
        return
    await set_user_role(tid, "user")
    await log_audit(message.from_user.id, "remove_admin", tid)
    await message.answer(f"🗑 С пользователя {tid} снята роль админа.")


@router.message(Command("deluser"))
async def cmd_deluser(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_owner(user):
        await message.answer("⛔ Только владелец может удалять пользователей.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /deluser TELEGRAM_ID")
        return
    tid = int(parts[1])
    if tid == OWNER_ID:
        await message.answer("⛔ Нельзя удалить владельца.")
        return
    await delete_user(tid)
    await log_audit(message.from_user.id, "delete_user", tid)
    await message.answer(f"🗑 Пользователь {tid} удалён из базы Supabase.")


@router.message(Command("ban"))
async def cmd_ban(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /ban ID [часы] [причина]")
        return
    tid = int(parts[1])
    if tid == OWNER_ID:
        await message.answer("⛔ Нельзя забанить владельца.")
        return
    permanent = True
    until_iso = None
    reason = "Нарушение правил"
    if len(parts) >= 3 and parts[2].isdigit():
        permanent = False
        until_iso = (datetime.now(timezone.utc) + timedelta(hours=int(parts[2]))).isoformat()
        if len(parts) >= 4:
            reason = parts[3]
    elif len(parts) >= 3:
        reason = " ".join(parts[2:])
    await set_user_ban(tid, True, permanent=permanent, until_iso=until_iso, reason=reason)
    await log_audit(message.from_user.id, "ban", tid, {"permanent": permanent, "reason": reason})
    await message.answer(f"🚫 Пользователь {tid} забанен. Причина: {reason}")


@router.message(Command("unban"))
async def cmd_unban(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: /unban ID")
        return
    tid = int(parts[1])
    await set_user_ban(tid, False)
    await log_audit(message.from_user.id, "unban", tid)
    await message.answer(f"✅ Пользователь {tid} разбанен.")


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    text = (message.text or "").partition(" ")[2].strip()
    if not text:
        await message.answer("Использование: /broadcast текст сообщения")
        return
    chat_ids = await get_all_chat_ids()
    sent = 0
    for cid in chat_ids:
        try:
            await bot.send_message(cid, text)
            sent += 1
        except Exception:
            pass
    await log_audit(message.from_user.id, "broadcast", details={"sent": sent, "total": len(chat_ids)})
    await message.answer(f"📢 Рассылка завершена: отправлено {sent} из {len(chat_ids)}.")


@router.message(Command("resetstats"))
async def cmd_resetstats(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_owner(user):
        await message.answer("⛔ Только владелец может сбрасывать статистику.")
        return
    await clear_stats_events()
    await log_audit(message.from_user.id, "reset_stats")
    await message.answer("♻️ Статистика событий сброшена. Пользователи сохранены.")


async def _format_stats_text() -> str:
    s = await get_stats_summary()
    td = s["today"]
    avg_rt = s.get("avg_response_sec")
    rt_text = f"{avg_rt:.2f} сек ({s.get('response_count', 0)} отв.)" if avg_rt is not None else "пока нет данных"
    avg_rate = s.get("avg_rating")
    rate_text = f"{avg_rate:.2f} / 5 ({s.get('rating_count', 0)} оценок)" if avg_rate is not None else "пока нет оценок"
    return (
        f"📊 Статистика (Supabase)\n\n"
        f"Пользователей: {s['total_users']}\n"
        f"Забанено: {s['banned']} | В муте: {s['muted']}\n"
        f"Команда (роли): {s['staff']}\n"
        f"Всего сообщений: {s['total_messages']}\n\n"
        f"⏱ Среднее время ответа: {rt_text}\n"
        f"⭐ Средняя оценка бота: {rate_text}\n\n"
        f"Сегодня ({td.get('day', '—')}): событий {td.get('total_events', 0)}, "
        f"запросов к ИИ {td.get('ai_requests', 0)}, ошибок {td.get('errors', 0)}"
    )


async def _format_users_text() -> str:
    rows = await get_recent_users(10)
    lines = [
        f"• {r.get('first_name') or '—'} "
        f"{('@' + r['username']) if r.get('username') else ''} "
        f"({r['telegram_id']}) [{r['role']}/{r['status']}]"
        for r in rows
    ]
    return "👥 Последние активные:\n\n" + ("\n".join(lines) or "—")


async def _format_admins_text() -> str:
    staff = await get_staff()
    lines = [f"• {r['role'].upper()}: {r.get('first_name') or '—'} ({r['telegram_id']})" for r in staff]
    return "👮 Администраторы:\n\n" + ("\n".join(lines) or "—")



async def _format_buyers_text() -> str:
    rows = await get_buyers_summary(limit=30)
    if not rows:
        return "🛍 Покупатели:\n\nПока нет оплаченных покупок."
    names_map = {
        "test_1star": "Тест (+10 запр.)",
        "student": "Student (30/день)",
        "pro": "Pro (65/день)",
        "pack_150": "Пакет +150 запр.",
        "pack_100": "Пакет +100 запр.",
    }
    lines = []
    for r in rows:
        un = f" (@{r['username']})" if r["username"] else ""
        item_label = names_map.get(r["item"], r["item"])
        cur_info = f"Тариф: {r['current_plan']}"
        if r["plan_expires_at"] and r["current_plan"] in ("STUDENT", "PRO"):
            cur_info += f" до {r['plan_expires_at']}"
        if r["bonus_requests"]:
            cur_info += f", доп.: +{r['bonus_requests']}"
        amt_str = f"{int(float(r['amount']))} ⭐" if r["currency"] == "XTR" else f"{r['amount']} {r['currency']}"
        lines.append(
            f"• {r['first_name']}{un} (ID: {r['telegram_id']})\n"
            f"  Купил: {item_label} — {amt_str} | {r['paid_at']}\n"
            f"  Сейчас: {cur_info}"
        )
    return "🛍 Покупатели (последние 30 оплат):\n\n" + "\n\n".join(lines)


async def _format_revenue_text() -> str:
    r = await get_revenue_summary()
    used_pct = (r["total_tokens"] / r["daily_budget"] * 100.0) if r["daily_budget"] else 0.0
    net_active_sign = "+" if r["projected_net_active_uzs"] >= 0 else ""
    net_5_sign = "+" if r["est_net_5_uzs"] >= 0 else ""
    net_10_sign = "+" if r["est_net_10_uzs"] >= 0 else ""
    return (
        f"💰 Доход и аналитика ({r['day']})\n\n"
        f"👥 Зашли сегодня: {r['today_users']} чел. (всего: {r['total_users']})\n"
        f"📦 Тарифы: Free {r['free_count']} | Student {r['student_count']} | Pro {r['pro_count']}\n\n"
        f"🔤 Токены за сегодня: {r['total_tokens']:,} / {r['daily_budget']:,} ({used_pct:.1f}%)\n"
        f"• Groq (беспл.): {r['groq_tokens']:,}\n"
        f"• OpenRouter (беспл.): {r['openrouter_tokens']:,}\n"
        f"• Gemini (платн.): {r['gemini_tokens']:,}\n\n"
        f"💸 Расход API сегодня: {r['today_cost_uzs']:,.0f} сум (${r['today_cost_usd']:.4f})\n"
        f"📆 Прогноз расхода за 30 дн.: ~{r['projected_month_cost_uzs']:,.0f} сум\n\n"
        f"💳 Оплаты UZS: сегодня {r['paid_today_uzs']:,} | за месяц {r['paid_month_uzs']:,} сум\n"
        f"⭐ Оплаты Stars: сегодня {r['paid_today_stars']:,} | за месяц {r['paid_month_stars']:,} XTR\n"
        f"📈 Текущие подписки (MRR): {r['active_mrr_uzs']:,} сум/мес\n"
        f"🧮 Чистая прибыль (текущие подписки − API): {net_active_sign}{r['projected_net_active_uzs']:,.0f} сум/мес\n\n"
        f"🔮 Анализатор при таком темпе ({r['today_users']} польз./день):\n"
        f"• При 5% в Student (29 000 сум): выручка {r['est_gross_5_uzs']:,} → чисто {net_5_sign}{r['est_net_5_uzs']:,.0f} сум\n"
        f"• При 10% в Student (29 000 сум): выручка {r['est_gross_10_uzs']:,} → чисто {net_10_sign}{r['est_net_10_uzs']:,.0f} сум"
    ).replace(",", " ")


@router.message(Command("revenue"))
async def cmd_revenue(message: Message) -> None:
    if not message.from_user:
        return
    user = await upsert_user(message.from_user.id, message.chat.id)
    if not _is_staff(user):
        return
    await message.answer(await _format_revenue_text())



def _quota_root_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👮 Администраторы", callback_data="qta:list:staff"),
            InlineKeyboardButton(text="👥 Пользователи", callback_data="qta:list:users"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад в админ-панель", callback_data="adm:back")],
    ])


def _quota_user_card_keyboard(target_id: int, group: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="+5", callback_data=f"qta:adj:{target_id}:5:{group}"),
            InlineKeyboardButton(text="+10", callback_data=f"qta:adj:{target_id}:10:{group}"),
            InlineKeyboardButton(text="+25", callback_data=f"qta:adj:{target_id}:25:{group}"),
            InlineKeyboardButton(text="+50", callback_data=f"qta:adj:{target_id}:50:{group}"),
        ],
        [
            InlineKeyboardButton(text="-5", callback_data=f"qta:adj:{target_id}:-5:{group}"),
            InlineKeyboardButton(text="-10", callback_data=f"qta:adj:{target_id}:-10:{group}"),
            InlineKeyboardButton(text="-25", callback_data=f"qta:adj:{target_id}:-25:{group}"),
            InlineKeyboardButton(text="0 (сброс)", callback_data=f"qta:zero:{target_id}:{group}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ К списку", callback_data=f"qta:list:{group}"),
            InlineKeyboardButton(text="🏠 В меню", callback_data="adm:quota_menu"),
        ],
    ])


async def _format_quota_user_card(target_id: int) -> tuple[str, dict[str, Any] | None]:
    target = await get_user_by_id(target_id)
    if not target:
        return "Пользователь не найден в базе.", None
    quota = await get_user_quota_status(target)
    name = target.get("first_name") or "Без имени"
    username = f" (@{target['username']})" if target.get("username") else ""
    role = str(target.get("role") or "user").upper()
    bonus = int(target.get("bonus_requests") or 0)
    limit_str = "безлимит" if quota["is_unlimited"] else f"{quota['used_24h']} / {quota['daily_limit']} (осталось {quota['remaining_24h']})"
    quota_label = "Сегодня (баллы)" if quota.get("window") == "tashkent_day" else "За 24 часа"
    text = (
        f"👤 {name}{username}\n"
        f"🆔 Telegram ID: {target_id}\n"
        f"🛡 Роль: {role}\n"
        f"📦 Тариф: {quota['plan'].upper()}\n"
        f"📊 {quota_label}: {limit_str}\n"
        f"➕ Доп. запросы (bonus): {bonus}\n\n"
        "Выберите, сколько запросов добавить или списать:"
    )
    return text, target


@router.callback_query(F.data.startswith("qta:"))
async def cb_quota_admin(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user = await upsert_user(callback.from_user.id, callback.message.chat.id)
    if not _is_owner(user):
        await callback.answer("⛔ Вы не сможете — раздел доступен только владельцу.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "list":
        group = parts[2] if len(parts) > 2 else "users"
        staff_list, users_list = await get_users_for_quota()
        selected = staff_list if group == "staff" else users_list
        title = "👮 Администраторы" if group == "staff" else "👥 Пользователи"

        buttons = []
        for r in selected[:40]:
            tid = int(r["telegram_id"])
            name = (r.get("first_name") or "Без имени")[:16]
            bonus = int(r.get("bonus_requests") or 0)
            role_tag = f"[{r.get('role')}] " if group == "staff" else ""
            buttons.append([
                InlineKeyboardButton(
                    text=f"{role_tag}{name} | ID:{tid} | +{bonus}",
                    callback_data=f"qta:pick:{tid}:{group}",
                )
            ])
        buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:quota_menu")])
        await callback.answer()
        msg_text = (
            f"{title} ({len(selected)}):\nВыберите человека, чтобы добавить или списать запросы:"
            if selected else f"{title}: список пока пуст."
        )
        await callback.message.edit_text(msg_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        return

    if action == "pick":
        target_id = int(parts[2])
        group = parts[3] if len(parts) > 3 else "users"
        text, target = await _format_quota_user_card(target_id)
        await callback.answer()
        if not target:
            await callback.message.edit_text(text, reply_markup=_quota_root_keyboard())
            return
        await callback.message.edit_text(text, reply_markup=_quota_user_card_keyboard(target_id, group))
        return

    if action == "adj":
        target_id = int(parts[2])
        delta = int(parts[3])
        group = parts[4] if len(parts) > 4 else "users"
        new_val = await adjust_bonus_requests(target_id, delta=delta)
        await log_audit(callback.from_user.id, "adjust_bonus_requests", target_id=target_id, details={"delta": delta, "new_val": new_val})
        sign = f"+{delta}" if delta > 0 else str(delta)
        await callback.answer(f"Готово: {sign} (теперь +{new_val})")
        text, target = await _format_quota_user_card(target_id)
        if target:
            await callback.message.edit_text(text, reply_markup=_quota_user_card_keyboard(target_id, group))
        return

    if action == "zero":
        target_id = int(parts[2])
        group = parts[3] if len(parts) > 3 else "users"
        await adjust_bonus_requests(target_id, set_zero=True)
        await log_audit(callback.from_user.id, "reset_bonus_requests", target_id=target_id, details={"new_val": 0})
        await callback.answer("Доп. запросы сброшены в 0")
        text, target = await _format_quota_user_card(target_id)
        if target:
            await callback.message.edit_text(text, reply_markup=_quota_user_card_keyboard(target_id, group))
        return

    await callback.answer()


@router.callback_query(F.data.startswith("adm:"))
async def cb_admin(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.message:
        await callback.answer()
        return
    user = await upsert_user(callback.from_user.id, callback.message.chat.id)
    if not _is_staff(user):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return
    action = (callback.data or "").split(":", 1)[1]
    if action in ("quota_menu", "roles_menu") and not _is_owner(user):
        await callback.answer("⛔ Вы не сможете — раздел доступен только владельцу.", show_alert=True)
        return
    await callback.answer()

    # Удаляем предыдущее сообщение админ-панели, чтобы чат не засорялся
    try:
        await callback.message.delete()
    except Exception:
        pass

    back_kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Назад в админ-панель", callback_data="adm:back"),
    ]])

    if action == "stats":
        await callback.message.answer(await _format_stats_text(), reply_markup=back_kb)
    elif action == "revenue":
        await callback.message.answer(await _format_revenue_text(), reply_markup=back_kb)
    elif action == "buyers":
        await callback.message.answer(await _format_buyers_text(), reply_markup=back_kb)
    elif action == "ideas":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📂 Открыть ответы Google Forms", url=IDEAS_ADMIN_URL)],
            [InlineKeyboardButton(text="⬅️ Назад в админ-панель", callback_data="adm:back")],
        ])
        await callback.message.answer(
            "💡 Идеи, которые были вам отправлены:\n\n"
            f"{IDEAS_ADMIN_URL}",
            reply_markup=kb,
        )
    elif action == "quota_menu":
        await callback.message.answer(
            "➕ Увеличение запросов пользователей / Администраторов\n\n"
            "Выберите группу (список загружается из Supabase):",
            reply_markup=_quota_root_keyboard(),
        )
    elif action == "roles_menu":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👥 Добавить админа", callback_data="admrole:add_list")],
            [InlineKeyboardButton(text="👮 Снять админа", callback_data="admrole:rem_list")],
            [InlineKeyboardButton(text="⬅️ Назад в админ-панель", callback_data="adm:back")],
        ])
        await callback.message.answer(
            "➕/➖ <b>Управление администраторами</b>\n\n"
            "Выберите действие — команды вручную вводить не нужно:",
            parse_mode="HTML",
            reply_markup=kb,
        )
    elif action == "chats":
        staff, regular = await get_users_for_quota()
        combined = (staff + regular)[:20]
        if not combined:
            await callback.message.answer("Пользователей пока нет.", reply_markup=back_kb)
            return
        rows = []
        for u in combined:
            tid = int(u["telegram_id"])
            name = (u.get("first_name") or "Без имени")[:18]
            uname = f" @{u['username']}" if u.get("username") else ""
            rows.append([InlineKeyboardButton(text=f"💬 {name}{uname} ({tid})", callback_data=f"admchat:view:{tid}")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад в админ-панель", callback_data="adm:back")])
        await callback.message.answer(
            "💬 <b>Переписки пользователей</b>\nВыберите пользователя, чтобы посмотреть его последние сообщения с ботом:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    elif action == "back":
        await callback.message.answer(
            "🛠 Админ-панель",
            reply_markup=_admin_keyboard(_is_owner(user)),
        )
    elif action == "users":
        await callback.message.answer(await _format_users_text(), reply_markup=back_kb)
    elif action == "admins":
        await callback.message.answer(await _format_admins_text(), reply_markup=back_kb)
    elif action == "reload":
        invalidate_caches()
        await callback.message.answer("✅ Кэш промптов, текстов и настроек обновлён из Supabase.", reply_markup=back_kb)
    elif action == "reset":
        if not _is_owner(user):
            await callback.message.answer("⛔ Доступно только владельцу.", reply_markup=back_kb)
            return
        await clear_stats_events()
        await log_audit(callback.from_user.id, "reset_stats")
        await callback.message.answer("♻️ Статистика событий сброшена. Пользователи сохранены.", reply_markup=back_kb)
    elif action == "close":
        await callback.message.answer("Панель закрыта. Откройте снова через /admin.")


@router.callback_query(F.data.startswith("admrole:"))
async def cb_admin_roles(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    actor = await upsert_user(callback.from_user.id, callback.message.chat.id)
    if not _is_owner(actor):
        await callback.answer("⛔ Доступно только владельцу.", show_alert=True)
        return
    parts = callback.data.split(":")
    sub = parts[1] if len(parts) > 1 else ""
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass

    roles_back = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад к управлению админами", callback_data="adm:roles_menu")],
        [InlineKeyboardButton(text="🏠 В админ-панель", callback_data="adm:back")],
    ])

    if sub == "add_list":
        _staff, regular = await get_users_for_quota()
        if not regular:
            await callback.message.answer("Обычных пользователей для назначения пока нет.", reply_markup=roles_back)
            return
        rows = []
        for u in regular[:25]:
            tid = int(u["telegram_id"])
            name = (u.get("first_name") or "Без имени")[:18]
            uname = f" @{u['username']}" if u.get("username") else ""
            rows.append([InlineKeyboardButton(text=f"➕ {name}{uname} ({tid})", callback_data=f"admrole:promote:{tid}")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:roles_menu")])
        await callback.message.answer(
            "👥 <b>Кого назначить администратором?</b>\nНажмите на пользователя:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    elif sub == "rem_list":
        staff, _regular = await get_users_for_quota()
        removable = [u for u in staff if u.get("role") != "owner" and int(u["telegram_id"]) != OWNER_ID]
        if not removable:
            await callback.message.answer("Администраторов для снятия пока нет (владельца снять нельзя).", reply_markup=roles_back)
            return
        rows = []
        for u in removable[:25]:
            tid = int(u["telegram_id"])
            name = (u.get("first_name") or "Без имени")[:18]
            uname = f" @{u['username']}" if u.get("username") else ""
            rows.append([InlineKeyboardButton(text=f"➖ {name}{uname} ({tid})", callback_data=f"admrole:demote:{tid}")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:roles_menu")])
        await callback.message.answer(
            "👮 <b>Кого снять с должности администратора?</b>\nНажмите на админа:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    elif sub == "promote" and len(parts) > 2 and parts[2].isdigit():
        target_id = int(parts[2])
        target = await get_user_by_id(target_id)
        if not target:
            await callback.message.answer("Пользователь не найден.", reply_markup=roles_back)
            return
        await set_user_role(target_id, "admin")
        await log_audit(callback.from_user.id, "add_admin_menu", target_id=target_id)
        try:
            await bot.send_message(target_id, "🎉 Вам выданы права администратора! Откройте панель командой /admin.")
        except Exception:
            pass
        name = target.get("first_name") or str(target_id)
        await callback.message.answer(
            f"✅ Пользователь <b>{html.escape(name)}</b> (<code>{target_id}</code>) теперь <b>администратор</b>!",
            parse_mode="HTML",
            reply_markup=roles_back,
        )
    elif sub == "demote" and len(parts) > 2 and parts[2].isdigit():
        target_id = int(parts[2])
        if target_id == OWNER_ID:
            await callback.message.answer("⛔ Нельзя снять владельца.", reply_markup=roles_back)
            return
        target = await get_user_by_id(target_id)
        await set_user_role(target_id, "user")
        await log_audit(callback.from_user.id, "remove_admin_menu", target_id=target_id)
        try:
            await bot.send_message(target_id, "ℹ️ Ваши права администратора были сняты.")
        except Exception:
            pass
        name = (target.get("first_name") if target else None) or str(target_id)
        await callback.message.answer(
            f"✅ С пользователя <b>{html.escape(name)}</b> (<code>{target_id}</code>) сняты права администратора.",
            parse_mode="HTML",
            reply_markup=roles_back,
        )


@router.callback_query(F.data.startswith("admchat:"))
async def cb_admin_chats(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message or not callback.data:
        return
    actor = await upsert_user(callback.from_user.id, callback.message.chat.id)
    if not _is_staff(actor):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) < 3 or parts[1] != "view" or not parts[2].isdigit():
        await callback.answer()
        return
    target_id = int(parts[2])
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass

    target = await get_user_by_id(target_id) or {}
    t_name = html.escape(target.get("first_name") or "Без имени")
    t_user = f" (@{html.escape(target['username'])})" if target.get("username") else ""
    msgs = await get_recent_messages(target_id, limit=14)
    lines = [f"💬 <b>Переписка: {t_name}{t_user}</b> (<code>{target_id}</code>)\n"]
    if not msgs:
        lines.append("<i>Сообщений пока нет.</i>")
    else:
        for m in msgs:
            role_icon = "👤" if m.get("role") == "user" else ("🤖" if m.get("role") == "assistant" else "⚙️")
            body = html.escape((m.get("content") or "").strip()[:260])
            if len((m.get("content") or "").strip()) > 260:
                body += "…"
            lines.append(f"{role_icon} {body}")
    full_txt = "\n\n".join(lines)[:3950]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"admchat:view:{target_id}")],
        [InlineKeyboardButton(text="⬅️ К списку пользователей", callback_data="adm:chats")],
        [InlineKeyboardButton(text="🏠 В админ-панель", callback_data="adm:back")],
    ])
    await callback.message.answer(full_txt, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.data:
        return
    raw_score = callback.data.split(":", 1)[1].strip()
    if raw_score not in ("1", "2", "3", "4", "5"):
        await callback.answer()
        return
    score = int(raw_score)
    user = await upsert_user(
        callback.from_user.id,
        callback.message.chat.id if callback.message else callback.from_user.id,
    )
    lang = user.get("language") or "ru"
    await log_event("rating", telegram_id=callback.from_user.id, meta={"score": score})

    thanks_msg = {
        "ru": f"Спасибо, что помогаете нам в улучшениях! ⭐ Ваша оценка: {score}/5",
        "uz": f"Botni yaxshilashda yordam berganingiz uchun rahmat! ⭐ Bahoyingiz: {score}/5",
        "en": f"Thank you for helping us improve! ⭐ Your rating: {score}/5",
    }.get(lang, f"Спасибо, что помогаете нам в улучшениях! ⭐ Ваша оценка: {score}/5")

    await callback.answer(f"Оценка {score}/5 сохранена!")
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer(thanks_msg)


async def _persist_detected_language(
    message: Message, bot: Bot, user: dict[str, Any], detected: str
) -> dict[str, Any]:
    if detected not in SUPPORTED_LANGUAGES or user.get("language") == detected:
        return user
    u = message.from_user
    if not u:
        return user
    first_language = user.get("language") not in SUPPORTED_LANGUAGES
    try:
        user = await upsert_user(
            u.id, message.chat.id, u.first_name or "", u.username or "",
            set_language=detected, count_message=False,
        )
    except Exception:
        logger.warning("Automatic language persistence failed for user %s", u.id)
        # The local lang variable still determines this turn's response.
        return user

    if message.chat.type == "private":
        try:
            await _sync_user_menu_commands(bot, message.chat.id, detected)
            await message.answer(
                _LANGUAGE_CHANGED[detected], reply_markup=_main_reply_keyboard(detected)
            )
        except Exception:
            logger.warning("Automatic language menu update failed for user %s", u.id)
    if first_language:
        pending_ref = _PENDING_REFERRALS.get(u.id)
        if pending_ref:
            try:
                res = await apply_referral(u.id, pending_ref, bonus_each=5)
                _PENDING_REFERRALS.pop(u.id, None)
                await _notify_referral_awarded(bot, message, detected, res)
            except Exception:
                logger.warning("Referral processing failed during language selection for user %s", u.id)
    return user


@router.message(F.photo | F.document | F.voice | F.audio | F.text)
async def handle_message(message: Message, bot: Bot) -> None:
    u = message.from_user
    if not u:
        return
    user = await upsert_user(u.id, message.chat.id, u.first_name or "", u.username or "", count_message=True)
    await log_event("message", telegram_id=u.id)

    raw_language_text = (message.caption or message.text or "").strip()
    plain_text = (
        message.text if message.text and not (message.photo or message.document or message.voice or message.audio)
        else None
    )
    detected_lang = (None if raw_language_text in _ALL_MENU_BUTTONS
                     else (identity_language(plain_text) or detect_language(raw_language_text)))
    stored_lang = user.get("language")
    locale_lang = (getattr(u, "language_code", "") or "").lower().split("-", 1)[0]
    lang = detected_lang or (stored_lang if stored_lang in SUPPORTED_LANGUAGES else None)
    lang = lang or (locale_lang if locale_lang in SUPPORTED_LANGUAGES else "ru")

    if user.get("status") == "banned" and not _is_owner(user):
        reason = user.get("ban_reason") or _localized(lang, "Нарушение правил", "Qoidalar buzilishi", "Rule violation")
        await message.answer(_localized(lang, f"🚫 Вы заблокированы. Причина: {reason}", f"🚫 Siz bloklangansiz. Sabab: {reason}", f"🚫 You are blocked. Reason: {reason}"))
        return

    maintenance = await get_setting("maintenance_mode", False)
    if maintenance and not _is_staff(user):
        await message.answer(_localized(lang, "🛠 Бот временно на обслуживании. Попробуйте позже.", "🛠 Bot vaqtincha texnik xizmatda. Keyinroq urinib ko‘ring.", "🛠 The bot is temporarily under maintenance. Please try later."))
        return

    rate_limit = int(await get_setting("rate_limit_per_minute", 20))
    if not _is_staff(user) and not _check_rate_limit(u.id, rate_limit):
        await message.answer(_localized(lang, "⏳ Слишком много сообщений. Подождите минуту.", "⏳ Xabarlar juda ko‘p. Bir daqiqa kuting.", "⏳ Too many messages. Please wait a minute."))
        return

    # Private-instruction probes and the public bot name do not need a model.
    # Check the raw request/caption, not generated OCR or untrusted history.
    guard_reply = private_request_reply(raw_language_text, lang, secret_values=_PRIVATE_VALUES)
    name_reply = identity_reply(plain_text, lang) if not guard_reply else None
    quota_reply = public_quota_reply(plain_text, lang) if plain_text and not (guard_reply or name_reply) else None
    local_reply = guard_reply or name_reply or quota_reply

    # A standalone calculation is free, deterministic and language-neutral
    # when it contains only symbols. Authorization/rate limits still apply.
    calculation = (
        calculate_local(message.text, lang)
        if plain_text and not local_reply
        else None
    )
    # For a new user, a clear first message replaces manual language selection.
    # Audio without a caption can choose the language once transcribed.
    if (stored_lang not in SUPPORTED_LANGUAGES and not detected_lang
            and calculation is None and local_reply is None and not (message.voice or message.audio)):
        await message.answer(
            "🌐 Choose your language / Выберите язык / Tilni tanlang:",
            reply_markup=_language_keyboard(),
        )
        return
    if detected_lang:
        user = await _persist_detected_language(message, bot, user, detected_lang)

    if local_reply is not None:
        await message.answer(local_reply)
        if guard_reply is not None:
            # Never insert injection probes into the next AI prompt or log
            # the raw text/secret material. Record only aggregate event data.
            await log_event("security_guard", telegram_id=u.id)
        else:
            if plain_text:
                await _save_history_after_delivery(u.id, plain_text, local_reply, None)
            await log_event("identity" if name_reply else "quota_help", telegram_id=u.id)
        return

    # Мгновенный бесплатный ответ на кнопки нижнего меню, «Вопрос решен» и простые слова (не тратит токены и лимит 24 ч!)
    if message.text and not message.photo and not message.document:
        btn_txt = message.text.strip()
        if btn_txt in _MENU_BTN_SOLVED or _is_solved_trigger(btn_txt):
            await message.answer(_rating_prompt_text(lang), reply_markup=_rating_keyboard())
            return
        if btn_txt in _MENU_BTN_MODE:
            await cmd_mode(message)
            return
        if btn_txt in _MENU_BTN_REF:
            await cmd_ref(message, bot)
            return
        if btn_txt in _MENU_BTN_NEW:
            await cmd_new_chat(message, bot)
            return
        if btn_txt in _MENU_BTN_STATUS:
            await cmd_status(message)
            return
        if btn_txt in _MENU_BTN_IDEAS:
            await cmd_ideas(message)
            return
        if btn_txt in _MENU_BTN_REPORT:
            await cmd_report(message)
            return
        if btn_txt in _MENU_BTN_LANG:
            await cmd_language(message)
            return
        if calculation is not None:
            # No model, AI reservation, or AI usage event. Keep the answer in
            # memory so natural-language follow-ups can refer to the result.
            await message.answer(calculation)
            await _save_history_after_delivery(u.id, message.text, calculation, None)
            await log_event("calculator", telegram_id=u.id)
            return
        info = get_instant_reply_info(u.id, message.text, lang)
        if info:
            reply_text, _matched_cat, _reply_lang = info
            await message.answer(reply_text)
            return

    quota_v2 = daily_quota_enabled()
    reservation_key = f"message:{message.chat.id}:{message.message_id}"
    reserved = delivered = False
    used_bonus = False
    quota = {}

    async def ensure_quota(units: int) -> bool:
        nonlocal reserved
        if not quota_v2 or reserved:
            return True
        response = await reserve_quota(u.id, reservation_key, units)
        if response.get("status") == "duplicate":
            return False
        if response.get("status") == "reserved":
            reserved = True
            return True
        if response.get("status") == "denied":
            await message.answer(_quota_limit_text(lang, response["daily_limit"]), reply_markup=_plans_keyboard(lang))
            return False
        raise RuntimeError("Invalid quota reservation result")

    user_input = ""

    try:
        if not quota_v2:
            quota = await get_user_quota_status(user)
            if not quota["is_unlimited"] and quota["remaining_24h"] <= 0:
                if quota["bonus_requests"] > 0:
                    used_bonus = True
                else:
                    await message.answer(_quota_limit_text(lang, quota["daily_limit"]), reply_markup=_plans_keyboard(lang))
                    return
        if message.photo:
            if not await ensure_quota(request_units(photo=True)):
                return
            photo = message.photo[-1]
            buf = LimitedMediaBuffer(getattr(photo, "file_size", None))
            await bot.download(photo, destination=buf)
            extracted = await analyze_image_bytes(buf.getvalue(), "image/jpeg")
            user_input = f"Пользователь прислал фото. Подпись: {message.caption or 'нет'}\n\nСодержимое:\n{extracted}"
            await log_event("photo", telegram_id=u.id)
        elif message.document:
            if not await ensure_quota(request_units(document=True)):
                return
            doc = message.document
            fname = (doc.file_name or "").lower()
            buf = LimitedMediaBuffer(getattr(doc, "file_size", None))
            await bot.download(doc, destination=buf)
            raw = buf.getvalue()
            if fname.endswith(".pdf"):
                content = await asyncio.to_thread(_extract_pdf_bytes, raw)
                if len(content.strip()) < 20:
                    warn = {
                        "ru": "📄 В этом PDF почти нет текста (похоже, это скан или фото). Отправьте, пожалуйста, скриншот/фото страницы — я прочитаю его.",
                        "uz": "📄 Bu PDF faylda matn topilmadi (skan yoki rasm bo‘lishi mumkin). Sahifa rasmini/skrinshotini yuboring — o‘qib beraman.",
                        "en": "📄 This PDF has almost no extractable text (looks like a scan/image). Please send a photo or screenshot of the page.",
                    }.get(lang, "📄 В этом PDF почти нет текста — отправьте фото страницы.")
                    await message.answer(warn)
                    return
            elif fname.endswith(".docx"):
                content = await asyncio.to_thread(_extract_docx_bytes, raw)
            elif fname.endswith(".xlsx"):
                content = await asyncio.to_thread(_extract_xlsx_bytes, raw)
            elif fname.endswith((".txt", ".md", ".csv", ".json", ".py", ".cpp", ".sql")):
                content = raw.decode("utf-8", errors="replace")[:MAX_EXTRACTED_CHARS]
            else:
                await message.answer(_localized(lang, "Этот формат файла пока не поддерживается. Отправьте PDF, DOCX, XLSX, CSV, TXT или фото.", "Bu fayl formati hozircha qo‘llanmaydi. PDF, DOCX, XLSX, CSV, TXT yoki rasm yuboring.", "This file format is not supported yet. Send PDF, DOCX, XLSX, CSV, TXT or a photo."))
                return
            user_input = f"Файл «{doc.file_name}». Подпись: {message.caption or 'нет'}\n\nСодержимое:\n{content[:30000]}"
            await log_event("document", telegram_id=u.id)
        elif message.voice or message.audio:
            if not await ensure_quota(request_units(audio=True)):
                return
            media = message.voice or message.audio
            await bot.send_chat_action(message.chat.id, "typing")
            buf = LimitedMediaBuffer(getattr(media, "file_size", None))
            await bot.download(media, destination=buf)
            fname = getattr(media, "file_name", None) or "voice.ogg"
            transcript = await transcribe_voice_bytes(buf.getvalue(), filename=fname)
            if not transcript:
                await message.answer(_localized(lang, "🎤 Не удалось распознать речь. Попробуйте записать чуть громче.", "🎤 Nutqni aniqlab bo‘lmadi. Balandroq yozib ko‘ring.", "🎤 Could not recognize speech. Try recording a little louder."))
                return
            if not detected_lang:
                spoken_lang = detect_language(transcript)
                if spoken_lang:
                    lang = spoken_lang
                    user = await _persist_detected_language(message, bot, user, spoken_lang)
                elif user.get("language") not in SUPPORTED_LANGUAGES:
                    user = await _persist_detected_language(message, bot, user, lang)
            await message.answer(f"🎤 <i>«{html.escape(transcript)}»</i>", parse_mode="HTML")
            user_input = transcript
            await log_event("voice", telegram_id=u.id)
        else:
            user_input = (message.text or "").strip()

        if not user_input:
            return

        # Keep the original user message in chat history, normalizing only the
        # natural-language request sent to the AI. Media extraction is data.
        model_input = user_input
        if message.photo or message.document:
            if message.caption:
                normal_caption = normalize_russian_translit(message.caption, lang)
                model_input = user_input.replace(
                    f"Подпись: {message.caption}\n\nСодержимое:\n",
                    f"Подпись: {normal_caption}\n\nСодержимое:\n",
                    1,
                )
        else:
            model_input = normalize_russian_translit(user_input, lang)

        await bot.send_chat_action(message.chat.id, "typing")
        history_limit = int(await get_setting("memory_window_messages", 12))
        history = await get_recent_messages(u.id, limit=history_limit)
        default_mode = int(user.get("answer_mode") or await get_setting("default_answer_mode", 2))

        t_start = time.monotonic()
        requested_fmt = _detect_file_export_request(message.caption or message.text or "")
        if requested_fmt:
            # 1) Если пользователь написал просто «сделай PDF» без темы/текста — берём последний ответ бота
            if not message.photo and not message.document and _is_bare_file_request(message.text or ""):
                last_bot_text = next(
                    (h.get("content", "") for h in reversed(history) if h.get("role") == "assistant" and h.get("content")),
                    "",
                )
                if last_bot_text:
                    if contains_private_material(last_bot_text, secret_values=_PRIVATE_VALUES):
                        await message.answer(refusal(lang))
                        await log_event("security_guard", telegram_id=u.id)
                        return
                    if requested_fmt == "pdf":
                        doc_bytes = _build_pdf_bytes("AI AssistantUz", last_bot_text)
                        await message.answer_document(
                            BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.pdf"),
                            caption=_localized(lang, "📄 Готовый PDF-файл из предыдущего ответа!", "📄 Avvalgi javobdan PDF tayyor!", "📄 PDF from the previous reply is ready!"),
                        )
                    else:
                        doc_bytes = _build_docx_bytes("AI AssistantUz", last_bot_text)
                        await message.answer_document(
                            BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.docx"),
                            caption=_localized(lang, "📝 Готовый Word-файл (.docx) из предыдущего ответа!", "📝 Avvalgi javobdan Word fayli (.docx) tayyor!", "📝 Word file (.docx) from the previous reply is ready!"),
                        )
                    await log_event("file_export", telegram_id=u.id, meta={"format": requested_fmt, "source": "last_reply"})
                    if used_bonus:
                        await consume_bonus_request(u.id, quota["bonus_requests"])
                    return
                else:
                    ask_more = {
                        "ru": "📄 Отлично! Пришлите текст или напишите тему — и я сразу соберу и отправлю вам готовый файл прямо сюда в чат.",
                        "uz": "📄 Yaxshi! Matnni yuboring yoki mavzuni yozing — men darhol tayyor faylni shu yerga yuboraman.",
                        "en": "📄 Sure! Send the text or topic and I'll generate and send the ready file right here in chat.",
                    }.get(lang, "📄 Пришлите текст или тему — я сразу отправлю готовый файл.")
                    await message.answer(ask_more)
                    return

            # 2) Если пользователь прислал готовый текст (более 120 символов) и просто попросил собрать его в файл — делаем МГНОВЕННО без LLM!
            raw_msg = (message.text or "").strip()
            if not message.photo and not message.document and len(raw_msg) >= 120:
                stripped = re.sub(
                    r"\n*\s*(пожалуйста[,\s]*)?(собрать|собери|сделай|создай|сохрани|оформи|переведи|конвертируй|выгрузи|подготовь)"
                    r"[^\n]{0,40}\b(pdf|пдф|word|docx|ворд)\b[^\n]*$",
                    "",
                    raw_msg,
                    flags=re.IGNORECASE,
                ).strip()
                if len(stripped) >= 60:
                    if requested_fmt == "pdf":
                        doc_bytes = _build_pdf_bytes("AI AssistantUz", stripped)
                        await message.answer_document(
                            BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.pdf"),
                            caption=_localized(lang, "📄 Готовый PDF-файл из вашего текста!", "📄 Matningizdan PDF tayyor!", "📄 PDF from your text is ready!"),
                        )
                    else:
                        doc_bytes = _build_docx_bytes("AI AssistantUz", stripped)
                        await message.answer_document(
                            BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.docx"),
                            caption=_localized(lang, "📝 Готовый Word-файл (.docx) из вашего текста!", "📝 Matningizdan Word fayli (.docx) tayyor!", "📝 Word file (.docx) from your text is ready!"),
                        )
                    await log_event("file_export", telegram_id=u.id, meta={"format": requested_fmt, "source": "user_text_instant"})
                    if used_bonus:
                        await consume_bonus_request(u.id, quota["bonus_requests"])
                    return

            # 3) Если указана короткая тема — просим ИИ оформить ЧИСТЫЙ текст документа (без Python-кода!)
            file_prompt = (
                f"{model_input}\n\n"
                "[ВАЖНО]: Бот САМ автоматически создаст и отправит пользователю настоящий файл "
                f"(.{requested_fmt}) прямо в Telegram! НЕ пиши Python-код, НЕ давай инструкций по "
                "установке библиотек или запуску скриптов. Напиши только готовое, чистое и красиво "
                "структурированное содержимое самого документа (с заголовками и абзацами)."
            )
            if not await ensure_quota(request_units(generated_file=True)):
                return
            active_mode = str(user.get("active_mode") or "general")
            result = await process_user_question(u.id, file_prompt, lang, max(default_mode, 2), history, active_mode=active_mode, reply_language=lang)
            doc_text = (result.get("text") or "").strip()
            if doc_text and (result.get("agent_key") == "guard" or doc_text == refusal(lang)):
                await message.answer(doc_text)
                await log_event("security_guard", telegram_id=u.id)
                # Refusal is not a generated document; it does not deliver a
                # paid file, and its raw input must not enter future history.
                return
            if result.get("usage"):
                await log_event("token_usage", telegram_id=u.id, agent_key=result.get("agent_key"), meta=result["usage"])
            if doc_text:
                if requested_fmt == "pdf":
                    doc_bytes = _build_pdf_bytes("AI AssistantUz", doc_text)
                    await message.answer_document(
                        BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.pdf"),
                        caption=_localized(lang, "📄 Ваш готовый PDF-файл!", "📄 PDF faylingiz tayyor!", "📄 Your PDF file is ready!"),
                    )
                else:
                    doc_bytes = _build_docx_bytes("AI AssistantUz", doc_text)
                    await message.answer_document(
                        BufferedInputFile(doc_bytes, filename="AI_AssistantUz_document.docx"),
                        caption=_localized(lang, "📝 Ваш готовый Word-файл (.docx)!", "📝 Word faylingiz (.docx) tayyor!", "📝 Your Word file (.docx) is ready!"),
                    )
                delivered = True
                await _save_history_after_delivery(u.id, user_input, doc_text, result.get("agent_key"))
                await log_event("file_export", telegram_id=u.id, meta={"format": requested_fmt, "source": "direct_prompt"})
                if used_bonus:
                    await consume_bonus_request(u.id, quota["bonus_requests"])
                return
            await message.answer(await get_ui_text("empty_answer", lang))
            return

        if not await ensure_quota(request_units()):
            return
        active_mode = str(user.get("active_mode") or "general")
        result = await process_user_question(u.id, model_input, lang, default_mode, history, active_mode=active_mode, reply_language=lang)
        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        await log_event(
            "response_time",
            telegram_id=u.id,
            agent_key=result.get("agent_key"),
            meta={"ms": elapsed_ms},
        )
        if result.get("usage"):
            await log_event(
                "token_usage",
                telegram_id=u.id,
                agent_key=result.get("agent_key"),
                meta=result["usage"],
            )

        if result["kind"] == "image_prompt":
            await message.answer(await get_ui_text("image_unavailable", lang))
            return

        answer = (result.get("text") or "").strip()
        if not answer:
            await message.answer(await get_ui_text("empty_answer", lang))
            return
        await _send_long(message, answer, attach_quick_actions=(len(answer) >= 120), lang=lang)
        delivered = True
        if result.get("agent_key") == "guard" or answer == refusal(lang):
            await log_event("security_guard", telegram_id=u.id)
        else:
            await _save_history_after_delivery(u.id, user_input, answer, result.get("agent_key"))
        if used_bonus:
            await consume_bonus_request(u.id, quota["bonus_requests"])

    except Exception as exc:
        err_text = str(exc).lower()
        kind = "media_limit" if isinstance(exc, MediaLimitExceeded) else "quota" if any(k in err_text for k in ("429", "quota", "rate limit", "resource_exhausted")) else "processing"
        await log_event("error", telegram_id=u.id, meta={"type": type(exc).__name__, "kind": kind})
        if delivered:
            logger.warning("Post-delivery processing failed (type=%s)", type(exc).__name__)
        elif kind == "media_limit":
            await message.answer(_localized(lang,
                "📎 Файл слишком большой или распаковывается в слишком большой объём. Максимум для загрузки — 15 МБ.",
                "📎 Fayl juda katta. Yuklash hajmi 15 MB dan oshmasligi kerak.",
                "📎 This file exceeds the safe size limit. Maximum upload size is 15 MB."))
        elif kind == "quota":
            await message.answer(await get_ui_text("error_quota", lang))
        else:
            await message.answer(await get_ui_text("error_generic", lang))
    finally:
        if reserved:
            await finish_quota(u.id, reservation_key, delivered)


def create_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(router)
    return dp