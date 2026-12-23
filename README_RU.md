# AI AssistantUz — Python + FastAPI + Supabase

Полноценная замена n8n: бот, мульти-агентный ИИ (Gemini 2.5 Flash), админ-панель и веб-сервер.

## 1. Где взять ключи Supabase
1. Откройте ваш проект в Supabase.
2. Перейдите в **Project Settings → API**.
3. Скопируйте:
   - `Project URL` → в переменную `SUPABASE_URL`
   - `service_role` (секретный ключ!) → в переменную `SUPABASE_SERVICE_ROLE_KEY`

Никогда не публикуйте `.env` и `service_role` в открытых репозиториях.

## 2. Локальный запуск (для проверки)
```bash
cp .env.example .env
# Заполните TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
# WEBHOOK_URL оставьте пустым — бот сам включит polling

pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```
Проверка веб-сервера: откройте в браузере `http://localhost:8000/health`.

## 3. Деплой 24/7 на Render / Railway (без n8n)
1. Загрузите папку проекта в приватный репозиторий GitHub (файл `.env` НЕ загружайте!).
2. В [Render](https://render.com/) нажмите **New → Web Service** и подключите репозиторий (подхватится `render.yaml`).
3. Заполните переменные окружения (`Environment`).
4. После первого деплоя скопируйте адрес вида `https://ai-assistant-uz-bot.onrender.com`, впишите его в `WEBHOOK_URL` и перезапустите сервис — сервер сам переключит Telegram webhook на себя и полностью отключит n8n.

## 4. Команды управления
- `/admin` — панель администратора с кнопками
- `/stats`, `/users`, `/admins`
- `/ban ID [часы] [причина]`, `/unban ID`
- `/broadcast текст`
- Только владелец: `/addadmin ID`, `/removeadmin ID`, `/deluser ID`, `/resetstats`
