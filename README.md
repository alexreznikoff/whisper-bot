# Telegram Whisper Bot

Telegram-бот для распознавания речи через Groq API.

## Возможности

- Расшифровка голосовых сообщений, «кружков» и аудиофайлов.
- Управление доступом из бота: одобрение заявок, добавление по ID, список пользователей и отзыв доступа.
- Выбор языка и модели распознавания.

## Ограничения сервисов

- Groq Free Tier (`whisper-large-v3` и `whisper-large-v3-turbo`): [до 20 запросов в минуту, 2000 в сутки; до 2 часов аудио в час и 8 часов в сутки](https://console.groq.com/docs/rate-limits).
- Размер файла в Groq Free Tier — до [25 МБ](https://console.groq.com/docs/speech-to-text).
- Ограничение Telegram Bot API: скачивание файлов до [20 МБ](https://core.telegram.org/bots/api#getfile).

## Настройка

Значения по умолчанию ориентированы на Groq Free Tier.

1. Создайте бота через [@BotFather](https://t.me/BotFather) в Telegram и получите токен.
2. Создайте API-ключ в [Groq Console](https://console.groq.com/keys).
3. Скопируйте пример настроек:

   ```bash
   cp .env.example .env
   ```

4. Заполните `.env`:

   | Переменная | Назначение | Обязательность | По умолчанию |
   | --- | --- | --- | --- |
   | `BOT_TOKEN` | Токен Telegram-бота | Да | — |
   | `GROQ_API_KEY` | API-ключ Groq | Да | — |
   | `ADMIN_ID` | Telegram ID администратора бота | Да | — |
   | `LANGUAGE` | Код языка записи, например `ru`, `en`, `de`, или `auto` для автоопределения | Нет | `ru` |
   | `TIMEZONE` | Таймзона в формате IANA, например `Europe/Moscow`, `UTC`, `Asia/Yekaterinburg` | Нет | `Europe/Moscow` |
   | `MAX_CONCURRENT_REQUESTS` | Число одновременно обрабатываемых ботом записей | Нет | `1` |
   | `WHISPER_MODEL` | Модель: `whisper-large-v3` или `whisper-large-v3-turbo` | Нет | `whisper-large-v3-turbo` |
   | `LOG_LEVEL` | Уровень логирования: `debug`, `info`, `warning`, `error`, `critical` | Нет | `info` |

Необязательные параметры можно не задавать — будут использованы значения из таблицы.
База хранится на хосте в `data/whisperbot.db`

## Локальный запуск

Из корня проекта:

```bash
uv sync --locked
uv run python -m app.main
```

## Запуск Docker Compose

После заполнения `.env` запустите контейнер:

```bash
docker compose up -d --build
```

Просмотр логов:

```bash
docker compose logs -f whisper-bot
```

После изменения `.env` пересоздайте контейнер:

```bash
docker compose up -d --force-recreate
```

Остановка и удаление контейнера и сети Compose:

```bash
docker compose down
```

## Использование и особенности

- Команда `/start` доступна всем и показывает собственный Telegram ID.
- Администратор всегда имеет доступ к функционалу. В личном чате с ботом ему также доступны команды управления пользователями.
- Обычные видео и файлы, отправленные как документы, не обрабатываются.
- Если файл не удаётся скачать, в том числе из-за размера, бот сообщает: «Не удалось скачать файл».
- Бот работает через long polling, публичный адрес не нужен.
