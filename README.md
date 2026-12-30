# ByMeVPN Media

Telegram-бот рекламной программы ByMeVPN для авторов TikTok, Instagram Reels и YouTube Shorts.

Принимает заявки на ролики с рекламным баннером, хранит доказательства, ведёт очередь ручной проверки, начисляет вознаграждения в рублях и обрабатывает заявки на ручные выплаты.

## Реализовано

- Главное меню и разделы ставок, баннеров, роликов, аккаунтов, выплат и правил на Telegram Rich Messages.
- До трёх аккаунтов автора; подача ролика: аккаунт → ссылка → запись экрана.
- Приём видео или MP4-документа и уведомление администраторов.
- Ручная модерация: принятие с числом просмотров и категорией либо отказ с причиной.
- Округление просмотров вниз по тарифным ступеням программы.
- Начисления и резервы в журнале операций SQLite.
- Персональная ссылка в основной бот: `https://t.me/ByMeVPNbot?start=ref_<telegram_user_id>`.
- Реквизиты СБП и банковской карты с шифрованием Fernet.
- Ручные заявки на выплату; повторная обработка блокируется транзакцией SQLite.
- Команды администратора для ставок, персональных надбавок и получения Telegram `file_id`.
- Незавершённые диалоги сохраняются в SQLite и переживают рестарт контейнера.

## Границы автоматизации

Проверка статистики TikTok, Instagram и YouTube выполняется человеком по записи экрана. Бот не обращается к API социальных платформ и не определяет просмотры автоматически.

Бот не переводит деньги. Владелец вручную отправляет перевод и только затем отмечает заявку выполненной. Переходы по персональным ссылкам обрабатывает основной ByMeVPN-бот; Media-бот не импортирует покупки и реферальную выручку из его базы.

## Стек и хранение

- Python 3.11+, aiogram 3.31.0, Telegram Rich Messages.
- SQLite + WAL; Fernet для шифрования реквизитов.
- Docker Compose.

База: `./data/media_bot.sqlite3`. Каталог `./data` подключён как постоянный volume. Не удаляйте его при обновлении. В SQLite хранятся состояния FSM, анкеты, заявки, ролики, начисления и зашифрованные реквизиты.

## Первый запуск на VPS

Требуются Docker Engine и Docker Compose plugin.

1. Клонируйте репозиторий:

   ```bash
   sudo git clone https://github.com/Brof14/ByMeVPN-Media.git /opt/ByMeVPN-Media
   cd /opt/ByMeVPN-Media
   ```

2. Создайте конфигурацию:

   ```bash
   sudo cp .env.example .env
   sudo nano .env
   sudo chmod 600 .env
   ```

3. Заполните `BOT_TOKEN`, `ADMIN_IDS` и `PAYOUT_ENCRYPTION_KEY`.

   Сгенерировать ключ Fernet:

   ```bash
   python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
   ```

   Сохраните ключ отдельно. Не меняйте его после сохранения реквизитов — без исходного ключа расшифровать их невозможно.

4. После запуска задайте реальные ставки командами `/setrate general <сумма>` и `/setrate vpn <сумма>`. Сумма указывается в рублях за 1 000 подтверждённых просмотров. Нулевая ставка блокирует принятие ролика с начислением.

## Одна команда для обновления и запуска

После заполнения `.env` эта команда подходит и для первого запуска, и для всех следующих обновлений:

```bash
sudo bash -lc 'set -euo pipefail; cd /opt; if [ -d ByMeVPN-Media/.git ]; then git -C ByMeVPN-Media pull --ff-only; else git clone https://github.com/Brof14/ByMeVPN-Media.git ByMeVPN-Media; fi; cd /opt/ByMeVPN-Media; grep -Eq "^BOT_TOKEN=.+$" .env; grep -Eq "^ADMIN_IDS=[0-9]+(,[0-9]+)*$" .env; grep -Eq "^PAYOUT_ENCRYPTION_KEY=.+$" .env; docker compose up -d --build; docker compose ps'
```

