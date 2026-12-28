from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

from supabase import Client, create_client

from config import BASE_ADMIN_IDS, OWNER_ID, SUPABASE_SERVICE_ROLE_KEY, SUPABASE_URL
from quota import daily_quota_enabled, quota_status, rpc as quota_rpc

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
logger = logging.getLogger(__name__)

_CACHE_TTL = 60.0
_agents_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})
_texts_cache: tuple[float, dict[tuple[str, str], str]] = (0.0, {})
_settings_cache: tuple[float, dict[str, Any]] = (0.0, {})

FALLBACK_TEXTS = {
    ("lang_name", "ru"): "русский",
    ("lang_name", "en"): "English",
    ("lang_name", "uz"): "o‘zbek tili (lotin yozuvi)",
    ("language_saved", "ru"): "✅ Язык интерфейса: Русский",
    ("language_saved", "en"): "✅ Interface language: English",
    ("language_saved", "uz"): "✅ Interfeys tili: O‘zbekcha",
    ("error_generic", "ru"): "Извините, при обработке запроса произошла ошибка. Попробуйте ещё раз.",
    ("error_generic", "en"): "Sorry, something went wrong while processing your request. Please try again.",
    ("error_generic", "uz"): "Kechirasiz, so‘rovni qayta ishlashda xatolik yuz berdi. Qayta urinib ko‘ring.",
    ("error_quota", "ru"): "Извините, сейчас исчерпан лимит запросов к ИИ (Gemini API). Попробуйте позже.",
    ("error_quota", "en"): "Sorry, the AI request limit has been reached (Gemini API). Please try again later.",
    ("error_quota", "uz"): "Kechirasiz, AI so‘rovlari limiti tugadi (Gemini API). Keyinroq urinib ko‘ring.",
    ("empty_answer", "ru"): "Извините, не удалось сформировать ответ. Попробуйте ещё раз.",
    ("empty_answer", "en"): "Sorry, I could not generate an answer. Please try again.",
    ("empty_answer", "uz"): "Kechirasiz, javob tayyorlab bo‘lmadi. Qayta urinib ko‘ring.",
    ("image_unavailable", "ru"): "Генерация изображений пока недоступна. Можно прислать фото для анализа.",
    ("image_unavailable", "en"): "Image generation is not available yet. You can upload a photo for analysis.",
    ("image_unavailable", "uz"): "Rasm yaratish hozircha mavjud emas. Tahlil uchun rasm yuborishingiz mumkin.",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def invalidate_caches() -> None:
    global _agents_cache, _texts_cache, _settings_cache
    _agents_cache = (0.0, {})
    _texts_cache = (0.0, {})
    _settings_cache = (0.0, {})


async def _run(fn):
    return await asyncio.to_thread(fn)


async def upsert_user(
    telegram_id: int,
    chat_id: int,
    first_name: str = "",
    username: str = "",
    set_language: str | None = None,
    count_message: bool = False,
) -> dict[str, Any]:
    def _op() -> dict[str, Any]:
        res = (
            supabase.table("bot_users")
            .select("*")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
        )
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()

        if res.data:
            row = dict(res.data[0])
            updates: dict[str, Any] = {
                "chat_id": chat_id,
                "first_name": first_name or row.get("first_name", ""),
                "username": username or row.get("username", ""),
                "last_active_at": now_iso,
            }
            if set_language in ("ru", "en", "uz"):
                updates["language"] = set_language
            if count_message:
                updates["messages_count"] = int(row.get("messages_count") or 0) + 1

            # Защита роли владельца и автоматическое снятие истёкшего бана/мута
            if telegram_id == OWNER_ID and row.get("role") != "owner":
                updates["role"] = "owner"
            elif telegram_id in BASE_ADMIN_IDS and row.get("role") == "user":
                updates["role"] = "admin"

            if row.get("status") == "banned" and not row.get("ban_permanent"):
                until = _parse_iso(row.get("ban_until"))
                if until and until <= now_dt:
                    updates.update({"status": "active", "ban_until": None, "ban_reason": None})
            elif row.get("status") == "muted" and not row.get("mute_permanent"):
                until = _parse_iso(row.get("mute_until"))
                if until and until <= now_dt:
                    updates.update({"status": "active", "mute_until": None, "mute_reason": None})

            supabase.table("bot_users").update(updates).eq("telegram_id", telegram_id).execute()
            row.update(updates)
            return row

        default_role = "owner" if telegram_id == OWNER_ID else ("admin" if telegram_id in BASE_ADMIN_IDS else "user")
        new_row = {
            "telegram_id": telegram_id,
            "chat_id": chat_id,
            "first_name": first_name or "",
            "username": username or "",
            "language": set_language if set_language in ("ru", "en", "uz") else "",
            "role": default_role,
            "status": "active",
            "registered_at": now_iso,
            "last_active_at": now_iso,
            "messages_count": 1 if count_message else 0,
            "ban_permanent": False,
            "mute_permanent": False,
            "support_session": False,
            "support_allowed_when_muted": True,
        }
        supabase.table("bot_users").insert(new_row).execute()
        return new_row

    return await _run(_op)


async def get_agents() -> dict[str, dict[str, Any]]:
    global _agents_cache
    now = time.monotonic()
    if now - _agents_cache[0] < _CACHE_TTL and _agents_cache[1]:
        return _agents_cache[1]

    def _op():
        res = supabase.table("ai_agents").select("*").execute()
        return {row["agent_key"]: row for row in (res.data or [])}

    data = await _run(_op)
    _agents_cache = (now, data)
    return data


async def get_ui_text(key: str, lang: str, **fmt: Any) -> str:
    global _texts_cache
    now = time.monotonic()
    if now - _texts_cache[0] >= _CACHE_TTL or not _texts_cache[1]:
        def _op():
            res = supabase.table("ui_texts").select("key,lang,value").execute()
            return {(r["key"], r["lang"]): r["value"] for r in (res.data or [])}

        try:
            _texts_cache = (now, await _run(_op))
        except Exception as exc:
            logger.warning("UI texts unavailable; using cached or built-in text (type=%s)", type(exc).__name__)

    use_lang = lang if lang in ("ru", "en", "uz") else "ru"
    text = (
        _texts_cache[1].get((key, use_lang))
        or FALLBACK_TEXTS.get((key, use_lang))
        or _texts_cache[1].get((key, "ru"))
        or FALLBACK_TEXTS.get((key, "ru"))
        or key
    )
    for k, v in fmt.items():
        text = text.replace("{" + k + "}", str(v))
    return text


async def get_setting(key: str, default: Any = None) -> Any:
    global _settings_cache
    now = time.monotonic()
    if now - _settings_cache[0] >= _CACHE_TTL or not _settings_cache[1]:
        def _op():
            res = supabase.table("system_settings").select("key,value").execute()
            return {r["key"]: r["value"] for r in (res.data or [])}

        _settings_cache = (now, await _run(_op))
    return _settings_cache[1].get(key, default)


async def add_chat_message(telegram_id: int, role: str, content: str, agent_key: str | None = None) -> None:
    def _op():
        supabase.table("chat_messages").insert({
            "telegram_id": telegram_id,
            "role": role,
            "content": content[:8000],
            "agent_key": agent_key,
        }).execute()

    await _run(_op)


async def get_recent_messages(telegram_id: int, limit: int = 12) -> list[dict[str, Any]]:
    def _op():
        res = (
            supabase.table("chat_messages")
            .select("role,content,created_at")
            .eq("telegram_id", telegram_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return list(reversed(res.data or []))

    return await _run(_op)


async def log_event(
    event_type: str,
    telegram_id: int | None = None,
    agent_key: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    def _op():
        supabase.table("stats_events").insert({
            "telegram_id": telegram_id,
            "event_type": event_type,
            "agent_key": agent_key,
            "meta": meta or {},
        }).execute()

    try:
        await _run(_op)
    except Exception:
        pass


async def log_audit(actor_id: int, action: str, target_id: int | None = None, details: dict[str, Any] | None = None) -> None:
    def _op():
        supabase.table("audit_log").insert({
            "actor_id": actor_id,
            "target_id": target_id,
            "action": action,
            "details": details or {},
        }).execute()

    try:
        await _run(_op)
    except Exception:
        pass


async def get_stats_summary() -> dict[str, Any]:
    def _op():
        users = supabase.table("bot_users").select("telegram_id,status,role,messages_count").execute().data or []
        daily = supabase.table("daily_stats").select("*").limit(1).execute().data or []

        # Среднее время ответа ИИ (из stats_events, event_type = 'response_time')
        rt_rows = (
            supabase.table("stats_events")
            .select("meta")
            .eq("event_type", "response_time")
            .order("created_at", desc=True)
            .limit(1000)
            .execute()
            .data
            or []
        )
        rt_ms = []
        for row in rt_rows:
            meta = row.get("meta") or {}
            ms = meta.get("ms")
            if isinstance(ms, (int, float)) and ms >= 0:
                rt_ms.append(float(ms))
        avg_response_sec = (sum(rt_ms) / len(rt_ms) / 1000.0) if rt_ms else None

        # Средняя оценка бота (из stats_events, event_type = 'rating')
        rate_rows = (
            supabase.table("stats_events")
            .select("meta")
            .eq("event_type", "rating")
            .order("created_at", desc=True)
            .limit(2000)
            .execute()
            .data
            or []
        )
        scores = []
        for row in rate_rows:
            meta = row.get("meta") or {}
            sc = meta.get("score")
            if isinstance(sc, (int, float)) and 1 <= sc <= 5:
                scores.append(float(sc))
        avg_rating = (sum(scores) / len(scores)) if scores else None

        return {
            "total_users": len(users),
            "banned": sum(1 for u in users if u.get("status") == "banned"),
            "muted": sum(1 for u in users if u.get("status") == "muted"),
            "staff": sum(1 for u in users if u.get("role") != "user"),
            "total_messages": sum(int(u.get("messages_count") or 0) for u in users),
            "today": daily[0] if daily else {},
            "avg_response_sec": avg_response_sec,
            "response_count": len(rt_ms),
            "avg_rating": avg_rating,
            "rating_count": len(scores),
        }

    return await _run(_op)


async def get_recent_users(limit: int = 10) -> list[dict[str, Any]]:
    def _op():
        return (
            supabase.table("bot_users")
            .select("telegram_id,first_name,username,role,status,last_active_at")
            .order("last_active_at", desc=True)
            .limit(limit)
            .execute()
            .data
            or []
        )

    return await _run(_op)


async def get_all_chat_ids() -> list[int]:
    def _op():
        rows = supabase.table("bot_users").select("chat_id").neq("status", "banned").execute().data or []
        return [int(r["chat_id"]) for r in rows if r.get("chat_id")]

    return await _run(_op)


async def get_staff() -> list[dict[str, Any]]:
    def _op():
        return (
            supabase.table("bot_users")
            .select("telegram_id,first_name,username,role")
            .neq("role", "user")
            .order("role")
            .execute()
            .data
            or []
        )

    return await _run(_op)


async def set_user_role(target_id: int, role: str) -> None:
    def _op():
        supabase.table("bot_users").update({"role": role}).eq("telegram_id", target_id).execute()

    await _run(_op)


async def set_user_ban(target_id: int, banned: bool, permanent: bool = False, until_iso: str | None = None, reason: str | None = None) -> None:
    def _op():
        if banned:
            supabase.table("bot_users").update({
                "status": "banned",
                "ban_permanent": permanent,
                "ban_until": None if permanent else until_iso,
                "ban_reason": reason or "Нарушение правил",
            }).eq("telegram_id", target_id).execute()
        else:
            supabase.table("bot_users").update({
                "status": "active",
                "ban_permanent": False,
                "ban_until": None,
                "ban_reason": None,
            }).eq("telegram_id", target_id).execute()

    await _run(_op)


async def delete_user(target_id: int) -> None:
    def _op():
        supabase.table("bot_users").delete().eq("telegram_id", target_id).execute()

    await _run(_op)


async def clear_stats_events() -> None:
    def _op():
        supabase.table("stats_events").delete().neq("id", 0).execute()

    await _run(_op)


PLAN_LIMITS_24H = {
    "free": 10,
    "student": 30,
    "pro": 65,
}


async def get_user_quota_status(user: dict[str, Any]) -> dict[str, Any]:
    telegram_id = int(user["telegram_id"])
    if daily_quota_enabled():
        return await quota_status(telegram_id)
    role = user.get("role", "user")
    raw_plan = str(user.get("plan") or "free").lower()
    if raw_plan not in PLAN_LIMITS_24H:
        raw_plan = "free"

    expires_raw = user.get("plan_expires_at")
    expires_dt = _parse_iso(expires_raw) if isinstance(expires_raw, str) else None
    now_dt = datetime.now(timezone.utc)

    active_plan = raw_plan
    if active_plan in ("student", "pro") and expires_dt and expires_dt <= now_dt:
        active_plan = "free"

    is_unlimited = (role == "owner" or telegram_id == OWNER_ID)
    daily_limit = PLAN_LIMITS_24H[active_plan]
    bonus = int(user.get("bonus_requests") or 0)

    def _count_24h() -> int:
        from datetime import timedelta
        since_iso = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        res = (
            supabase.table("stats_events")
            .select("id", count="exact")
            .eq("telegram_id", telegram_id)
            .eq("event_type", "ai_request")
            .gte("created_at", since_iso)
            .execute()
        )
        return int(res.count or len(res.data or []))

    used_24h = await _run(_count_24h)
    remaining_24h = max(0, daily_limit - used_24h)
    return {
        "plan": active_plan,
        "role": role,
        "is_unlimited": is_unlimited,
        "daily_limit": daily_limit,
        "used_24h": used_24h,
        "remaining_24h": remaining_24h,
        "bonus_requests": bonus,
        "plan_expires_at": expires_raw if active_plan != "free" else None,
    }


async def consume_bonus_request(telegram_id: int, current_bonus: int) -> None:
    if current_bonus <= 0:
        return

    def _op():
        supabase.table("bot_users").update(
            {"bonus_requests": max(0, current_bonus - 1)}
        ).eq("telegram_id", telegram_id).execute()

    await _run(_op)

# Тарифы и курсы для анализатора дохода (Ташкент, UTC+5)
PLAN_PRICES_UZS = {
    "free": 0,
    "student": 29000,
    "pro": 59000,
}
USD_TO_UZS = 12241.19
GEMINI_INPUT_USD_PER_1M = 0.30
GEMINI_OUTPUT_USD_PER_1M = 2.50
DEFAULT_DAILY_TOKEN_BUDGET = 1_000_000


async def get_revenue_summary() -> dict[str, Any]:
    from datetime import timedelta

    daily_budget = DEFAULT_DAILY_TOKEN_BUDGET
    try:
        setting_budget = await get_setting("daily_token_budget", DEFAULT_DAILY_TOKEN_BUDGET)
        if setting_budget:
            daily_budget = max(1, int(setting_budget))
    except Exception:
        pass

    def _op() -> dict[str, Any]:
        tz_tashkent = timezone(timedelta(hours=5))
        now_local = datetime.now(tz_tashkent)
        start_of_day_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_day_utc_iso = start_of_day_local.astimezone(timezone.utc).isoformat()
        start_of_month_utc_iso = (
            start_of_day_local.replace(day=1).astimezone(timezone.utc).isoformat()
        )

        # Пользователи и активные подписки
        users = (
            supabase.table("bot_users")
            .select("*")
            .execute()
            .data
            or []
        )
        now_utc = datetime.now(timezone.utc)
        free_count = 0
        student_count = 0
        pro_count = 0
        active_today_ids: set[int] = set()

        for u in users:
            tid = u.get("telegram_id")
            last_dt = _parse_iso(u.get("last_active_at")) if isinstance(u.get("last_active_at"), str) else None
            if last_dt and last_dt >= start_of_day_local.astimezone(timezone.utc) and tid is not None:
                active_today_ids.add(int(tid))

            raw_plan = str(u.get("plan") or "free").lower()
            exp_dt = _parse_iso(u.get("plan_expires_at")) if isinstance(u.get("plan_expires_at"), str) else None
            if raw_plan in ("student", "pro") and exp_dt and exp_dt <= now_utc:
                raw_plan = "free"

            if raw_plan == "student":
                student_count += 1
            elif raw_plan == "pro":
                pro_count += 1
            else:
                free_count += 1

        # Токены и события за сегодня
        ev_rows = (
            supabase.table("stats_events")
            .select("telegram_id,event_type,meta,created_at")
            .gte("created_at", start_of_day_utc_iso)
            .limit(5000)
            .execute()
            .data
            or []
        )
        total_tokens = 0
        groq_in = groq_out = 0
        or_in = or_out = 0
        gem_in = gem_out = 0

        for r in ev_rows:
            tid = r.get("telegram_id")
            if tid is not None:
                active_today_ids.add(int(tid))
            if r.get("event_type") == "token_usage":
                m = r.get("meta") or {}
                total_tokens += int(m.get("total_tokens") or 0)
                groq_in += int(m.get("groq_in") or 0)
                groq_out += int(m.get("groq_out") or 0)
                or_in += int(m.get("openrouter_in") or 0)
                or_out += int(m.get("openrouter_out") or 0)
                gem_in += int(m.get("gemini_in") or 0)
                gem_out += int(m.get("gemini_out") or 0)

        # Платежи из таблицы payments (если уже созданы)
        paid_today_uzs = 0
        paid_month_uzs = 0
        paid_today_stars = 0
        paid_month_stars = 0
        try:
            pay_rows = (
                supabase.table("payments")
                .select("amount,status,currency,created_at")
                .gte("created_at", start_of_month_utc_iso)
                .execute()
                .data
                or []
            )
            sod_utc = start_of_day_local.astimezone(timezone.utc)
            for p in pay_rows:
                if str(p.get("status") or "").lower() not in ("paid", "completed", "succeeded"):
                    continue
                amt = int(p.get("amount") or 0)
                p_dt = _parse_iso(p.get("created_at")) if isinstance(p.get("created_at"), str) else None
                is_today = bool(p_dt and p_dt >= sod_utc)
                currency = str(p.get("currency") or "").upper()
                if currency == "XTR":
                    paid_month_stars += amt
                    if is_today:
                        paid_today_stars += amt
                elif currency == "UZS":
                    paid_month_uzs += amt
                    if is_today:
                        paid_today_uzs += amt
        except Exception:
            pass

        # Стоимость API за сегодня (Groq и OpenRouter Free = $0, Gemini платный)
        today_cost_usd = (
            (gem_in / 1_000_000.0) * GEMINI_INPUT_USD_PER_1M
            + (gem_out / 1_000_000.0) * GEMINI_OUTPUT_USD_PER_1M
        )
        today_cost_uzs = today_cost_usd * USD_TO_UZS
        projected_month_cost_uzs = today_cost_uzs * 30.0

        active_mrr_uzs = (
            student_count * PLAN_PRICES_UZS["student"]
            + pro_count * PLAN_PRICES_UZS["pro"]
        )
        projected_net_active_uzs = active_mrr_uzs - projected_month_cost_uzs

        today_users = len(active_today_ids)
        # Прогноз при текущем темпе трафика (конверсия 5% и 10% в тариф Student 29 000 сум/мес)
        est_gross_5_uzs = round(today_users * 0.05) * PLAN_PRICES_UZS["student"]
        est_gross_10_uzs = round(today_users * 0.10) * PLAN_PRICES_UZS["student"]
        est_net_5_uzs = est_gross_5_uzs - projected_month_cost_uzs
        est_net_10_uzs = est_gross_10_uzs - projected_month_cost_uzs

        return {
            "day": now_local.strftime("%Y-%m-%d"),
            "total_users": len(users),
            "today_users": today_users,
            "free_count": free_count,
            "student_count": student_count,
            "pro_count": pro_count,
            "total_tokens": total_tokens,
            "groq_tokens": groq_in + groq_out,
            "openrouter_tokens": or_in + or_out,
            "gemini_tokens": gem_in + gem_out,
            "daily_budget": daily_budget,
            "today_cost_usd": today_cost_usd,
            "today_cost_uzs": today_cost_uzs,
            "projected_month_cost_uzs": projected_month_cost_uzs,
            "active_mrr_uzs": active_mrr_uzs,
            "projected_net_active_uzs": projected_net_active_uzs,
            "paid_today_uzs": paid_today_uzs,
            "paid_month_uzs": paid_month_uzs,
            "paid_today_stars": paid_today_stars,
            "paid_month_stars": paid_month_stars,
            "est_gross_5_uzs": est_gross_5_uzs,
            "est_gross_10_uzs": est_gross_10_uzs,
            "est_net_5_uzs": est_net_5_uzs,
            "est_net_10_uzs": est_net_10_uzs,
        }

    return await _run(_op)


async def get_users_for_quota() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Возвращает отдельно (администраторы, обычные пользователи) из bot_users."""
    def _op():
        rows = (
            supabase.table("bot_users")
            .select("*")
            .order("last_active_at", desc=True)
            .limit(200)
            .execute()
            .data
            or []
        )
        staff = [r for r in rows if r.get("role") in ("owner", "admin", "moderator")]
        regular = [r for r in rows if r.get("role") not in ("owner", "admin", "moderator")]
        return staff, regular

    return await _run(_op)


async def get_user_by_id(telegram_id: int) -> dict[str, Any] | None:
    def _op():
        res = (
            supabase.table("bot_users")
            .select("*")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        return res[0] if res else None

    return await _run(_op)


async def adjust_bonus_requests(telegram_id: int, delta: int | None = None, set_zero: bool = False) -> int:
    """Добавляет/убавляет (или сбрасывает в 0) bonus_requests пользователя в Supabase."""
    if daily_quota_enabled():
        return int(await quota_rpc("ai_adjust_bonus_v2", {
            "p_telegram_id": telegram_id, "p_delta": int(delta or 0), "p_set_zero": set_zero,
        }))
    def _op() -> int:
        res = (
            supabase.table("bot_users")
            .select("bonus_requests")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        current = int((res[0].get("bonus_requests") if res else 0) or 0)
        new_val = 0 if set_zero else max(0, current + int(delta or 0))
        supabase.table("bot_users").update({"bonus_requests": new_val}).eq("telegram_id", telegram_id).execute()
        return new_val

    return await _run(_op)


async def apply_stars_payment(
    telegram_id: int,
    product_key: str,
    stars_amount: int,
    charge_id: str,
) -> dict[str, Any]:
    """Сохраняет оплату Telegram Stars и активирует тариф / бонусные запросы."""
    if daily_quota_enabled():
        return await quota_rpc("ai_stars_apply_v2", {
            "p_telegram_id": telegram_id, "p_product": product_key,
            "p_stars": stars_amount, "p_charge": charge_id,
        })
    from datetime import timedelta

    def _op() -> dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        db_plan = product_key if product_key in ("student", "pro", "pack_100") else "pack_100"

        # Старый режим остается только на период миграции; проверяем повтор известной оплаты.
        if not charge_id:
            raise ValueError("Missing Telegram payment charge ID")
        external_id = f"{product_key}:{charge_id}"
        existing = supabase.table("payments").select("external_id").eq("external_id", external_id).limit(1).execute()
        if existing.data:
            return {"kind": "duplicate"}
        try:
            supabase.table("payments").insert({
                "telegram_id": telegram_id,
                "plan": db_plan,
                "amount": float(stars_amount),
                "currency": "XTR",
                "provider": "telegram_stars",
                "status": "paid",
                "external_id": f"{product_key}:{charge_id}",
                "paid_at": now_dt.isoformat(),
            }).execute()
        except Exception:
            # Never silently grant a paid product without a payment record.
            raise

        res = (
            supabase.table("bot_users")
            .select("plan,plan_expires_at,bonus_requests")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        cur = res[0] if res else {}

        if product_key in ("student", "pro"):
            cur_exp = _parse_iso(cur.get("plan_expires_at")) if isinstance(cur.get("plan_expires_at"), str) else None
            base_dt = cur_exp if (cur_exp and cur_exp > now_dt and cur.get("plan") == product_key) else now_dt
            new_exp = base_dt + timedelta(days=30)
            supabase.table("bot_users").update({
                "plan": product_key,
                "plan_expires_at": new_exp.isoformat(),
            }).eq("telegram_id", telegram_id).execute()
            return {"kind": "plan", "plan": product_key, "expires_at": new_exp.strftime("%Y-%m-%d")}

        add_bonus = 150 if product_key == "pack_150" else (10 if product_key == "test_1star" else 100)
        new_bonus = int(cur.get("bonus_requests") or 0) + add_bonus
        supabase.table("bot_users").update({
            "bonus_requests": new_bonus,
        }).eq("telegram_id", telegram_id).execute()
        return {"kind": "bonus", "added": add_bonus, "total_bonus": new_bonus}

    return await _run(_op)

async def get_buyers_summary(limit: int = 30) -> list[dict[str, Any]]:
    """Возвращает список оплаченных покупок вместе с данными пользователя и текущим тарифом."""
    def _op() -> list[dict[str, Any]]:
        try:
            pays = (
                supabase.table("payments")
                .select("*")
                .eq("status", "paid")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
                .data
                or []
            )
        except Exception:
            return []
        if not pays:
            return []

        user_ids = list({int(p["telegram_id"]) for p in pays if p.get("telegram_id") is not None})
        users_map: dict[int, dict[str, Any]] = {}
        if user_ids:
            urows = (
                supabase.table("bot_users")
                .select("*")
                .in_("telegram_id", user_ids)
                .execute()
                .data
                or []
            )
            for u in urows:
                users_map[int(u["telegram_id"])] = u

        result = []
        for p in pays:
            tid = int(p["telegram_id"])
            u = users_map.get(tid, {})
            ext = str(p.get("external_id") or "")
            item_code = ext.split(":", 1)[0] if ":" in ext else str(p.get("plan") or "")
            result.append({
                "telegram_id": tid,
                "first_name": u.get("first_name") or "Без имени",
                "username": u.get("username") or "",
                "item": item_code,
                "amount": p.get("amount") or 0,
                "currency": p.get("currency") or "XTR",
                "provider": p.get("provider") or "telegram_stars",
                "paid_at": str(p.get("paid_at") or p.get("created_at") or "")[:16].replace("T", " "),
                "current_plan": str(u.get("plan") or "free").upper(),
                "bonus_requests": int(u.get("bonus_requests") or 0),
                "plan_expires_at": str(u.get("plan_expires_at") or "")[:10],
            })
        return result

    return await _run(_op)


VALID_AI_MODES = ("general", "tutor", "business", "translator", "coding")


async def set_user_mode(telegram_id: int, mode: str) -> str:
    """Сохраняет выбранный режим ИИ для пользователя (с защитой, если SQL-миграция ещё не применена)."""
    safe_mode = mode if mode in VALID_AI_MODES else "general"

    def _op() -> str:
        try:
            supabase.table("bot_users").update({"active_mode": safe_mode}).eq("telegram_id", telegram_id).execute()
        except Exception:
            pass
        return safe_mode

    return await _run(_op)


async def clear_chat_history(telegram_id: int) -> int:
    """Очищает историю сообщений пользователя в chat_messages (кнопка «Новый чат»)."""
    def _op() -> int:
        try:
            res = supabase.table("chat_messages").delete().eq("telegram_id", telegram_id).execute()
            return len(res.data or [])
        except Exception:
            return 0

    return await _run(_op)


async def apply_referral(new_user_id: int, referrer_id: int, bonus_each: int = 5) -> dict[str, Any]:
    """Идемпотентно начисляет реферальный бонус (+5 запросов обоим) за приглашённого друга."""
    if not referrer_id or referrer_id == new_user_id:
        return {"awarded": False, "reason": "self_or_empty"}

    def _op() -> dict[str, Any]:
        # Проверяем, что пригласивший существует
        ref_rows = (
            supabase.table("bot_users")
            .select("telegram_id,bonus_requests,referral_count,referral_bonus_earned")
            .eq("telegram_id", referrer_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if not ref_rows:
            return {"awarded": False, "reason": "referrer_not_found"}

        # Проверяем, не был ли новый пользователь уже привязан к рефералу
        try:
            existing = (
                supabase.table("referrals")
                .select("id")
                .eq("referred_id", new_user_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            if existing:
                return {"awarded": False, "reason": "already_referred"}
            supabase.table("referrals").insert({
                "referrer_id": referrer_id,
                "referred_id": new_user_id,
                "bonus_each": bonus_each,
            }).execute()
        except Exception:
            # Если SQL-таблица referrals ещё не создана — безопасно пропускаем
            return {"awarded": False, "reason": "migration_required"}

        # Начисляем бонус пригласившему
        ref_u = ref_rows[0]
        new_ref_bonus = int(ref_u.get("bonus_requests") or 0) + bonus_each
        new_ref_count = int(ref_u.get("referral_count") or 0) + 1
        new_ref_earned = int(ref_u.get("referral_bonus_earned") or 0) + bonus_each
        try:
            supabase.table("bot_users").update({
                "bonus_requests": new_ref_bonus,
                "referral_count": new_ref_count,
                "referral_bonus_earned": new_ref_earned,
            }).eq("telegram_id", referrer_id).execute()
        except Exception:
            pass

        # Начисляем бонус новому пользователю и фиксируем referred_by
        new_rows = (
            supabase.table("bot_users")
            .select("bonus_requests,referred_by")
            .eq("telegram_id", new_user_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        if new_rows:
            cur_new = new_rows[0]
            try:
                supabase.table("bot_users").update({
                    "bonus_requests": int(cur_new.get("bonus_requests") or 0) + bonus_each,
                    "referred_by": referrer_id,
                }).eq("telegram_id", new_user_id).execute()
            except Exception:
                pass

        return {
            "awarded": True,
            "bonus_each": bonus_each,
            "referrer_id": referrer_id,
            "referrer_total_refs": new_ref_count,
        }

    if daily_quota_enabled():
        result = await quota_rpc("ai_referral_v2", {
            "p_new_id": new_user_id, "p_referrer_id": referrer_id, "p_bonus": bonus_each,
        })
    else:
        result = await _run(_op)
    if result.get("awarded"):
        await log_event(
            "referral",
            telegram_id=referrer_id,
            meta={"referred_id": new_user_id, "bonus_each": bonus_each},
        )
    return result


async def get_referral_summary(telegram_id: int) -> dict[str, Any]:
    """Возвращает статистику приглашений пользователя."""
    def _op() -> dict[str, Any]:
        u_rows = (
            supabase.table("bot_users")
            .select("*")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
            .data
            or []
        )
        u = u_rows[0] if u_rows else {}
        ref_count = int(u.get("referral_count") or 0)
        ref_earned = int(u.get("referral_bonus_earned") or 0)
        if ref_count == 0:
            try:
                r = supabase.table("referrals").select("id,bonus_each").eq("referrer_id", telegram_id).execute().data or []
                ref_count = len(r)
                ref_earned = sum(int(x.get("bonus_each") or 5) for x in r)
            except Exception:
                pass
        return {
            "referral_count": ref_count,
            "referral_bonus_earned": ref_earned,
            "bonus_requests": int(u.get("bonus_requests") or 0),
        }

    return await _run(_op)


async def mark_ref_link_issued(telegram_id: int) -> None:
    """Фиксирует время первого получения реферального кода пользователем (ref_link_created_at)."""
    def _op() -> None:
        try:
            row = (
                supabase.table("bot_users")
                .select("ref_link_created_at")
                .eq("telegram_id", telegram_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            if row and not row[0].get("ref_link_created_at"):
                supabase.table("bot_users").update({
                    "ref_link_created_at": datetime.now(timezone.utc).isoformat()
                }).eq("telegram_id", telegram_id).execute()
        except Exception:
            pass

    await _run(_op)