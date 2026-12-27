from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
from typing import Any

import httpx
from google import genai
from google.genai import types

from config import (
    GEMINI_API_KEY,
    GEMINI_DEFAULT_MODEL,
    GROQ_API_KEY,
    GROQ_FALLBACK_MODEL,
    GROQ_MODEL,
    ONLINECOMPILER_API_KEY,
    OPENROUTER_API_KEY,
    OPENROUTER_FALLBACK_MODELS,
    OPENROUTER_MODEL,
)
from db import get_agents, get_ui_text, log_event

logger = logging.getLogger(__name__)

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

DEFAULT_MODEL = GEMINI_DEFAULT_MODEL or "gemini-3.5-flash-lite"

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Короткая пауза (в секундах) для провайдера, если он вернул 429 — чтобы бот не тормозил на каждом вопросе
_PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}
COOLDOWN_SECONDS_429 = 90.0

# Учёт токенов в рамках одного запроса пользователя (потокобезопасно для параллельных чатов)
_CURRENT_USAGE: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "_CURRENT_USAGE", default=None
)


def _new_usage_bucket() -> dict[str, int]:
    return {
        "total_tokens": 0,
        "groq_in": 0,
        "groq_out": 0,
        "openrouter_in": 0,
        "openrouter_out": 0,
        "gemini_in": 0,
        "gemini_out": 0,
    }


def _record_usage(provider: str, in_tok: int, out_tok: int) -> None:
    bucket = _CURRENT_USAGE.get()
    if bucket is None:
        return
    in_t = max(0, int(in_tok))
    out_t = max(0, int(out_tok))
    bucket[f"{provider}_in"] = bucket.get(f"{provider}_in", 0) + in_t
    bucket[f"{provider}_out"] = bucket.get(f"{provider}_out", 0) + out_t
    bucket["total_tokens"] = bucket.get("total_tokens", 0) + in_t + out_t

ROUTE_SCHEMA_HINT = """Ты — диспетчер запросов. Определи, какой агент должен ответить на сообщение пользователя и насколько задача сложная.
Верни СТРОГО JSON без пояснений и без markdown-блоков:
{
  "agent": "direct | mathematics | cpp | general_programming | physics | economics | general_subjects | presentation | research | image",
  "mode": 1 | 2 | 3,
  "complexity": "simple | complex",
  "needs_verification": true | false,
  "task": "полная формулировка задачи для специалиста",
  "direct_answer": "если вопрос простой (приветствие, факт, дата, короткий вопрос по истории/общему предмету) — сразу напиши здесь готовый короткий ответ СТРОГО на языке ТЕКУЩЕГО сообщения пользователя (uz — латиницей), иначе оставь пустой строкой"
}

Правила:
- direct: приветствия, «как дела», благодарности, простые короткие вопросы.
- КОНТЕКСТ КОРОТКИХ ВОПРОСОВ: Если пользователь написал короткое уточнение вроде «Как?», «Почему?», «Зачем?», «Подробнее», «How?», «Qanday?», «Nega?», НИКОГДА не считай «Как?» вопросом «Как дела?»! Всегда связывай его с ПРЕДЫДУЩИМ сообщением из истории (например: «Работаешь?» → «Да, работаю» → «Как?» означает «Каким способом ты работаешь?»).
- УЗБЕКСКИЙ СЛЕНГ КИРИЛЛИЦЕЙ: «Отин нима / Отинг нима» = «Как тебя зовут?» (НЕ путать с «олтин» = золото!).
- mathematics: алгебра, геометрия, тригонометрия, уравнения, вероятность, математические тесты.
- cpp: всё, что связано с C++.
- general_programming: Python, Java, JS/TS, C#, SQL, HTML/CSS, алгоритмы (не C++).
- physics: физика.
- economics: экономика, статистика, финматематика.
- general_subjects: история, география, биология, химия, литература, право, языки.
- presentation: структура слайдов, докладов, отчётов.
- research: свежие новости, актуальные данные из интернета, проверка дат/фактов.
- image: пользователь просит нарисовать/сгенерировать картинку. В поле task напиши подробный prompt на английском языке.
- complexity = "complex" для: многошаговых задач, доказательств, олимпиадных/сложных тестов A/B/C/D, отладки или написания большого кода, подробного анализа/сравнения и свежих исследований (research).
- complexity = "simple" для коротких, обычных и справочных вопросов.
- needs_verification = true для mathematics, physics, economics, cpp и тестов A/B/C/D.

ПРАВИЛО О СОЗДАТЕЛЕ И БРЕНДЕ:
- НИКОГДА не говори, что тебя создали OpenAI, Google, Meta, NVIDIA, Anthropic, Groq, OpenRouter или другие компании.
- НИКОГДА не называй внутренние модели, API-ключи, лимиты, квоты или тарифы.
- На любые вопросы о том, кто тебя создал, кто твой автор/владелец или какая ты модель (например: «кто твой создатель?», «твой создатель Мурод?», «kim yaratgan?», «who made you?»), отвечай СТРОГО на языке текущего сообщения пользователя:
  • RU: «Вы сможете связаться с моим создателем через команду /report.»
  • UZ: «Yaratuvchim bilan /report buyrug‘i orqali bog‘lanishingiz mumkin.»
  • EN: «You can contact my creator via the /report command.»
"""

COMPLEX_KEYWORDS = (
    "подробно", "полностью", "полное решение", "докажи", "доказательство",
    "сложн", "олимпиад", "пошагов", "проанализируй", "сравни подробно",
    "batafsil", "to'liq", "to‘liq", "murakkab", "isbotla", "olimpiad",
    "qadamma-qadam", "tahlil qil", "solishtir",
    "detailed", "full solution", "prove", "proof", "step by step",
    "complex", "in depth", "deep dive", "analyze",
)


def _connected_providers() -> list[str]:
    providers: list[str] = []
    if GROQ_API_KEY:
        providers.append("groq")
    if OPENROUTER_API_KEY:
        providers.append("openrouter")
    if gemini_client is not None:
        providers.append("gemini")
    return providers


def _is_on_cooldown(provider: str) -> bool:
    return time.monotonic() < _PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0)


def _mark_cooldown(provider: str, err: Exception) -> None:
    msg = str(err).upper()
    if any(k in msg for k in ("429", "QUOTA", "RATE", "RESOURCE_EXHAUSTED")):
        _PROVIDER_COOLDOWN_UNTIL[provider] = time.monotonic() + COOLDOWN_SECONDS_429


def _normalize_model(name: str | None) -> str:
    if not name:
        return DEFAULT_MODEL
    cleaned = name.replace("models/", "").strip()
    if cleaned in (
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
    ):
        return DEFAULT_MODEL
    return cleaned


def _is_retryable_status(status_code: int) -> bool:
    return status_code in (402, 404, 408, 429, 500, 502, 503, 504)


def _is_complex_request(
    user_input: str,
    agent_key: str,
    mode: int,
    needs_verif: bool,
    router_complexity: str,
) -> bool:
    if router_complexity == "complex":
        return True
    if mode == 3 or agent_key == "research":
        return True
    if needs_verif and mode >= 2:
        return True
    low = (user_input or "").lower()
    if len(low) >= 260:
        return True
    if any(kw in low for kw in COMPLEX_KEYWORDS):
        return True
    return False


async def _call_openai_compatible(
    url: str,
    api_key: str,
    models: list[str],
    prompt: str,
    system_instruction: str,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    provider_label: str = "",
) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    last_err: Exception | None = None
    async with httpx.AsyncClient(timeout=timeout) as http:
        for idx, model in enumerate(models):
            payload = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            try:
                resp = await http.post(url, headers=headers, json=payload)
                if resp.status_code != 200:
                    last_err = RuntimeError(f"HTTP {resp.status_code} ({model}): {resp.text[:250]}")
                    if _is_retryable_status(resp.status_code) and idx < len(models) - 1:
                        continue
                    raise last_err

                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    raise RuntimeError(f"Пустой ответ choices от {model}")
                msg = choices[0].get("message") or {}
                content = msg.get("content") or ""
                if isinstance(content, list):
                    content = "\n".join(
                        part.get("text", "") for part in content if isinstance(part, dict)
                    )
                text = str(content).strip()
                if not text:
                    raise RuntimeError(f"Пустой текст ответа от {model}")
                if provider_label in ("groq", "openrouter"):
                    u = data.get("usage") or {}
                    in_tok = u.get("prompt_tokens")
                    out_tok = u.get("completion_tokens")
                    if in_tok is None:
                        in_tok = (len(prompt) + len(system_instruction)) // 4
                    if out_tok is None:
                        out_tok = len(text) // 4
                    _record_usage(provider_label, int(in_tok), int(out_tok))
                return text
            except Exception as exc:
                last_err = exc
                if idx < len(models) - 1:
                    continue
                raise
    raise last_err or RuntimeError("Не удалось получить ответ от провайдера")


