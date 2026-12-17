# @pravdu_glagolit_bot

Telegram-бот для быстрого фактчекинга в группах на базе Google Gemini (с поиском Google и поддержкой скриншотов).

## Как пользоваться в группе

- **Ответом (reply)** на любое сообщение или фото/скриншот написать: `это правда?`
- **В одном сообщении**: `Это правда, что бананы радиоактивны?`
- **Командой**: `/check <утверждение>` (или `/check` ответом на сообщение)
- **Упоминанием**: `@pravdu_glagolit_bot <утверждение>`
- **Шутка**: ответить на сообщение (или скриншот) словом `шутка` / `пошути` (или `/joke`) — бот выдаст короткую саркастичную шутку с лёгким дружеским подколом автора

## Важно: настройка @BotFather

Чтобы бот видел обычные сообщения в группе (не только команды через `/`):
1. Откройте `@BotFather` → `/mybots` → `@pravdu_glagolit_bot`.
2. `Bot Settings` → `Group Privacy` → **Turn off**.
3. Если бот уже добавлен в группу — удалите его и добавьте снова (либо выдайте права администратора).

## Локальный запуск

```bash
pip install -r requirements.txt
python bot.py
```
Или двойным кликом по `start_bot.bat`.

## Бесплатный запуск 24/7 на Render

Бот уже готов под бесплатный тариф **Render Web Service** (когда задан `RENDER_EXTERNAL_URL`, он сам переключается в режим webhook и поднимает `/health`).

1. Залейте папку на GitHub (файл `.env` уже в `.gitignore` — в репозиторий он не попадёт).
2. На [render.com](https://render.com) нажмите **New + → Web Service** и выберите репозиторий.
3. Настройки:
   - **Runtime**: `Python 3`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python bot.py`
   - **Instance Type**: `Free`
4. В разделе **Environment Variables** добавьте:
   - `BOT_TOKEN`
   - `GEMINI_API_KEY`
5. Нажмите **Deploy Web Service**.

### Чтобы бот не «засыпал» через 15 минут
Бесплатный Render Web Service усыпляет сервис без HTTP-запросов (хотя при новом сообщении Telegram сам разбудит его за ~30–50 сек). Чтобы отвечал мгновенно:
- Зарегистрируйтесь на [cron-job.org](https://cron-job.org) или [uptimerobot.com](https://uptimerobot.com) (бесплатно).
- Создайте проверку **каждые 10 минут** на URL: `https://<ваш-сервис>.onrender.com/health`.
