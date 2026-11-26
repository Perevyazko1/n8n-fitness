# CLAUDE.md

Заметки для Claude Code по этому репозиторию.

## Что это

Наш self-hosted **n8n** на `n8n-fitness.ru` (Docker Compose) — общая платформа для всех
автоматизаций. Исторически первым был фитнес-бот (отсюда имя репо и домена), но теперь
на этом же n8n живут и другие, не связанные с фитнесом проекты.

Сами workflow'ы живут в БД n8n и конфигурируются в UI; в репо — их JSON-экспорты
(импорт/переимпорт делает пользователь), плюс общая инфраструктура.

## Структура

**Корень — только общая инфраструктура:**

- `docker-compose.yml` — сервисы `n8n` + `db` (Postgres) + `api` (Django), общая сеть
- `nginx-n8n.conf` — vhost: `/` → n8n, `/api/` → Django (встраивается в существующий nginx)
- `backend/` — **Django fitness-api** (Postgres): API Mini App фитнес-бота, кроны бота
  (`/api/cron/*`), склейка Reels (`/api/reels/assemble`). Общий сервис, остаётся в корне
  (на него завязаны compose и `deploy.sh` на сервере).
- `.env.example` — шаблон, реальный `.env` в git не коммитится
- `README.md` — инструкция по деплою инфры
- `WORKLOG.md` — заметки по инфре/серверу (nginx, TLS, Safe Browsing и т.п.)
- `.github/workflows/` — деплой на прод по пушу в `main`
- `.gitignore` — `.env`, `.idea/`, `data/`, `.DS_Store`

**Проекты — по папке на автоматизацию:**

| Папка | Что это | Статус |
|---|---|---|
| `fitness-bot/` | фитнес-ассистент: бот `Fitness_Bot_Phase_3_PG_v2.json`, кроны через Django, `MIGRATION_PLAN.md`; легаси в `archive/` | живой |
| `vocab-bot/` | отдельный Telegram-бот, 1000 английских слов по Leitner-SRS (таблицы `vocab_*`) | — |
| `flightwatch/` | мониторинг авиацен под поездки (6 воркфлоу; новый — VN3: Питер → Нячанг/Дананг, январь 2027) | в работе |
| `ryzh-content/` | контент-холдинг Рыжа: ТГ-канал `@ryzh_trener` (разведка доноров → черновик с картинкой → апрув), связка с роликами `../ryzh-promo`, `sql/`, `tests/` | в работе |
| `miraphone/` | клиент Мирафон: страница-радар `radar.html` | клиентский |
| `popkorn/` | аналитика ТГ-канала POPKORN и конкурентов | разовый срез |
| `kaspi-pay/` | учёт трат по выписке Kaspi Gold: PDF в бот → n8n → Postgres, + Mini App | в работе |
| `housewatch/` | автопоиск жилья у моря во Вьетнаме (Chotot + Muaban → фильтр 2PN/пляж/бюджет/помесячно → Telegram; Facebook-группы — сборщик `fb-collector/` на Mac → `HouseWatch_FB` → Telegram; Airbnb — вручную) | в работе |

В каждой папке — воркфлоу проекта (один или несколько), его SQL/страницы и **один
`WORKLOG.md`**: что где лежит, состояние, грабли, что дальше. Детали проекта — там, а не здесь.

## Новые автоматизации — правило

- Новая автоматизация → **новая папка в корне** (kebab-case, по смыслу, не `misc/`) со своими
  воркфлоу-JSON и своим `WORKLOG.md`. Строку о ней — в таблицу проектов выше.
- В существующую папку — **только если это развитие того же проекта** (новый крон бота,
  новая версия того же флоу). Сомневаешься — спроси пользователя.
- JSON-экспорты, SQL и заметки **в корень не класть** и общий ворклог не дописывать заметками
  проектов. Корневой `WORKLOG.md` — только про инфру.
- Устаревшие воркфлоу проекта — в его `archive/`, не удалять.
- Имена JSON-файлов не переименовывать: они совпадают с именами воркфлоу в n8n.
- Общий бэкенд-код (Django) — в корневом `backend/`, даже если эндпоинт нужен одному проекту.

ВАЖНО (обновлено 2026-06-05): раньше репо был «только инфра, без кода». Теперь тут
ОСОЗНАННО живёт Python/Django-бэкенд в `backend/` — это часть переезда на нормальную БД.
НЕ путать с старым TS-скаффолдингом (`src/`, `package.json`), который был мусором и удалён;
`backend/` — наоборот, основной код API, его не трогаем без причины.

## Правила работы

**Разделение ролей:**

- **Локальная машина:** Claude вносит изменения в файлы репо. Пользователь сам
  делает `git add` / `git commit` / `git push`. Никогда не запускай пишущие
  git-команды (commit, push, tag, reset, rebase) — только чтение
  (`git status`, `git diff`, `git log`).
- **VPS (сервер):** Claude работает **только в read-only**. Разрешено:
  `docker compose ps/logs`, `cat`, `ls`, чтение конфигов, диагностика.
  **Запрещено:** редактировать файлы на сервере, делать `docker compose up/down`
  самостоятельно без явной просьбы, править env, перезапускать сервисы.
  Любая правка идёт через цикл: правка локально → пользователь коммитит и
  пушит → пользователь делает `git pull` и применяет на сервере.