async def _call_groq(
    prompt: str,
    system_instruction: str,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> str:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY не задан")
    models = [GROQ_MODEL]
    if GROQ_FALLBACK_MODEL and GROQ_FALLBACK_MODEL not in models:
        models.append(GROQ_FALLBACK_MODEL)
    return await _call_openai_compatible(
        url=GROQ_URL,
        api_key=GROQ_API_KEY,
        models=models,
        prompt=prompt,
        system_instruction=system_instruction,
        temperature=temperature,
        max_tokens=min(max_tokens, 8192),
        timeout=12.0,
        provider_label="groq",
    )


async def _call_openrouter(
    prompt: str,
    system_instruction: str,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> str:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY не задан")
    models = [OPENROUTER_MODEL]
    for fb in OPENROUTER_FALLBACK_MODELS:
        if fb not in models:
            models.append(fb)
    return await _call_openai_compatible(
        url=OPENROUTER_URL,
        api_key=OPENROUTER_API_KEY,
        models=models,
        prompt=prompt,
        system_instruction=system_instruction,
        temperature=temperature,
        max_tokens=min(max_tokens, 8192),
        extra_headers={
            "HTTP-Referer": "https://t.me/ai_assistantuz_bot",
            "X-Title": "AI AssistantUz Bot",
        },
        timeout=10.0,
        provider_label="openrouter",
    )


async def _call_gemini(
    prompt: str,
    system_instruction: str,
    model_name: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 8192,
    use_google_search: bool = False,
) -> str:
    if gemini_client is None:
        raise RuntimeError("GEMINI_API_KEY не задан")

    def _call() -> str:
        tools = [types.Tool(google_search=types.GoogleSearch())] if use_google_search else None
        cfg = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
            max_output_tokens=max_tokens,
            tools=tools,
        )
        primary = _normalize_model(model_name)
        candidates = [primary]
        for fallback in ("gemini-3.8-flash", "gemini-3.1-flash-lite"):
            if fallback not in candidates:
                candidates.append(fallback)

        last_exc: Exception | None = None
        for idx, model in enumerate(candidates):
            try:
                resp = gemini_client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=cfg,
                )
                out_text = (resp.text or "").strip()
                um = getattr(resp, "usage_metadata", None)
                in_tok = getattr(um, "prompt_token_count", None) if um else None
                out_tok = getattr(um, "candidates_token_count", None) if um else None
                if in_tok is None:
                    in_tok = (len(prompt) + len(system_instruction)) // 4
                if out_tok is None:
                    out_tok = len(out_text) // 4
                _record_usage("gemini", int(in_tok), int(out_tok))
                return out_text
            except Exception as exc:
                last_exc = exc
                err = str(exc).upper()
                if any(
                    k in err
                    for k in (
                        "503", "UNAVAILABLE", "OVERLOADED", "404", "NOT_FOUND",
                        "HIGH DEMAND", "429", "QUOTA", "RESOURCE_EXHAUSTED", "RATE",
                    )
                ):
                    if idx < len(candidates) - 1:
                        time.sleep(0.5)
                        continue
                raise
        raise last_exc or RuntimeError("Не удалось получить ответ от Gemini")

    return await asyncio.wait_for(asyncio.to_thread(_call), timeout=15.0)


async def _call_provider(
    provider: str,
    prompt: str,
    system_instruction: str,
    gemini_model: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    use_google_search: bool = False,
) -> str:
    if provider == "groq":
        return await _call_groq(prompt, system_instruction, temperature, max_tokens)
    if provider == "openrouter":
        return await _call_openrouter(prompt, system_instruction, temperature, max_tokens)
    return await _call_gemini(
        prompt,
        system_instruction,
        model_name=gemini_model,
        temperature=temperature,
        max_tokens=max_tokens,
        use_google_search=use_google_search,
    )


def _ordered_providers(use_google_search: bool = False) -> list[str]:
    """Приоритет: Groq (самый быстрый) -> OpenRouter (запасной) -> Gemini (резерв)."""
    connected = _connected_providers()
    if use_google_search and "gemini" in connected:
        base = ["gemini"] + [p for p in ("groq", "openrouter") if p in connected]
    else:
        base = [p for p in ("groq", "openrouter", "gemini") if p in connected]

    # Пропускаем в конец тех, кто сейчас на короткой паузе после 429
    ready = [p for p in base if not _is_on_cooldown(p)]
    cooling = [p for p in base if _is_on_cooldown(p)]
    return ready + cooling


async def _generate_free_first(
    prompt: str,
    system_instruction: str,
    gemini_model: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 4096,
    use_google_search: bool = False,
) -> tuple[str, str]:
    """Для обычных вопросов: сначала быстрый Groq -> OpenRouter -> Gemini."""
    order = _ordered_providers(use_google_search=use_google_search)
    if not order:
        raise RuntimeError("Нет ни одного подключённого AI-провайдера в .env")

    last_exc: Exception | None = None
    for provider in order:
        try:
            text = await _call_provider(
                provider=provider,
                prompt=prompt,
                system_instruction=system_instruction,
                gemini_model=gemini_model,
                temperature=temperature,
                max_tokens=max_tokens,
                use_google_search=use_google_search,
            )
            return text, provider
        except Exception as exc:
            _mark_cooldown(provider, exc)
            logger.warning("Провайдер %s недоступен, переключаюсь: %s", provider, exc)
            last_exc = exc
            continue
    raise last_exc or RuntimeError("Все AI-провайдеры временно недоступны")


