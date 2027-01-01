# 📅 Event Reminder Bot

Telegram-бот для создания событий по ссылкам-приглашениям и рассылки напоминаний подписчикам.

Администратор отправляет боту одну строку — и получает два готовых deep link для вставки
в кнопки или текст поста («Напомнить в Telegram» и «Добавить в календарь» → `.ics`),
плюс ссылку на Google Календарь. Подписчики получают напоминания за 60 и за 15 минут
до начала события.

[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0)](https://docs.aiogram.dev/)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white)](compose.yaml)

---

## Возможности

- ✅ **Создание события одной строкой** — админ присылает текст, бот распознаёт формат и отвечает превью;
- 🔗 **Два deep link в один тап** — `https://t.me/<bot>?start=ev_<id>` (подписка на напоминание) и `start=cal_<id>` (скачать `.ics`); бот выдаёт их как текст для копирования — кнопки в пост вы создаёте сами (см. «Как это работает»);
- 📆 **Валидный `.ics`** — VCALENDAR/VEVENT, события в UTC, VALARM напоминания за 30 минут;
- 🌐 **Прямая ссылка на Google Календарь** — на случай, если нужна веб-ссылка без перехода в бота;
- ⏰ **Автонапоминания** — за 60 и за 15 минут до старта (APScheduler, восстановление после рестарта);
- 📋 **Личное меню подписок** — кнопка «📋 Мои напоминания» или команда `/my`: список активных напоминаний,
  отписка по кнопке у каждого события и «➕ Добавить напоминание» по коду события или `ev_`-ссылке;
- 🛠 **Панель админа** — `/events` или кнопка «📅 События»: список будущих событий
  (название, время, счётчик подписавшихся) и отмена события — с рассылкой уведомления
  об отмене или без неё. Личные данные пользователей бот не показывает никому;
- 🧹 **Самоочистка** — прошедшие события и их подписки удаляются из SQLite каскадно;
- 🚫 **Чистая база** — если пользователь заблокировал бота, его подписка удаляется автоматически.

## Как это работает

```
Админ:  2027-01-15 19:00 | 90 | Разбор проекта | Обсуждаем архитектуру | Онлайн
Бот:    ✅ Событие создано
        📌 Разбор проекта
        🕒 15.01.2027 19:00 (Europe/Moscow) — 15.01.2027 16:00 UTC
        Напомнить в Telegram:
        t.me/mybot?start=ev_AbCd1234_-
        Добавить в календарь:
        t.me/mybot?start=cal_AbCd1234_-
        Готовая строка для поста (Markdown):
        [🔔 Напомнить в Telegram](t.me/mybot?start=ev_AbCd1234_-) · [📅 Добавить в календарь](t.me/mybot?start=cal_AbCd1234_-)
```

Подписчик открывает `ev_`-ссылку → подтверждает подписку → получает напоминания.
`cal_`-ссылка отдаёт `.ics`-файл для любого календаря.

### Куда девать ссылки

Бот не размещает ничего в каналах сам — он выдаёт **URL для копирования** (в моноширинных
блоках: тап по блоку копирует ссылку целиком). Дальше два варианта:

1. **Кнопки поста** — вставьте URL в поле кнопки в конструкторе публикаций
   (Manybot, Planerad, @ControllerBot и т.п.) или в inline-кнопки своего бота через
   [@BotFather](https://t.me/BotFather) (`/newbutton`). Тап подписчика открывает чат
   с ботом с командой `/start ev_...` — дальше срабатывает механика подписки/`.ics`.
2. **Гиперссылка в тексте поста** — бот сразу выдаёт готовую Markdown-строку:

   ```
   [🔔 Напомнить в Telegram](https://t.me/<bot>?start=ev_...) · [📅 Добавить в календарь](https://t.me/<bot>?start=cal_...)
   ```

   Вставьте её в бота публикации с поддержкой Markdown — он превратит текст в кликабельные
   ссылки. Вручную в канале: выделите текст → «Format → Create a link» и вставьте URL.

Google-ссылка — резервный вариант: работает в браузере вообще без бота.

## Быстрый старт

### Локально (Python 3.11+)

```bash
git clone https://github.com/<username>/event-reminder-bot.git
cd event-reminder-bot

python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt

cp .env.example .env               # Windows: Copy-Item .env.example .env
# заполните BOT_TOKEN и ADMIN_IDS в .env

python bot.py
```

### Docker Compose

```bash
cp .env.example .env               # заполните BOT_TOKEN и ADMIN_IDS
docker compose up -d --build
docker compose logs -f             # логи
docker compose down                # остановка (данные останутся в volume bot-data)
```

База в контейнере хранится в именованном volume `bot-data`, контейнер работает
от непривилегированного пользователя и перезапускается автоматически.

## 🚀 Быстрый запуск своего бота

Хотите такой же бот для своего канала/чата? За 4 шага:

1. **Создайте бота** — [@BotFather](https://t.me/BotFather) → `/newbot` → скопируйте токен.
2. **Узнайте свой Telegram ID** — например, у [@userinfobot](https://t.me/userinfobot).
3. **Склонируйте и настройте**:

   ```bash
   git clone https://github.com/<username>/event-reminder-bot.git
   cd event-reminder-bot
   cp .env.example .env            # Windows: Copy-Item .env.example .env
   ```

   В `.env` укажите свои значения:

   ```
   BOT_TOKEN=токен_от_BotFather
   ADMIN_IDS=ваш_telegram_id
   ```

4. **Запустите** — локально (`pip install -r requirements.txt && python bot.py`)
   или в контейнере (`docker compose up -d --build`).

Готово: бот сразу принимает от вас события и выдаёт deep links для постов.
Никаких платных сервисов и веб-серверов не нужно.

> Если бот развёрнут не вами, а вы хотите создавать события в чужом боте —
> он сам подскажет ваш ID (команда `/whoami`) и попросит передать его владельцу.

> ⚠️ Перед публикацией своего форка замените плейсхолдер `<username>` в
> `git clone ...` и в константе `REPO_URL` в `bot.py` на адрес своего репозитория.

## Настройка (`.env`)

| Переменная    | Обязательна | По умолчанию      | Описание                                        |
|---------------|:-----------:|-------------------|-------------------------------------------------|
| `BOT_TOKEN`   | ✅          | —                 | Токен бота от [@BotFather](https://t.me/BotFather) |
| `ADMIN_IDS`   | ✅          | —                 | Telegram ID администраторов через запятую       |
| `DEFAULT_TZ`  | —           | `Europe/Moscow`   | Часовой пояс для ввода дат                      |
| `DB_PATH`     | —           | `data/events.db`  | Путь к файлу SQLite                             |

## Формат события

Сообщение администратора в личных сообщениях:

```
ГГГГ-ММ-ДД ЧЧ:ММ | длительность_мин | Название | Описание | Локация
```

- **дата и время** — обязательны, в часовом поясе `DEFAULT_TZ`;
- **длительность** — в минутах, необязательна (по умолчанию 60);
- **название** — обязательно; **описание** и **локация** — необязательны.

Если формат не распознан, бот покажет шаблон и попросит повторить.

## Структура проекта

```
.
├── bot.py         # точка входа: aiogram 3, обработчики /start, создание событий
├── config.py      # загрузка .env: BOT_TOKEN, ADMIN_IDS, DEFAULT_TZ, DB_PATH
├── db.py          # SQLite (aiosqlite): события, подписки, каскадная очистка
├── links.py       # event_id, deep links, Google Calendar URL, генерация .ics
├── scheduler.py   # APScheduler: напоминания, восстановление, автоудаление
├── Dockerfile
├── compose.yaml
├── requirements.txt
├── .env.example
└── .github/workflows/docker-build.yml   # CI: сборка образа в GHCR
```

## Стек

- [aiogram 3](https://docs.aiogram.dev/) — асинхронный Telegram Bot API (polling)
- [aiosqlite](https://github.com/omnilib/aiosqlite) — SQLite
- [APScheduler](https://apscheduler.readthedocs.io/) — планирование напоминаний
- [python-dotenv](https://github.com/theskumar/python-dotenv) — конфигурация

Без веб-серверов и платных API: всё работает через polling и стандартный `.ics`.

## Лицензия

[MIT](LICENSE)