Контейнер пересобирается и запускается в фоне. База в `./data` сохраняется при пересборке.

## Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `BOT_TOKEN` | Токен Media-бота от @BotFather |
| `BOT_USERNAME` | Username Media-бота без `@` |
| `PRODUCT_BOT_USERNAME` | Username основного бота, по умолчанию `ByMeVPNbot` |
| `BRAND_NAME` | Название продукта |
| `CAMPAIGN_HASHTAG` | Хэштег рекламной кампании |
| `ADMIN_IDS` | Telegram ID администраторов через запятую |
| `PAYOUT_ENCRYPTION_KEY` | Постоянный Fernet-ключ |
| `MIN_PAYOUT_RUB` | Минимальная сумма выплаты; `0` — без порога |
| `SUPPORT_USERNAME` | Username поддержки |
| `BANNER_PRICE_TRIAL_FILE_ID` | Видео баннера «Цена и пробный» |
| `BANNER_WHITELISTS_FILE_ID` | Видео баннера «Белые списки» |
| `HERO_VIDEO_FILE_ID` | Необязательное видео главного экрана |
| `DB_PATH` | SQLite-путь, по умолчанию `data/media_bot.sqlite3` |
| `LOG_LEVEL` | Уровень логирования |

Получить Telegram `file_id`: отправьте боту `/fileid` от имени администратора, затем пришлите видео или MP4-документ. Скопируйте ID в нужную переменную `.env` и повторно выполните команду развёртывания.

## Premium Emoji

Используется один минималистичный набор `TgAndroidIcons` из [Zulut30/premium-telegram-emoji](https://github.com/Zulut30/premium-telegram-emoji). Роли и проверенные ID находятся в `emoji-style.json`, рендеринг централизован в `bot_emojis.py`. Custom emoji передаются через Telegram HTML `<tg-emoji>` с Unicode fallback.

Telegram разрешает ботам отправлять custom emoji в личные чаты, группы и супергруппы, если владелец бота имеет Telegram Premium или у бота есть дополнительный username, приобретённый через Fragment. При отказе Bot API бот повторяет отправку с Unicode-символами. [Telegram Bot API](https://core.telegram.org/bots/api#html-style).

## Команды

| Команда | Доступ | Назначение |
| --- | --- | --- |
| `/start`, `/menu` | Все | Главное меню |
| `/cancel` | Все | Отменить текущий ввод |
| `/admin` | Администраторы | Панель управления |
| `/setrate general 10` | Администраторы | Обычная ставка, ₽ за 1 000 просмотров |
| `/setrate vpn 20` | Администраторы | Ставка за ролик о VPN |
| `/setbonus <user_id> <percent>` | Администраторы | Персональная надбавка 0–200 % |
| `/fileid` | Администраторы | Получить file_id видео |

Числа `10` и `20` — примеры, а не утверждённые ставки программы.

## Округление просмотров

| Фактические просмотры | Шаг округления вниз |
| --- | ---: |
| До 50 000 | 10 000 |
| До 100 000 | 25 000 |
| До 1 000 000 | 100 000 |
| От 1 000 000 | 500 000 |

Например, 33 000 просмотров учитываются как 30 000. За один ролик выплата производится один раз.

## Администрирование и безопасность

- Полные реквизиты отправляются только пользователям из `ADMIN_IDS`.
- Не добавляйте `.env`, SQLite-файлы и ключ шифрования в Git.
- Ограничьте доступ к файлу `.env`, базе и резервным копиям.
- Сохраняйте `data/` и `.env` перед переносом сервера.
- Логи: `cd /opt/ByMeVPN-Media && docker compose logs -f --tail=100 media-bot`.
- Остановка: `cd /opt/ByMeVPN-Media && docker compose down`. Не используйте `docker compose down -v`, если нужно сохранить данные.

## Проверки

```bash
python -m pip install -r requirements.txt
python -m py_compile main.py storage.py bot_emojis.py
python -m unittest discover -s tests -v
```

GitHub Actions запускает компиляцию и тесты при push в `main` и при открытии pull request.