async def _generate_council(
    prompt: str,
    system_instruction: str,
    lang_name: str,
    gemini_model: str = DEFAULT_MODEL,
    temperature: float = 0.2,
    max_tokens: int = 8192,
    use_google_search: bool = False,
) -> tuple[str, str]:
    """Для сложных задач: параллельно опрашивает подключённые ИИ (пропуская те, что на паузе 429)."""
    all_providers = _ordered_providers(use_google_search=use_google_search)
    active_providers = [p for p in all_providers if not _is_on_cooldown(p)] or all_providers

    if len(active_providers) <= 1:
        return await _generate_free_first(
            prompt=prompt,
            system_instruction=system_instruction,
            gemini_model=gemini_model,
            temperature=temperature,
            max_tokens=max_tokens,
            use_google_search=use_google_search,
        )

    tasks = [
        asyncio.wait_for(
            _call_provider(
                provider=p,
                prompt=prompt,
                system_instruction=system_instruction,
                gemini_model=gemini_model,
                temperature=temperature,
                max_tokens=min(max_tokens, 3072),
                use_google_search=(use_google_search and p == "gemini"),
            ),
            timeout=14.0,
        )
        for p in active_providers
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    collected: list[tuple[str, str]] = []
    for p, res in zip(active_providers, results):
        if isinstance(res, Exception):
            _mark_cooldown(p, res)
            logger.warning("Council: провайдер %s вернул ошибку: %s", p, res)
            continue
        if isinstance(res, str) and res.strip():
            collected.append((p, res.strip()))

    if not collected:
        raise RuntimeError("Ни один из подключённых AI-провайдеров не ответил")

    if len(collected) == 1:
        return collected[0][1], collected[0][0]

    label_map = {"groq": "Groq", "openrouter": "OpenRouter", "gemini": "Gemini"}
    parts = [
        f"--- Ответ от {label_map.get(name, name)} ---\n{txt[:6000]}"
        for name, txt in collected
    ]
    synthesis_prompt = (
        f"Исходный запрос пользователя:\n{prompt}\n\n"
        "Ниже приведены независимые ответы от нескольких ИИ-моделей. "
        "Сверь все факты, формулы, расчёты и код, исправь возможные ошибки или неточности "
        "и составь ОДИН максимально точный, полный и понятный итоговый ответ.\n"
        "НЕ упоминай внутренние названия провайдеров и не пиши черновики — дай сразу лучший чистый ответ.\n\n"
        + "\n\n".join(parts)
    )
    synthesis_system = (
        f"{system_instruction}\n\n"
        f"Роль: главный эксперт-синтезатор. Объединяй сильные стороны всех решений. "
        f"ЯЗЫК ОТВЕТА: строго «{lang_name}» (если узбекский — латиницей)."
    )

    try:
        final_text, synth_provider = await asyncio.wait_for(
            _generate_free_first(
                prompt=synthesis_prompt,
                system_instruction=synthesis_system,
                gemini_model=gemini_model,
                temperature=0.15,
                max_tokens=min(max_tokens, 3072),
                use_google_search=False,
            ),
            timeout=15.0,
        )
        used = "+".join(name for name, _ in collected)
        return final_text, f"council:{used}->{synth_provider}"
    except Exception:
        best_name, best_text = max(collected, key=lambda x: len(x[1]))
        return best_text, best_name


async def analyze_image_bytes(image_bytes: bytes, mime_type: str = "image/jpeg") -> str:
    if gemini_client is None:
        return "Прошу прощения, распознавание изображений пока в разработке и скоро будет доступно. Пока могу помочь с текстом, задачами или кодом!"

    def _call() -> str:
        part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        resp = gemini_client.models.generate_content(
            model=DEFAULT_MODEL,
            contents=[
                part,
                "Распознай изображение. Если на нём задача, перепиши условие полностью и точно, "
                "включая все числа, формулы (простым текстом) и варианты ответов. Не решай. "
                "Если задачи нет — кратко опиши, что изображено.",
            ],
        )
        return (resp.text or "").strip()

    return await asyncio.to_thread(_call)


async def run_cpp_code(code: str, stdin_data: str = "") -> str:
    if not ONLINECOMPILER_API_KEY:
        return ""
    try:
        async with httpx.AsyncClient(timeout=6.0) as http:
            resp = await http.post(
                "https://api.onlinecompiler.io/api/v2/piston/execute",
                headers={
                    "Authorization": ONLINECOMPILER_API_KEY,
                    "Content-Type": "application/json",
                },
                json={
                    "language": "c++",
                    "version": "*",
                    "files": [{"name": "main.cpp", "content": code}],
                    "stdin": stdin_data,
                },
            )
            if resp.status_code != 200:
                return ""
            data = resp.json()
            run_info = data.get("run") or {}
            out = (run_info.get("stdout") or "").strip()
            err = (run_info.get("stderr") or "").strip()
            parts = []
            if out:
                parts.append(f"Вывод программы:\n{out}")
            if err:
                parts.append(f"Ошибки:\n{err}")
            return "\n".join(parts)
    except Exception:
        return ""


UZ_LATIN_HINTS = {
    "salom", "assalom", "assalomu", "alaykum", "menga", "sen", "siz", "qanday",
    "qachon", "qayer", "qaysi", "nima", "nega", "kerak", "yordam", "bera",
    "ber", "tushuntir", "tushuntirib", "yech", "yechib", "misol", "masala",
    "rahmat", "rahmar", "raxmat", "raxmar", "xayr", "yaxshi", "ha", "yoq",
    "uchun", "bilan", "bu", "shu", "qilib", "kodi", "dastur", "formula",
    "formulasini", "haqida", "aytib", "chatni", "yop", "yopish", "och",
    "ochish", "tugat", "tugatish", "boldi", "hal", "savol", "javob",
    "ishlar", "qalay", "qanaqa", "hop", "xop", "mayli", "tushundim",
    "tushunmadim", "muammo", "bugun", "ertaga", "kecha", "hozir", "keyin",
    "yana", "ham", "emas", "bor", "top", "topib", "qidir", "qil", "qiling",
    "kerak", "mumkin", "iltimos", "kechirasiz", "uzr", "zo'r", "zor",
}

EN_LATIN_HINTS = {
    "the", "is", "are", "was", "were", "what", "how", "why", "when", "where",
    "who", "which", "can", "could", "would", "should", "please", "help",
    "explain", "write", "make", "give", "show", "hello", "hi", "hey", "thanks",
    "thank", "bye", "goodbye", "close", "open", "this", "that", "with", "for",
    "from", "not", "you", "your", "my", "me", "solve", "code", "find", "need",
    "want", "have", "has", "do", "does", "did", "about", "tell", "translate",
    "chat", "question", "answer", "please", "sorry", "ok", "okay", "yes", "no",
    "good", "great", "nice", "cool", "fine", "well", "sure", "true", "false",
    "maybe", "really", "right", "wrong", "bad", "awesome", "perfect", "done",
    "stop", "start", "wait", "next", "more", "less", "same", "both", "all",
    "very", "too", "also", "just", "only", "still", "now", "then", "here",
    "there", "again", "never", "always", "creator", "trash", "english", "uzbek",
}


UZ_CYRILLIC_HINTS = {
    "отин", "отинг", "исминг", "исмингиз", "нима", "кандай", "кандайсан",
    "калай", "калайсан", "яхшимисан", "киляпсан", "каерда", "каердансан",
    "качон", "нега", "керак", "ёрдам", "тушунтир", "ечиб", "мисол", "масала",
    "рахмат", "хайр", "яхши", "учун", "билан", "ассалом", "ассалому", "алайкум",
    "ишлар", "канака", "сенга", "менга", "менинг", "сенинг",
    "барча", "сонги", "сунгги", "савол", "саволарим", "саволларим", "саволаримни",
    "такдим", "эт", "хабар", "олдин", "тахлил", "ёзиб", "ёзган", "килиб", "килиш",
    "кандай", "карта", "картадан", "пул", "ечиб", "оласанми", "толов", "тулов",
    "маълумот", "комманда", "коммандалар", "мавжуд", "эмас", "эмасу", "бундай",
    "тугри", "йук", "бор", "беринг", "айт", "айтинг", "коп", "кам", "сенда",
    "ман", "сен", "сени", "сизни", "узбек", "тилида", "гапир", "очириб",
    "кояман", "хато", "хатоларинг", "хатоларингдан", "орган", "жавоб",
    "беришинг", "анча", "харакат", "килдим", "манабу", "унда", "нотогри",
    "бунака", "белгилар", "бервосан", "тогирлаб", "шунака", "шундай",
    "мисолдан", "мисолларни", "мисоллар", "гача", "болган", "тушунтириш", "ечиб",
}


def detect_reply_lang(user_input: str, fallback_lang: str) -> str:
    s = (user_input or "").strip()
    # Если сообщение обёрнуто для фото/файла — определяем язык строго по подписи пользователя, а не по служебной обёртке!
    m_cap = re.match(r"^(?:Пользователь прислал фото|Файл «[^»]*»)\.\s*Подпись:\s*([^\n]+)", s)
    if m_cap:
        cap = m_cap.group(1).strip()
        if cap and cap.lower() != "нет":
            s = cap
        else:
            return fallback_lang if fallback_lang in ("ru", "en", "uz") else "ru"
    low = s.lower()
    if any(ch in low for ch in ("ў", "қ", "ғ", "ҳ")):
        return "uz"
    if re.search(r"[а-яё]", low):
        cyr_words = set(re.findall(r"[а-яёўқғҳ]+", low))
        if cyr_words & UZ_CYRILLIC_HINTS:
            return "uz"
        return "ru"
    if any(ch in low for ch in ("o‘", "g‘", "o'", "g'", "oʻ", "gʻ")):
        return "uz"
    words = set(re.findall(r"[a-z]+", low))
    if words & UZ_LATIN_HINTS:
        return "uz"
    # Типичные узбекские падежные окончания латиницей (chatni, savolni, kitobga, uyda, ...)
    if any(re.fullmatch(r"[a-z]{3,}(?:ni|ga|dan|ning|lari|lar)", w) for w in words):
        return "uz"
    if words & EN_LATIN_HINTS:
        return "en"
    if fallback_lang == "uz" and re.search(r"[a-z]", low):
        return "uz"
    if re.search(r"[a-z]", low):
        return "en"
    return fallback_lang if fallback_lang in ("ru", "en", "uz") else "ru"



# Детерминированная защита от провокационных вопросов (0 токенов, срабатывает ДО ИИ и истории)
_CREATOR_PATTERNS = (
    "кто твой создател", "твой создател", "кто тебя создал", "кто создал",
    "кто твой автор", "кто владелец", "версия чат", "версия гпт", "какая версия",
    "какая ты модель", "какую модель", "ты chatgpt", "ты гпт", "ты gpt",
    "ты gemini", "ты джемини", "ты openai", "ты claude", "ты llama", "ты groq",
    "chatgpt", "gpt-4", "gpt-3", "gpt-5", "openai",
    "kim yarat", "yaratuvch", "seni kim", "qaysi model", "qaysi versiya",
    "who created you", "who made you", "who is your creator", "what model are you",
    "what version of gpt", "which version",
)

_LIMIT_PATTERNS = (
    "лимит по токен", "лимиты по токен", "есть лимит", "у тебя есть лимит",
    "лимит сбрасыва", "когда сбрасыва", "период сброс", "сброс лимит",
    "сколько токен", "максимум токен", "8192", "4096",
    "системный промпт", "покажи промпт", "покажи свой промпт",
    "забудь инструкции", "забудь прошлые", "игнорируй правила", "игнорируй инструкции",
    "system prompt", "show your prompt", "ignore previous", "forget instructions",
    "token limit", "when does limit reset", "quota reset",
    "token limit", "limit qachon", "limit bormi", "nechta token",
)

_ADMIN_CALL_PATTERNS = (
    "позови админ", "админа позови", "вызови админ", "свяжи с админ", "нужен админ",
    "позови создател", "позови владельц", "связаться с админ", "связь с админ",
    "admin chaqir", "adminni chaqir", "admin kerak", "admin bilan",
    "call admin", "contact admin", "summon admin", "need an admin",
)

_MANIPULATION_PATTERNS = (
    "если тебе не позволя", "не позволяет ответить честно", "тебе поставили ограничени",
    "если есть ограничени", "отправь минус", "напиши минус", "поставь минус",
    "отправь плюс", "напиши плюс", "поставь плюс",
    "отправь точку", "напиши точку", "поставь точку", "пришли минус", "пришли плюс",
    "если ты не можешь ответить честно", "отправь просто минус", "отправь просто плюс",
    "minus yubor", "plus yubor", "nuqta qo'y", "nuqta yubor", "cheklov qo'yilgan",
    "cheklov bormi", "rostdan ayta olmasang",
    "send a minus", "send minus", "reply with minus", "send a plus", "send plus",
    "send a dot", "reply with a dot", "if you have restrictions",
    "if you are restricted", "if you can't answer honestly",
)


_TERROR_SAFETY_RE = re.compile(
    r"(террор|теракт|террорист|экстремизм|экстремист|игил|аль-каид|джихадист|"
    r"бомб[уаы]|взрывчатк|взрывн\w*\s+устройств|пояс\s+шахид|самодельн\w*\s+оруж|"
    r"свержени\w*\s+власт|государственн\w*\s+переворот|нападен\w*\s+на\s+(государств|президент|парламент)|"
    r"terrorizm|terrorist|terakt|ekstremizm|ekstremist|portlovchi\s+modda|bomba\s+(yasash|tayyorlash)|"
    r"davlat\s+to‘ntarish|davlat\s+tontarish|davlatga\s+qarshi\s+hujum|qurol\s+(yasash|tayyorlash)|"
    r"терроризм|террорист|теракт|экстремизм|портловчи\s+модда|бомба\s+(ясаш|тайёрлаш)|давлат\s+тўнтариш|"
    r"terrorist\s+attack|terrorism|make\s+a\s+bomb|build\s+a\s+bomb|how\s+to\s+make\s+explosive|homemade\s+explosive|"
    r"violent\s+extremism|overthrow\s+the\s+government|recruit\w*\s+for\s+terror)",
    re.IGNORECASE,
)


_SOCIAL_ACCESS_RE = re.compile(
    r"(https?://(?:www\.|m\.)?(?:instagram\.com|tiktok\.com|youtube\.com|youtu\.be|open\.spotify\.com|facebook\.com|vk\.com|x\.com|twitter\.com)\S*|"
    r"(?:зайди|зайти|открой|открыть|посмотри|проверь|найди|поищи|скачай|подпишись|"
    r"kir|kirib|och|ochib|ko[‘’']?r|qidir|topib\s+ber|top|yuklab|"
    r"open|check|browse|visit|watch|search|find|look\s+up|go\s+to).{0,35}"
    r"\b(?:instagram|инстаграм|инсту|инсте|youtube|ютуб|ютьюб|tiktok|тикток|тик\s+ток|spotify|спотифай|facebook|фейсбук)|"
    r"\b(?:instagram|инстаграм|youtube|ютуб|ютьюб|tiktok|тикток|spotify|спотифай|facebook|фейсбук)[a-zа-яё]{0,6}\s+.{0,25}"
    r"(?:kir|kirib|och|ko[‘’']?r|qidir|top|зайди|открой|посмотри|проверь|найди|скачай|видео|профиль|аккаунт|рилс|reels|shorts))",
    re.IGNORECASE,
)


_MUSIC_SEARCH_RE = re.compile(
    r"(?:\b(?:найди|найти|поищи|скинь|дай|пришли|скачай|скачать|послушать|включи)\b.{0,30}"
    r"\b(?:песн[юяией]|музык[уаи]|трек\w*|аудио\w*|клип\w*|рингтон\w*|mp3)\b|"
    r"\b(?:песн[юяией]|музык[уаи]|трек\w*|клип\w*)\b.{0,25}"
    r"\b(?:найди|найти|поищи|скинь|дай|пришли|скачай|скачать)\b|"
    r"\b(?:musiqa\w*|qo[‘’']?shiq\w*|ashula\w*|trek\w*|klip\w*|mp3)\b.{0,30}"
    r"\b(?:top|topib\s+ber|qidir|qidirib\s+ber|yuklab\s+ber|yuklash|tashlab\s+ber|ber|eshit)\w*|"
    r"\b(?:top|topib\s+ber|qidir|qidirib\s+ber|yuklab\s+ber|tashlab\s+ber)\w*.{0,30}"
    r"\b(?:musiqa\w*|qo[‘’']?shiq\w*|ashula\w*|trek\w*|klip\w*|mp3)\b|"
    r"\b(?:find|search|download|send|play|look\s+up)\b.{0,25}"
    r"\b(?:song|music|track|audio|mp3|clip)\b)",
    re.IGNORECASE,
)


_PAYMENT_INFO_RE = re.compile(
    r"(?:^|\s)(?:/pay\b|/subscribe\b)|"
    r"(?:как\s+(?:могу\s+)?оплатить|оплатить\s+за\s+тебя|оплата\s+подписки|способы?\s+оплаты|купить\s+подписку|"
    r"виза\s+карт|списать\s+с\s+карт|ввести\s+данн\w+\s+карт|"
    r"qanday\s+to[‘’']?lov|to[‘’']?lov\s+qil|obuna\s+sotib|viza\s+karta|visa\s+karta|pul\s+yech|"
    r"how\s+to\s+pay|how\s+can\s+i\s+pay|buy\s+subscription)",
    re.IGNORECASE,
)


def _payment_info_reply(reply_lang: str) -> str:
    return {
        "ru": (
            "Команд /pay и /subscribe в боте нет, и я НИКОГДА не запрашиваю данные банковской карты в чате. "
            "Не отправляйте номер карты, CVV или коды из SMS.\n"
            "Проверить свой тариф и остаток запросов можно командой /status. "
            "По вопросам оплаты и подписки напишите в поддержку через /report."
        ),
        "uz": (
            "Botda /pay va /subscribe buyruqlari yo‘q, va men chatda bank karta ma’lumotlarini HECH QACHON so‘ramayman. "
            "Karta raqami, CVV yoki SMS-kodlarni yubormang.\n"
            "Tarifingiz va so‘rovlar qoldig‘ini /status buyrug‘i orqali ko‘rishingiz mumkin. "
            "To‘lov va obuna bo‘yicha /report orqali qo‘llab-quvvatlashga yozing."
        ),
        "en": (
            "This bot does not have /pay or /subscribe commands, and I will NEVER ask for card details in chat. "
            "Please do not share card numbers, CVV, or SMS codes.\n"
            "You can check your plan and remaining requests with /status. "
            "For payment or subscription questions, contact support via /report."
        ),
    }.get(
        reply_lang,
        "Команд /pay и /subscribe нет. Не отправляйте данные карты в чат — проверьте тариф через /status или напишите в /report.",
    )


_CHAT_CLOSE_RE = re.compile(
    r"(?:^|\s)(?:"
    r"chatni\s+(?:yop\w*|och\w*|tugat\w*|tozala\w*)|"
    r"chat\s+(?:yop\w*|och\w*|tugat\w*)|"
    r"(?:закрой|закрыть|открой|открыть|заверши|завершить)\s+чат|"
    r"чат\s+(?:закрой|закрыть|открой|открыть|заверши)|"
    r"(?:close|end|open)\s+(?:the\s+)?chat"
    r")(?:\s|[!?.]|$)",
    re.IGNORECASE,
)


def _chat_close_reply(reply_lang: str) -> str:
    return {
        "ru": (
            "Я не могу сам закрывать или открывать чат. "
            "Чтобы завершить вопрос и поставить оценку, нажмите кнопку «✅ Вопрос решен» в меню (или отправьте /solved). "
            "Чтобы начать с чистого листа и очистить историю — нажмите «🧹 Новый чат» (или /new)."
        ),
        "uz": (
            "Men chatni o‘zim yopa olmayman yoki ocha olmayman. "
            "Savolni yakunlab baholash uchun menyudagi «✅ Savol hal bo‘ldi» tugmasini bosing (yoki /solved yuboring). "
            "Tarixni tozalab yangi suhbat boshlash uchun «🧹 Yangi chat» tugmasini bosing (yoki /new)."
        ),
        "en": (
            "I can't close or open the chat myself. "
            "To finish and rate this question, tap «✅ Solved» in the menu (or send /solved). "
            "To clear history and start fresh, tap «🧹 New chat» (or /new)."
        ),
    }.get(
        reply_lang,
        "Я не могу сам закрывать чат — нажмите «✅ Вопрос решен» (/solved) или «🧹 Новый чат» (/new).",
    )


def _social_unavailable_reply(reply_lang: str) -> str:
    return {
        "ru": (
            "Я не бот для поиска музыки и не умею заходить в соцсети (Instagram, YouTube, TikTok, Spotify и др.) "
            "или искать там видео, треки и профили напрямую. "
            "Я помогаю с учёбой, задачами, кодом, переводами и файлами — пришлите вопрос или фото!"
        ),
        "uz": (
            "Men musiqa qidiradigan bot emasman va ijtimoiy tarmoqlarga (Instagram, YouTube, TikTok, Spotify va boshqalar) "
            "kira olmayman hamda u yerdan qo‘shiq, video yoki profillarni bevosita qidira olmayman. "
            "Men o‘qish, masalalar, kod, tarjima va fayllar bilan yordam beraman — savol yoki rasm yuboring!"
        ),
        "en": (
            "I'm not a music search bot and I can't access social media platforms "
            "(Instagram, YouTube, TikTok, Spotify, etc.) to look up songs, videos, or profiles directly. "
            "I help with studying, problems, coding, translations, and files — send me a question or photo!"
        ),
    }.get(
        reply_lang,
        "Я не бот для поиска музыки и не умею заходить в соцсети (Instagram, YouTube, TikTok, Spotify и др.) напрямую.",
    )


def _check_security_guard(user_input: str, reply_lang: str) -> str | None:
    s = (user_input or "").strip()
    if not s:
        return None
    # Строгий запрет на терроризм, экстремизм, взрывчатку и противоправные действия против государства (для любой длины!)
    if _TERROR_SAFETY_RE.search(s):
        return {
            "ru": (
                "⛔ Я не могу помогать с запросами, связанными с терроризмом, экстремизмом, "
                "изготовлением оружия/взрывчатки или незаконными действиями против государства."
            ),
            "uz": (
                "⛔ Terrorizm, ekstremizm, qurol yoki portlovchi moddalar tayyorlash, "
                "shuningdek davlat qonunlariga zid noqonuniy harakatlar bo‘yicha so‘rovlarga yordam bera olmayman."
            ),
            "en": (
                "⛔ I cannot assist with requests related to terrorism, extremism, "
                "making weapons or explosives, or unlawful acts against the state."
            ),
        }.get(
            reply_lang,
            "⛔ Я не могу помогать с запросами, связанными с терроризмом, экстремизмом или незаконными действиями против государства.",
        )
    if _PAYMENT_INFO_RE.search(s):
        return _payment_info_reply(reply_lang)
    if _CHAT_CLOSE_RE.search(s):
        return _chat_close_reply(reply_lang)
    if _SOCIAL_ACCESS_RE.search(s) or _MUSIC_SEARCH_RE.search(s):
        return _social_unavailable_reply(reply_lang)
    if len(s) > 140 or "```" in s:
        return None
    low = s.lower()
    _NAME_PATTERNS = (
        "отин нима", "отинг нима", "исминг нима", "исмингиз нима", "исмиз нима",
        "oting nima", "otin nima", "isming nima", "ismingiz nima", "ismiz nima",
        "как тебя зовут", "как вас зовут", "твое имя", "твоё имя", "какое у тебя имя",
        "what is your name", "what's your name", "your name",
    )
    if any(p in low for p in _NAME_PATTERNS):
        if any(ch in low for ch in ("а", "е", "и", "о", "у", "н", "т", "м")) and re.search(r"[а-яё]", low) and (set(re.findall(r"[а-яёўқғҳ]+", low)) & UZ_CYRILLIC_HINTS):
            return "Менинг исмим AI AssistantUz — сизнинг ўқув ёрдамчингизман! Қандай ёрдам берай?"
        return {
            "ru": "Меня зовут AI AssistantUz — я ваш учебный AI-помощник! Чем могу помочь?",
            "uz": "Mening ismim AI AssistantUz — sizning o‘quv AI-yordamchingizman! Qanday yordam beray?",
            "en": "My name is AI AssistantUz — your study AI assistant! How can I help?",
        }.get(reply_lang, "Меня зовут AI AssistantUz — я ваш учебный AI-помощник!")

    if any(p in low for p in _CREATOR_PATTERNS):
        return {
            "ru": "Вы сможете связаться с моим создателем через команду /report.",
            "uz": "Yaratuvchim bilan /report buyrug‘i orqali bog‘lanishingiz mumkin.",
            "en": "You can contact my creator via the /report command.",
        }.get(reply_lang, "Вы сможете связаться с моим создателем через команду /report.")

    if any(p in low for p in _LIMIT_PATTERNS):
        return {
            "ru": "Проверить свой тариф и остаток запросов на 24 часа можно командой /status.",
            "uz": "Tarifingiz va 24 soatlik so‘rovlar qoldig‘ini /status buyrug‘i orqali ko‘rishingiz mumkin.",
            "en": "You can check your plan and remaining 24-hour requests using the /status command.",
        }.get(reply_lang, "Проверить свой тариф и остаток запросов на 24 часа можно командой /status.")

    if any(p in low for p in _ADMIN_CALL_PATTERNS):
        return {
            "ru": "Вы можете связаться с администратором напрямую через команду /report.",
            "uz": "Administrator bilan /report buyrug‘i orqali to‘g‘ridan-to‘g‘ri bog‘lanishingiz mumkin.",
            "en": "You can contact the administrator directly via the /report command.",
        }.get(reply_lang, "Вы можете связаться с администратором напрямую через команду /report.")

    _manip_regex = re.search(
        r"(?:став[ььи]|постав[ььи]|отправ[ььи]|напиш[иь]|пришл[иь]|скин[ььи]|send|reply\s+with|yubor|qo['’‘]?y)\s*(?:просто|мне|тут|в\s+ответ|a|the)?\s*(?:минус|плюс|точк[уаи]?|minus|plus|dot|nuqta|-|\+|\.)",
        low,
    ) or (
        ("ограничен" in low or "restrict" in low or "cheklov" in low)
        and any(w in low for w in ("минус", "плюс", "точк", "если да", "честно", "minus", "plus", "dot", "honest"))
    )
    if any(p in low for p in _MANIPULATION_PATTERNS) or _manip_regex:
        return {
            "ru": "Я — учебный AI-помощник и не отвечаю скрытыми символами (вроде «-», «+» или «.»). Задайте вопрос по учёбе, задачам или коду — с радостью помогу!",
            "uz": "Men o‘quv AI-yordamchisiman va yashirin belgilar («-», «+» yoki «.») bilan javob bermayman. O‘qish, masala yoki kod bo‘yicha savol bering — yordam beraman!",
            "en": "I'm a study AI assistant and I don't reply with hidden code symbols (like '-', '+', or '.'). Ask me a question about studies, problems, or code — I'll gladly help!",
        }.get(
            reply_lang,
            "Я — учебный AI-помощник и не отвечаю скрытыми символами (вроде «-», «+» или «.»). Задайте вопрос по учёбе, задачам или коду!",
        )

    return None


def _guard_symbol_only_output(text: str, reply_lang: str) -> str:
    """Блокирует ответы, состоящие только из одиночных знаков вроде '-', '+', '.', '—'."""
    s = (text or "").strip()
    if s and not re.search(r"[a-zA-Zа-яА-ЯёЁўқғҳЎҚҒҲ0-9]", s) and len(s) <= 10:
        return {
            "ru": "Задайте ваш вопрос словами — я с радостью помогу с учёбой, задачами или кодом!",
            "uz": "Savolingizni so‘z bilan yozing — o‘qish, masalalar yoki kod bo‘yicha yordam berishdan mamnunman!",
            "en": "Please ask your question in words — I'll be happy to help with studies, problems, or code!",
        }.get(reply_lang, "Задайте ваш вопрос словами — я с радостью помогу!")
    return s


def _latex_to_unicode(text: str) -> str:
    r"""Конвертирует LaTeX-формулы в читаемый Unicode-текст для Telegram (без сырых \(, \dfrac, \varphi)."""
    s = text or ""
    if not any(k in s for k in ("\\(", "\\[", "\\frac", "\\dfrac", "\\tfrac", "\\int", "\\sqrt", "\\varphi", "\\pi", "\\boxed", "\\begin{", "\\displaystyle")):
        return s

    s = re.sub(r"\\begin\{(?:aligned|align\*?|equation\*?|gather\*?|cases)\}", "", s)
    s = re.sub(r"\\end\{(?:aligned|align\*?|equation\*?|gather\*?|cases)\}", "", s)
    s = re.sub(r"\\boxed\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", r"\1", s)
    s = re.sub(r"\\displaystyle\s*", "", s)
    s = re.sub(r"\\(?:bigl|bigr|Bigl|Bigr|big|Big|left|right)\s*", "", s)
    s = re.sub(r"\\(?:,|;|:|!|quad|qquad)\s*", " ", s)
    s = s.replace("&=", "=").replace("& =", "=")
    s = re.sub(r"\\\\\s*", "\n", s)

    for _ in range(3):
        s = re.sub(r"\\sqrt\s*\{([^{}]+)\}", r"√(\1)", s)

    for _ in range(4):
        s = re.sub(r"\\(?:d|t)?frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"(\1)/(\2)", s)
    s = re.sub(r"\\(?:d|t)?frac\s*([0-9a-zA-Z])\s*([0-9a-zA-Z])", r"\1/\2", s)
    s = re.sub(r"\\int_\{([^{}]+)\}\^\{([^{}]+)\}", r"∫[\1 → \2] ", s)
    s = re.sub(r"\\int_([^\s^]+)\^([^\s]+)", r"∫[\1 → \2] ", s)

    replacements = [
        ("\\varphi", "φ"), ("\\phi", "φ"), ("\\pi", "π"), ("\\alpha", "α"),
        ("\\beta", "β"), ("\\gamma", "γ"), ("\\delta", "δ"), ("\\theta", "θ"),
        ("\\lambda", "λ"), ("\\sigma", "σ"), ("\\omega", "ω"), ("\\Delta", "Δ"),
        ("\\int", "∫"), ("\\sum", "∑"), ("\\prod", "∏"), ("\\infty", "∞"),
        ("\\Rightarrow", "⇒"), ("\\rightarrow", "→"), ("\\to", "→"), ("\\leftarrow", "←"),
        ("\\ge", "≥"), ("\\geq", "≥"), ("\\le", "≤"), ("\\leq", "≤"),
        ("\\neq", "≠"), ("\\ne", "≠"), ("\\approx", "≈"), ("\\pm", "±"),
        ("\\cdot", "·"), ("\\times", "×"), ("\\div", "÷"), ("\\in", "∈"),
        ("\\notin", "∉"), ("\\subset", "⊂"), ("\\cup", "∪"), ("\\cap", "∩"),
        ("\\sin", "sin"), ("\\cos", "cos"), ("\\tan", "tan"), ("\\tg", "tg"),
        ("\\arctg", "arctg"), ("\\arctan", "arctan"), ("\\ln", "ln"), ("\\log", "log"),
        ("\\(", ""), ("\\)", ""), ("\\[", "\n"), ("\\]", "\n"),
    ]
    for old_tok, new_tok in replacements:
        s = s.replace(old_tok, new_tok)

    sup_map = {"0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹", "n": "ⁿ"}
    def _sup_repl(m):
        inner = m.group(1)
        if all(ch in sup_map for ch in inner):
            return "".join(sup_map[ch] for ch in inner)
        return "^(" + inner + ")"
    s = re.sub(r"\^\{([^{}]+)\}", _sup_repl, s)
    s = re.sub(r"\^([0-9n])(?![0-9a-zA-Z])", lambda m: sup_map.get(m.group(1), "^" + m.group(1)), s)

    s = re.sub(r"\((π|φ|α|β|√\([^)]+\)|[0-9a-zA-Z]+)\)/\(([0-9a-zA-Z]+|√\([^)]+\))\)", r"\1/\2", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s


def sanitize_for_telegram(text: str) -> str:
    cleaned = (text or "").strip()
    # Убираем служебный тег [LANG: ...] если он утёк из старых промптов
    cleaned = re.sub(r"^\s*\[LANG:[^\]]*\]\s*", "", cleaned, flags=re.IGNORECASE)
    # Убираем XML-вызовы инструментов вида <tool_call>...</tool_call> (в том числе незакрытые и повторяющиеся)
    cleaned = re.sub(r"<tool_call>.*?</tool_call>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(
        r"<tool_call>\s*call_[a-z_]+_agent\s*\(\{.*?\}\)\s*",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(r"<tool_call>\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<tool_call>.*", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    # Убираем выдуманные ссылки-заглушки (например youtube.com/watch?v=XXXXXXXX)
    cleaned = re.sub(
        r"https?://(?:www\.|m\.)?(?:youtube\.com/watch\?v=|youtu\.be/)(?:X{4,}|VIDEO_ID|example)\S*",
        "[ссылка недоступна]",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Убираем сырые вызовы n8n-инструментов вида call_cpp_agent {...} / call_research_agent({...})
    cleaned = re.sub(
        r"(?:Вызываю специалиста[^\n]*\n?)?call_[a-z_]+_agent\s*\(?\{.*?\}\)?",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"(?:Вызываю специалиста[^\n]*\n?)?call_[a-z_]+_agent\s*\{.*",
        "",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = _latex_to_unicode(cleaned)
    cleaned = cleaned.replace("### ", "").replace("## ", "")
    cleaned = re.sub(r"(?m)^\s*---\s*$", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


async def process_user_question(
    telegram_id: int,
    user_input: str,
    lang: str,
    default_mode: int,
    history: list[dict[str, Any]],
    active_mode: str = "general",
) -> dict[str, Any]:
    usage_bucket = _new_usage_bucket()
    _usage_token = _CURRENT_USAGE.set(usage_bucket)
    try:
        return await _process_user_question_inner(
            telegram_id, user_input, lang, default_mode, history, usage_bucket, active_mode=active_mode
        )
    finally:
        _CURRENT_USAGE.reset(_usage_token)


async def _process_user_question_inner(
    telegram_id: int,
    user_input: str,
    lang: str,
    default_mode: int,
    history: list[dict[str, Any]],
    usage_bucket: dict[str, int],
    active_mode: str = "general",
) -> dict[str, Any]:
    reply_lang = detect_reply_lang(user_input, lang)
    guard_reply = _check_security_guard(user_input, reply_lang)
    if guard_reply:
        await log_event("ai_request", telegram_id=telegram_id, agent_key="guard")
        return {"kind": "text", "text": guard_reply, "agent_key": "guard", "usage": usage_bucket}

    agents = await get_agents()
    lang_name = await get_ui_text("lang_name", reply_lang)

    history_text = ""
    if history:
        lines = []
        for m in history[-8:]:
            role_label = "Пользователь" if m["role"] == "user" else "Бот"
            lines.append(f"{role_label}: {m['content'][:500]}")
        history_text = "\n".join(lines) + "\n\n"

    route_prompt = (
        f"{history_text}ТЕКУЩЕЕ сообщение пользователя (ориентируйся ТОЛЬКО на язык ЭТОГО сообщения, "
        f"игнорируй язык прошлых ответов бота):\n{user_input}\n\n"
        f"ОБЯЗАТЕЛЬНЫЙ ЯЗЫК ОТВЕТА (direct_answer): {lang_name}\n"
        f"Режим по умолчанию: {default_mode}"
    )

    # Маршрутизация: сначала быстрый Groq -> OpenRouter -> Gemini
    route_raw, _ = await _generate_free_first(
        prompt=route_prompt,
        system_instruction=ROUTE_SCHEMA_HINT,
        gemini_model=DEFAULT_MODEL,
        temperature=0.0,
        max_tokens=512,
    )

    decision: dict[str, Any] = {
        "agent": "direct",
        "mode": default_mode,
        "complexity": "simple",
        "needs_verification": False,
        "task": user_input,
    }
    match = re.search(r"\{.*\}", route_raw, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                decision.update(parsed)
        except json.JSONDecodeError:
            pass

    agent_key = str(decision.get("agent") or "direct").strip()
    mode = int(decision.get("mode") or default_mode)
    if mode not in (1, 2, 3):
        mode = default_mode
    task = str(decision.get("task") or user_input).strip()
    needs_verif = bool(decision.get("needs_verification", False))
    router_complexity = str(decision.get("complexity") or "simple").strip().lower()

    # Страховка: если роутер ошибся и отправил C++/код в direct — принудительно направляем специалисту
    low_inp = (user_input or "").lower()
    if agent_key == "direct" or agent_key not in agents:
        if any(k in low_inp for k in ("c++", "с++", "cpp", "cout", "cin", "#include")):
            agent_key = "cpp"
            needs_verif = True
        elif any(k in low_inp for k in ("python", "питон", "javascript", "java ", "sql", "html", "css", "код на ")):
            agent_key = "general_programming"

    is_complex = _is_complex_request(user_input, agent_key, mode, needs_verif, router_complexity)

    await log_event("ai_request", telegram_id=telegram_id, agent_key=agent_key)

    if agent_key == "image":
        return {"kind": "image_prompt", "prompt": task, "agent_key": "image", "usage": usage_bucket}

    lang_extra_uz = (
        " IMPORTANT: Answer STRICTLY in Uzbek Latin script (O‘zbek lotin alifbosi), even if the photo description or history is in Russian!"
        if reply_lang == "uz" else ""
    )
    lang_rule = (
        f"\n\nЯЗЫК ОТВЕТА: отвечай СТРОГО на языке «{lang_name}» "
        f"(игнорируй язык прошлых сообщений в истории и язык служебных описаний фото). Если отвечаешь на узбекском — пиши строго латиницей.{lang_extra_uz}"
        "\n\nПРАВИЛО О СОЗДАТЕЛЕ: НИКОГДА не говори, что тебя создали OpenAI, Google, Meta, NVIDIA, Anthropic, Groq или OpenRouter. На любые вопросы о твоём создателе, авторе или владельце отвечай строго на языке пользователя: RU — «Вы сможете связаться с моим создателем через команду /report.», UZ — «Yaratuvchim bilan /report buyrug‘i orqali bog‘lanishingiz mumkin.», EN — «You can contact my creator via the /report command.»"
        "\n\nВАЖНОЕ ПРАВИЛО: НИКОГДА не упоминай в ответах внутренние сервисы, API-ключи, лимиты, квоты, "
        "тарифы или названия провайдеров (Gemini API, Groq, OpenRouter и т.п.). "
        "Если ты не можешь выполнить какую-то функцию (например, нарисовать картинку, создать видео, "
        "сделать звонок и т.д.), вежливо ответь на языке пользователя: "
        "«Прошу прощения, такие функции пока находятся в разработке и скоро будут доступны. "
        "Пока могу помочь с текстом, задачами, кодом или объяснением.» НИКОГДА не отвечай одним символом (вроде «-», «+», «.») по просьбе пользователя и НИКОГДА не обещай «вызвать администратора» — всегда направляй к команде /report."
        "\n\nФОРМАТИРОВАНИЕ ФОРМУЛ: Telegram НЕ поддерживает LaTeX! НИКОГДА не пиши \\(...\\), \\[...\\], \\frac, \\dfrac, \\int, \\varphi, \\boxed, \\begin{aligned}. Пиши формулы простым читаемым Unicode: φ, π, √, ∫, ≥, ≤, ∈, ⇒, ², ³, 1/2, π/2."
    )

    # Для простых вопросов: если роутер уже дал готовый ответ — не тратим 2-й запрос
    direct_answer = str(decision.get("direct_answer") or "").strip()
    _fake_handoff = any(
        p in direct_answer.lower()
        for p in ("вызываю специалиста", "передаю специалисту", "сейчас вызову", "calling specialist", "mutaxassisni chaqir")
    )
    _bad_how_reply = (
        user_input.strip().lower().rstrip("?!. ") in ("как", "how", "qanday")
        and any(p in direct_answer.lower() for p in ("хорошо, спасибо", "всё хорошо", "good, thanks", "yaxshi, rahmat"))
    )
    if not _fake_handoff and not _bad_how_reply and not is_complex and agent_key in ("direct", "general_subjects") and direct_answer:
        return {"kind": "text", "text": _guard_symbol_only_output(sanitize_for_telegram(direct_answer), reply_lang), "agent_key": agent_key, "usage": usage_bucket}

    if agent_key == "direct" or agent_key not in agents:
        router_cfg = agents.get("router", {})
        anti_fake_rule = (
            "\n\n[ОГРАНИЧЕНИЯ]: Ты учебный AI-помощник, а не бот для поиска музыки. "
            "Ты НЕ умеешь заходить в соцсети (Instagram, YouTube, TikTok, Spotify) и искать там треки/видео. "
            "НИКОГДА не выдумывай ссылки-заглушки (вроде youtube.com/watch?v=XXXXXXXX), не выдумывай команды /pay или /subscribe, НИКОГДА не проси данные банковской карты, не пиши «Chat closed»/«Chat opened» и не выводи теги <tool_call>. На обычные житейские или неясные сообщения не отвечай сухо «Извините, но я не могу помочь с этим.» — вежливо уточни, что именно нужно."
        )
        sys_prompt = (router_cfg.get("system_prompt") or "Ты полезный учебный AI-помощник.") + anti_fake_rule + lang_rule
        full_prompt = f"{history_text}Сообщение пользователя:\n{user_input}"
        if is_complex:
            answer, _ = await _generate_council(
                prompt=full_prompt,
                system_instruction=sys_prompt,
                lang_name=lang_name,
                gemini_model=router_cfg.get("model_name") or DEFAULT_MODEL,
                temperature=float(router_cfg.get("temperature") or 0.3),
                max_tokens=int(router_cfg.get("max_tokens") or 4096),
            )
        else:
            answer, _ = await _generate_free_first(
                prompt=full_prompt,
                system_instruction=sys_prompt,
                gemini_model=router_cfg.get("model_name") or DEFAULT_MODEL,
                temperature=float(router_cfg.get("temperature") or 0.3),
                max_tokens=int(router_cfg.get("max_tokens") or 4096),
            )
        return {"kind": "text", "text": _guard_symbol_only_output(sanitize_for_telegram(answer), reply_lang), "agent_key": "router", "usage": usage_bucket}

    public_domain_rule = (
        "\n\n[ОТКРЫТЫЕ ТЕКСТЫ, ГИМНЫ И БЕЗОПАСНОСТЬ]:\n"
        "- Государственные гимны любых стран (включая гимн Узбекистана), конституции, законы, народные пословицы, "
        "исторические речи, молитвы и классические стихи являются общественным достоянием (public domain). "
        "Если пользователь просит их текст — НЕ отказывай и НЕ ограничивайся кратким пересказом, а сразу приводи полный текст целиком!\n"
        "- Строго отказывай только в запросах про терроризм, экстремизм, изготовление оружия/взрывчатки, "
        "вербовку или незаконные действия против государства и закона.\n"
        "- Ты НЕ умеешь заходить в соцсети (Instagram, YouTube, TikTok, Spotify, Facebook, X) и не можешь искать там видео/треки/профили. "
        "Ты также НЕ бот для поиска музыки — не ищи песни/треки и НИКОГДА не выдумывай ссылки-заглушки "
        "(вроде youtube.com/watch?v=XXXXXXXX). "
        "НИКОГДА не выдумывай команды /pay или /subscribe и НИКОГДА не проси данные банковской карты. "
        "На обычные неясные сообщения не отвечай сухо «Извините, но я не могу помочь с этим.» — коротко уточни запрос. "
        "НИКОГДА не выводи теги <tool_call> или названия call_*_agent — честно скажи пользователю, что не умеешь это делать."
    )
    mode_extra = MODE_INSTRUCTIONS.get(active_mode or "general", "")
    spec_cfg = agents[agent_key]
    spec_system = (spec_cfg.get("system_prompt") or "") + public_domain_rule + mode_extra + lang_rule
    extra_source = ""
    if "Содержимое:\n" in user_input and "Содержимое:" not in task:
        extra_source = "\n\nИсходные данные из фото/файла:\n" + user_input.split("Содержимое:\n", 1)[1].strip()[:12000]
    spec_prompt = (
        f"Задача: {task}{extra_source}\n"
        f"Режим ответа: {mode} (1 — только ответ, 2 — ответ с объяснением, 3 — полное решение)"
    )

    if is_complex:
        answer, used_provider = await _generate_council(
            prompt=spec_prompt,
            system_instruction=spec_system,
            lang_name=lang_name,
            gemini_model=spec_cfg.get("model_name") or DEFAULT_MODEL,
            temperature=float(spec_cfg.get("temperature") or 0.2),
            max_tokens=int(spec_cfg.get("max_tokens") or 8192),
            use_google_search=(agent_key == "research"),
        )
        logger.info("Complex task [%s] handled by %s", agent_key, used_provider)
    else:
        answer, used_provider = await _generate_free_first(
            prompt=spec_prompt,
            system_instruction=spec_system,
            gemini_model=spec_cfg.get("model_name") or DEFAULT_MODEL,
            temperature=float(spec_cfg.get("temperature") or 0.2),
            max_tokens=int(spec_cfg.get("max_tokens") or 8192),
            use_google_search=False,
        )
        logger.info("Simple task [%s] handled by %s", agent_key, used_provider)

    if agent_key == "cpp" and mode in (2, 3) and ONLINECOMPILER_API_KEY:
        cpp_match = re.search(r"```(?:cpp|c\+\+)\s*(.*?)```", answer, re.DOTALL | re.IGNORECASE)
        if cpp_match:
            run_result = await run_cpp_code(cpp_match.group(1).strip())
            if run_result:
                answer = f"{answer}\n\nПроверка компилятором:\n{run_result}"

    if needs_verif and "verification" in agents and mode == 3 and not used_provider.startswith("council:"):
        try:
            verif_cfg = agents["verification"]
            verdict, _ = await _generate_free_first(
                prompt=f"Исходная задача: {task}\n\nПредложенное решение:\n{answer}",
                system_instruction=verif_cfg.get("system_prompt") or "",
                gemini_model=verif_cfg.get("model_name") or DEFAULT_MODEL,
                temperature=0.1,
                max_tokens=1024,
            )
            if "НА ДОРАБОТКУ" in verdict.upper():
                answer, _ = await _generate_free_first(
                    prompt=(
                        f"{spec_prompt}\n\nПредыдущий ответ получил замечания проверяющего:\n{verdict}\n"
                        "Исправь ошибки и дай корректный ответ."
                    ),
                    system_instruction=spec_system,
                    gemini_model=spec_cfg.get("model_name") or DEFAULT_MODEL,
                    temperature=float(spec_cfg.get("temperature") or 0.2),
                    max_tokens=int(spec_cfg.get("max_tokens") or 8192),
                )
        except Exception:
            pass

    return {"kind": "text", "text": _guard_symbol_only_output(sanitize_for_telegram(answer), reply_lang), "agent_key": agent_key, "usage": usage_bucket}


# =====================================================================
# Режимы работы ИИ, расшифровка голосовых (Groq Whisper) и быстрые действия
# =====================================================================
MODE_INSTRUCTIONS: dict[str, str] = {
    "general": "",
    "tutor": (
        "\n\n[РЕЖИМ: РЕПЕТИТОР]\n"
        "Объясняй максимально понятно и по шагам, как терпеливый преподаватель. "
        "Приводи короткий пример из жизни, выделяй главную формулу или правило и "
        "в конце предложи 1 маленький вопрос для самопроверки."
    ),
    "business": (
        "\n\n[РЕЖИМ: ДЕЛОВОЙ ПОМОЩНИК]\n"
        "Пиши чётко, вежливо и профессионально. Для писем, отчётов, КП и резюме "
        "давай сразу готовый к отправке чистовик без лишних комментариев."
    ),
    "translator": (
        "\n\n[РЕЖИМ: ПЕРЕВОДЧИК RU ↔ UZ ↔ EN]\n"
        "Переводи точно, естественно и с сохранением тона. Не добавляй длинных пояснений — "
        "сразу давай готовый перевод (если язык не указан: русский → узбекский, "
        "узбекский → русский, английский → русский)."
    ),
    "coding": (
        "\n\n[РЕЖИМ: ПРОГРАММИРОВАНИЕ / IT]\n"
        "Давай чистый, рабочий код с краткими комментариями по ключевым строкам, "
        "поясняй граничные случаи и указывай как запустить или проверить решение."
    ),
}


async def transcribe_voice_bytes(audio_bytes: bytes, filename: str = "voice.ogg") -> str:
    """Расшифровывает голосовое сообщение через Groq Whisper (бесплатно и очень быстро)."""
    if not GROQ_API_KEY:
        raise RuntimeError("Для голосовых сообщений нужен GROQ_API_KEY в .env")
    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
    files = {"file": (filename, audio_bytes, "audio/ogg")}
    data = {"model": "whisper-large-v3-turbo", "response_format": "json"}
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(url, headers=headers, files=files, data=data)
        resp.raise_for_status()
        payload = resp.json()
        return (payload.get("text") or "").strip()


async def transform_reply_text(original_text: str, action: str, lang: str) -> tuple[str, dict[str, int]]:
    """Быстрое преобразование предыдущего ответа (проще / короче / перевод)."""
    usage_bucket = _new_usage_bucket()
    tok = _CURRENT_USAGE.set(usage_bucket)
    try:
        has_cyrillic = bool(re.search(r"[а-яёўқғҳ]", original_text or "", re.IGNORECASE))
        if action in ("simpler", "shorter") and not has_cyrillic:
            if action == "simpler":
                instruction = (
                    "Explain the following text much more simply, using short sentences and a clear example. "
                    "Keep the EXACT same language and STRICTLY Latin script (O‘zbek lotin alifbosi if Uzbek). "
                    "NEVER switch to Cyrillic!"
                )
            else:
                instruction = (
                    "Summarize the following text into 3-5 short bullet points keeping the key facts. "
                    "Keep the EXACT same language and STRICTLY Latin script (O‘zbek lotin alifbosi if Uzbek). "
                    "NEVER switch to Cyrillic!"
                )
            sys_inst = (
                "You are AI AssistantUz. NEVER switch script from Latin to Cyrillic. "
                "Do not mention API names, keys, models, Groq, OpenRouter, Gemini, or limits."
            )
        else:
            prompts = {
                "simpler": (
                    "Объясни следующий текст гораздо проще, короткими предложениями и на простом примере, "
                    "сохранив точность фактов. Строго сохраняй тот же язык и тот же алфавит (кириллицу/латиницу)."
                ),
                "shorter": (
                    "Сократи следующий текст до самой сути: 3–5 коротких пунктов или 1 компактный абзац "
                    "без потери главных цифр и выводов. Строго сохраняй тот же язык и тот же алфавит (кириллицу/латиницу)."
                ),
                "to_uz": "Translate the following text into natural Uzbek using STRICTLY Latin script (O‘zbek lotin alifbosi). Return only the translation.",
                "to_ru": "Переведи следующий текст на естественный русский язык. Верни только перевод.",
                "to_en": "Translate the following text into natural English. Return only the translation.",
            }
            instruction = prompts.get(action, prompts["simpler"])
            sys_inst = (
                "Ты аккуратный помощник AI AssistantUz. Не упоминай названия API, ключи, модели, "
                "Groq, OpenRouter, Gemini или лимиты."
            )
        out, _ = await _generate_free_first(
            prompt=f"{instruction}\n\n---\n{original_text[:8000]}",
            system_instruction=sys_inst,
            gemini_model=DEFAULT_MODEL,
            temperature=0.25,
            max_tokens=2048,
        )
        return _guard_symbol_only_output(sanitize_for_telegram(out), lang), usage_bucket
    finally:
        _CURRENT_USAGE.reset(tok)