**Прочее:**

- Не плоди файлы без запроса (особенно `*.md`, доки, планы).
- Не возвращай в репо удалённое: старый **TS**-скаффолдинг (`src/`, `tsconfig.json`,
  `package.json`) был мусором и намеренно вычищен. (Это НЕ про `backend/` — там Python/Django,
  он легитимный, см. выше.)
- Секреты и IP — только через `.env`, не хардкодить в `docker-compose.yml`.

## Текущее состояние инфраструктуры

- Сервер: `217.60.61.145`, Ubuntu 24.04, Docker 29.3.0, Compose v5.1.0.
- Домен: `n8n-fitness.ru`. A-records `@` и `www` → `217.60.61.145`.
- На сервере уже работает host-network контейнер `nginx`
  (конфиг `/root/nginx/nginx.conf`, сейчас в нём только наши vhost-блоки).
  Наш домен фронтит он — vhost добавляем туда.
- TLS: certbot 2.9.0 на хосте, тома `/etc/letsencrypt` уже монтируются в
  контейнер nginx. Сертификат на `n8n-fitness.ru` выпускается через
  `certbot certonly --webroot -w /var/www/certbot`.
- n8n биндится **только** на `127.0.0.1:5678`. Наружу не торчит.
- Таймзона: `Europe/Moscow`.

## Чужие сервисы на сервере (не трогать)

- `nginx` (host net) — общий фронт, конфиг `/root/nginx/nginx.conf`
- `django-back` (8000), `vacuum_remote` — другой проект
- `3x-ui` (2053), `amnezia-wg` (51820/51821), `mtproto-proxy` (993)
- Менять их конфиги нельзя без явной просьбы; правка `nginx.conf` — только
  добавление наших vhost-блоков из `nginx-n8n.conf`.

## Версии и совместимость n8n

- Образ: `n8nio/n8n:latest`.
- `N8N_BASIC_AUTH_*` **не использовать** — удалены в n8n 1.0+. Авторизация
  через owner-аккаунт, который n8n создаёт при первом заходе в UI.
- `version:` в compose не указывать — Compose v2 ругается, поле игнорируется.
- `N8N_ENCRYPTION_KEY` обязателен и должен быть стабильным: при его потере
  все сохранённые credentials становятся нечитаемы.

## Полезные команды

```bash
docker compose config -q          # валидация compose
docker compose up -d              # старт
docker compose logs -f n8n        # логи
docker compose ps                 # статус
docker compose pull && docker compose up -d   # обновление образа
```

Разовая чистка истории выполнений n8n (`database.sqlite` пухнет от payload'ов —
у нас в них целые дневники и ответы LLM). Окно хранения задано в compose
(7 дней / 2000 запусков), VACUUM включается только на один старт:

```bash
docker compose up -d n8n                                  # применить новое окно хранения
# подождать, пока прунинг удалит старое (soft delete раз в 60 мин, hard — раз в 15)
N8N_SQLITE_VACUUM=true docker compose up -d n8n            # отдать место обратно ФС
docker compose up -d n8n                                   # вернуть vacuum в false
ls -la /var/lib/docker/volumes/n8n-fitness_n8n_data/_data/database.sqlite
```

Бэкап тома:

```bash
docker run --rm -v n8n-fitness_n8n_data:/data -v $PWD:/backup alpine \
  tar czf /backup/n8n-backup-$(date +%F).tar.gz -C /data .
```

## Mini App (фронт) — отдельный репозиторий

Фронтенд Telegram Mini App живёт в соседнем репо **`../n8n-fitness-scan`**
(ванилла HTML/JS/CSS, GitHub Pages). Там же — план многостраничного приложения
(дашборд / еда / тренировка) и трекер прогресса: см. `../n8n-fitness-scan/CLAUDE.md`.

Со стороны n8n (`fitness-bot/`) под эти страницы нужно добавить **читающие/пишущие вебхуки**
(сейчас вебхуки только пишут). Целевые эндпоинты и JSON-контракты —
в `../n8n-fitness-scan/CLAUDE.md` (раздел «Контракты»):
- `POST /webhook/dashboard` — переиспользует расчёт из `Build Context` (Phase 3);
- `POST /webhook/food-log` — записи `food_log` за сегодня;
- `POST /webhook/workout-today` + `POST /webhook/toggle-exercise` — план + галочки,
  требует нового листа `workout_done (date, block_num, exercise, done, updated_at)`.

Контракты держим стабильными — это API для будущего переезда Sheets → БД.

## Доступ к UI (с 2026-10-26)

Google Safe Browsing пометил домен «обманные страницы» из-за публичной формы логина
n8n. Теперь весь vhost за basic auth (`satisfy any`, без пароля с VPN `172.17.0.3`),
публичны только `/webhook*/`, `/api/`, `/django-static/`, `/healthz`, `robots.txt`,
а также MCP n8n (`/mcp-server/`, `/mcp-oauth/`, `/.well-known/oauth-*`) — там своя OAuth-авторизация.
htpasswd — `/etc/letsencrypt/n8n-fitness.htpasswd` (единственный каталог хоста,
смонтированный в nginx-контейнер). Не открывать UI n8n / Django admin наружу.
