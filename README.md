# Torrent Manager (RuTracker → qBittorrent)

Открытый проект для автоматического обновления торрентов с RuTracker и добавления их в qBittorrent.

Есть веб-интерфейс, планировщик проверок и **Telegram-бот** для уведомлений об ошибках, обновлениях раздач, добавлении в клиент и завершении скачивания.

В репозитории:

- `app.py` — веб-интерфейс (Flask): задачи, настройки, логи, расписание.
- `rutracker_feed.py` — чтение публичной Atom-ленты и проверка magnet-ссылок.
- `telegram_bot.py` — встроенный Telegram-бот уведомлений.
- `update_torrent.py` — отдельный скрипт для одной раздачи в режиме web.

## Возможности

- Несколько задач RuTracker из браузера (своя ссылка и `SAVE_PATH`).
- Проверка обновлений конкретных тем через публичную Atom-ленту RuTracker и добавление magnet-ссылок в qBittorrent.
- В режиме Atom аккаунт RuTracker и Chromium не требуются. Доступ к qBittorrent задаётся в настройках UI.
- Проверка вручную или по расписанию.
- Замена старого торрента в qBittorrent без удаления уже скачанных файлов.
- **Telegram-бот**: токен в настройках сайта, фильтры в самом боте (`/settings`).
- При замене раздачи уведомление содержит заголовок обновления из Atom. В резервном режиме web используется цитата автора, если страница темы доступна.
- Уведомление, когда новая серия (торрент) скачана на 100%.
- Запуск через Docker Compose.

## Требования

- Docker и Docker Compose (или Python 3.12+ для локального запуска).
- qBittorrent с включённым Web UI API.
- Аккаунт RuTracker нужен для резервного режима web.
- Для уведомлений: бот от [@BotFather](https://t.me/BotFather).

## Быстрый старт (Docker)

1. Скопируйте окружение: `cp .env.example .env`
2. Задайте в `.env` свои `SECRET_KEY`, `ADMIN_USER`, `ADMIN_PASSWORD`
3. Запуск: `docker compose up -d --build`
4. Откройте `http://localhost:5000` (или IP сервера и порт `5000`)

## Telegram-бот

1. Создайте бота у [@BotFather](https://t.me/BotFather) и скопируйте токен.
2. В веб-интерфейсе: **Настройки** → вставьте токен → включите уведомления → **Сохранить**.
3. Напишите боту `/start`.
4. Команда `/settings` — какие события присылать:
   - все логи;
   - ошибки;
   - замена торрента (с заголовком обновления из Atom или цитатой автора в режиме web);
   - добавление в qBittorrent;
   - **скачивание завершено (100%)**.
5. Кнопка **Проверить Telegram** отправляет тестовое сообщение.

## Переменные окружения

См. `.env.example`: `SECRET_KEY`, `ADMIN_USER`, `ADMIN_PASSWORD`, `DATA_DIR`, `APP_TIMEZONE`, таймауты FlareSolverr.

Токен Telegram хранится в настройках веб-UI (база `data/app.db`), не в `.env`.

## Нагрузка FlareSolverr на диск

Основной режим `RUTRACKER_SOURCE=atom` читает общедоступную ленту RuTracker, сопоставляет точный ID темы и получает magnet-ссылку на новую версию. Можно необязательно задать ID раздела в настройках задачи, чтобы использовать отдельную Atom-ленту. Если тема отсутствует в текущей ленте, задача ожидает следующую публикацию. Лента содержит ограниченное число последних обновлений, поэтому отсутствие темы не подтверждает актуальность более старой версии торрента.

Для перехода с прежней версии остановите контейнер браузера и обновите приложение:

```bash
docker compose --profile browser stop flaresolverr
docker compose up -d --build torrent_manager
```

Режим `RUTRACKER_SOURCE=web` оставлен для случаев, когда требуется прежняя проверка страниц и сохранённая авторизация. Для его запуска включите профиль браузера:

```bash
docker compose --profile browser up -d --build
```

### Настройки резервного режима web

Torrent Manager использует временные экземпляры Chromium, которые FlareSolverr закрывает после каждого запроса, включая ошибки. Запросы к браузеру выполняются последовательно. При обрыве соединения с FlareSolverr новые запросы временно приостанавливаются, чтобы дать предыдущему браузеру завершиться. Если сервер отвечает ошибкой таймаута браузера, следующая попытка возможна через `FLARESOLVERR_FAILURE_COOLDOWN` секунд (по умолчанию 300). Таймаут одного запроса задаётся в `FLARESOLVERR_TIMEOUT` (150 секунд).

В Docker Compose для FlareSolverr выделено до 2 ГБ RAM (`FLARESOLVERR_MEMORY_LIMIT`) и до двух ядер CPU (`FLARESOLVERR_CPU_LIMIT`), запрещён swap контейнера и установлен лимит 512 процессов и потоков. Для каталога `/tmp` используется `tmpfs`. Healthcheck проверяет доступность API FlareSolverr без запуска браузера.

Чтобы применить конфигурацию режима web, пересоздайте оба контейнера из каталога проекта на Docker-сервере.

```bash
docker compose --profile browser up -d --build --force-recreate flaresolverr torrent_manager
docker stats flaresolverr
```

Сравните изменения `BLOCK I/O`, `MEM USAGE` и `PIDS` во время проверки и после её завершения. `BLOCK I/O` — накопленный объём ввода-вывода с момента создания контейнера.

## Автономный скрипт

`update_torrent.py` читает переменные `QB_HOST`, `QB_USER`, `QB_PASS`, `RUTRACKER_USER`, `RUTRACKER_PASS` и при необходимости `RUTRACKER_URL`, `SAVE_PATH`.

```bash
export QB_HOST="http://127.0.0.1:8080"
export QB_USER="admin"
export QB_PASS="your_password"
export RUTRACKER_USER="your_login"
export RUTRACKER_PASS="your_password"
python update_torrent.py
```

## Запуск без Docker

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

## Безопасность

- Не коммитьте пароли и `.env`.
- В git должен быть только `.env.example`.
- Смените пароли, если они когда-либо светились в логах.

## Лицензия

MIT. Подробности в файле `LICENSE`.
