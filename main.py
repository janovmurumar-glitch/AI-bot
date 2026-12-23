from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from aiogram import Bot
from aiogram.types import BotCommand, MenuButtonCommands, Update
from fastapi import FastAPI, Header, HTTPException, Request

from bot_handlers import create_dispatcher
from config import TELEGRAM_BOT_TOKEN, WEBHOOK_SECRET, WEBHOOK_URL
from db import get_stats_summary

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = create_dispatcher()
_polling_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _polling_task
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
        await bot.set_webhook(url=target, secret_token=WEBHOOK_SECRET or None, drop_pending_updates=True)
        print(f"Webhook установлен: {target}")
    else:
        await bot.delete_webhook(drop_pending_updates=True)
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
    if WEBHOOK_SECRET and x_admin_secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    return await get_stats_summary()


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid secret token")
    payload = await request.json()
    update = Update.model_validate(payload)
    await dp.feed_update(bot, update)
    return {"ok": True}