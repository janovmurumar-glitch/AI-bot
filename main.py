from __future__ import annotations

import asyncio
import hmac
import re
from contextlib import asynccontextmanager

from aiogram import Bot
from aiogram.types import BotCommand, MenuButtonCommands, Update
from fastapi import FastAPI, Header, HTTPException, Request

from bot_handlers import create_dispatcher
from config import TELEGRAM_BOT_TOKEN, WEBHOOK_SECRET, WEBHOOK_URL
from db import get_stats_summary
from update_dedup import UpdateDeduplication

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = create_dispatcher()
# Works for both polling and webhook delivery.
dp.update.outer_middleware(UpdateDeduplication())
_polling_task: asyncio.Task | None = None


def _secret_matches(provided: str | None) -> bool:
    """Authentication is fail-closed, including when no secret is configured."""
    if not WEBHOOK_SECRET or not provided:
        return False
    return hmac.compare_digest(
        WEBHOOK_SECRET.encode("utf-8"), provided.encode("utf-8")
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _polling_task
    if WEBHOOK_URL and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET):
        raise RuntimeError(
            "Webhook mode requires WEBHOOK_SECRET (1–256 letters, digits, _ or -)."
        )
    # Регистрируем синюю кнопку Menu слева от поля ввода
    try:
        await bot.set_my_commands([
            BotCommand(command="new", description="🧹 Новый чат / Yangi chat / New chat"),
            BotCommand(command="mode", description="🎭 Режимы ИИ / AI rejimlar / Modes"),
            BotCommand(command="ref", description="🎁 +5 запросов за друга / Bonus"),
            BotCommand(command="solved", description="✅ Вопрос решен / Savol hal / Solved"),
            BotCommand(command="status", description="📊 Статус / Tarif / Status"),
            BotCommand(command="ideas", description="💡 Идеи / G‘oyalar / Ideas"),
            BotCommand(command="report", description="🐞 Сообщить о сбое / Xatolik / Report"),
            BotCommand(command="coms", description="📜 Все команды / Buyruqlar / Commands"),
            BotCommand(command="language", description="🌐 Язык / Til / Language"),
            BotCommand(command="start", description="🔄 Начать заново / Start"),
            BotCommand(command="admin", description="🛠 Админ-панель (для админов)"),
        ])
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        print(f"Не удалось обновить меню команд: {exc}")

    if WEBHOOK_URL:
        target = f"{WEBHOOK_URL}/webhook"
        await bot.set_webhook(url=target, secret_token=WEBHOOK_SECRET, drop_pending_updates=False, allowed_updates=dp.resolve_used_update_types())
        print(f"Webhook установлен: {target}")
    else:
        await bot.delete_webhook(drop_pending_updates=False)
        _polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
        print("Запущен режим polling (WEBHOOK_URL не указан)")
    try:
        yield
    finally:
        if _polling_task:
            _polling_task.cancel()
            try:
                await _polling_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()


app = FastAPI(title="AI AssistantUz Bot Server", lifespan=lifespan)


@app.get("/")
@app.get("/health")
async def health():
    return {"status": "ok", "mode": "webhook" if WEBHOOK_URL else "polling"}


@app.get("/status")
async def status(x_admin_secret: str | None = Header(default=None)):
    if not _secret_matches(x_admin_secret):
        raise HTTPException(status_code=403, detail="Forbidden")
    return await get_stats_summary()


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not WEBHOOK_URL:
        raise HTTPException(status_code=404, detail="Webhook disabled")
    if not _secret_matches(x_telegram_bot_api_secret_token):
        raise HTTPException(status_code=403, detail="Invalid secret token")
    try:
        payload = await request.json()
        update = Update.model_validate(payload)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid update payload") from None
    await dp.feed_update(bot, update)
    return {"ok": True}