# WORKLOG — инфраструктура

Сервер, nginx, TLS, общий n8n. Заметки по конкретным автоматизациям — в `WORKLOG.md` их папок
(см. таблицу проектов в `CLAUDE.md`).

- [OpenAI: аккаунт, кред и бесплатная квота](#openai-аккаунт-кред-и-бесплатная-квота) — какие модели бесплатно и сколько, кто что использует, 09.11.2026
- [MCP n8n для Claude Desktop: дырка в basic auth](#mcp-n8n-для-claude-desktop-дырка-в-basic-auth) — какие пути открыты и грабли с bind-mount nginx.conf, 25.11.2026
- [Safe Browsing: «Опасный сайт» на n8n-fitness.ru](#safe-browsing-опасный-сайт-на-n8n-fitnessru) — UI n8n закрыт паролем, запрос в Google, 26.10.2026

---

## MCP n8n для Claude Desktop: дырка в basic auth

Состояние на **25.11.2026**. Claude Desktop не мог подключить MCP-сервер n8n
(`https://n8n-fitness.ru/mcp-server/http`): после 26.10 весь vhost закрыт basic auth (см. ниже).

**Что открыто** (новый `location ~ ^/(mcp-server|mcp-oauth|\.well-known/oauth-[a-z-]+)(/|$)`
в `nginx-n8n.conf` и на сервере, `auth_basic off` + `proxy_buffering off`):
- `/mcp-server/http` — сам MCP; без токена n8n отвечает 401 `Bearer realm="n8n MCP Server"`;
- `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource[/mcp-server/http]` —
  дискавери, сюда ходит клиент;
- `/mcp-oauth/{authorize,token,register,revoke}` — OAuth n8n; `token`/`register` дёргают серверы
  Anthropic, пароль nginx они ввести не могут — поэтому и нужен был обход.

Пути взяты из метаданных самого n8n (`curl 127.0.0.1:5678/.well-known/oauth-authorization-server`).
Формы логина там нет (JSON/401) — Safe Browsing не должен ругаться. UI n8n и `/admin` — по-прежнему 401.
Страница согласия OAuth — часть UI, браузер при подключении один раз спросит basic-пароль.
В n8n должен быть включён Settings → MCP access.

**Грабли: nginx-контейнер монтирует один файл, read-only** (`/root/nginx/nginx.conf → /etc/nginx/nginx.conf:ro`).
- `sed -i` и редакторы, которые пишут новый файл, меняют inode → контейнер продолжает видеть
  СТАРЫЙ файл, `nginx -t`/`reload` проверяют и грузят старую версию, правка «не работает».
- Записать изнутри контейнера нельзя (ro).
- Правильно: писать в тот же inode (`cat new > nginx.conf`), тогда хватит `nginx -t && nginx -s reload`.
  Если inode уже сменился — только `docker restart nginx` (пара секунд простоя, `restart=always`).
- Проверить новый конфиг ДО рестарта: `docker run --rm --network host -v /root/nginx/nginx.conf:/etc/nginx/nginx.conf:ro
  -v /etc/letsencrypt:/etc/letsencrypt:ro nginx:latest nginx -t`.
- Понять, что контейнер видит: `docker exec nginx grep -c <строка> /etc/nginx/nginx.conf` против того же на хосте.

**Бэкап**: `/root/nginx/nginx.conf.bak-2026-11-25` (и дубль `nginx.conf.container-bak-2026-11-25` — можно удалить).
Откат: `cat /root/nginx/nginx.conf.bak-2026-11-25 > /root/nginx/nginx.conf && docker restart nginx`.

Проверено после рестарта: well-known → 200 JSON, `/mcp-oauth/register` GET → 405 (дошло до n8n),
POST `/mcp-server/http` без токена → 401 Bearer, `/` и `/admin/` → 401 basic, `/healthz`, `robots.txt` → 200.
Подключение в Claude Desktop — проверить при следующем заходе.

**27.11.2026 — Safe Browsing пометил домен повторно, из-за этой дырки.** Префиксные location'ы
открывали любой путь под `/mcp-server/`, `/mcp-oauth/`, `/.well-known/oauth-*`, а на неизвестный GET
n8n отдаёт HTML-оболочку UI (= страницу входа n8n): `GET /mcp-server/http`, `/mcp-oauth/x`,
`/.well-known/oauth-protected-resource` → 200 text/html. Теперь открыты только точные пути:
`/mcp-oauth/{authorize,token,register,revoke}`, `/.well-known/oauth-authorization-server`,
`/.well-known/oauth-protected-resource/mcp-server/http`, `= /mcp-server/http` (GET → 405).
Проверка после любой правки: ни один публичный путь не должен отдавать `text/html` от n8n.

---

## Safe Browsing: «Опасный сайт» на n8n-fitness.ru

Состояние на **26.10.2026**. Chrome показывал красную страницу «Опасный сайт» на n8n-fitness.ru.
В Search Console → «Проблемы безопасности»: «Обманные страницы», URL с проблемами — «Отсутствует».

---

### 1. Причина

Взлома нет. Проверено: nginx проксирует только в n8n (:5678) и Django (:8001), чужих location
и внедрённых скриптов нет, контейнеры без рестартов, в логах только фон сканеров
(`/.git/config`, `/.env`, `/wp-login.php`).

Ложное срабатывание: краулер Google видел на `/` форму логина n8n с брендом
«n8n.io - Workflow Automation» на чужом домене (да ещё с «n8n» в имени) — для автоматики это
копия чужой страницы входа, то есть фишинг. Django `/admin` — ещё одна открытая форма логина.

---

### 2. Что сделано

- **nginx** (`/root/nginx/nginx.conf` на сервере, копия — `nginx-n8n.conf` в репо): весь vhost
  за `satisfy any` + basic auth, без пароля — с VPN amnezia-wg (`172.17.0.3`).
  Публичны только `/webhook/`, `/webhook-test/`, `/webhook-waiting/`, `/api/`,
  `/django-static/`, `/healthz` и `robots.txt` (`Disallow: /`).
  С 2026-11-25 ещё MCP-сервер n8n для коннектора Claude: `/mcp-server/`, `/mcp-oauth/`,
  `/.well-known/oauth-*` — авторизацию там делает сам n8n (OAuth/Bearer), basic auth её ломал.
- **htpasswd** — `/etc/letsencrypt/n8n-fitness.htpasswd`, логин `andrey`. Лежит там, потому что
  это единственный каталог хоста, смонтированный в nginx-контейнер (его compose не наш).
  Пароль в репо и ворклог не пишу.
- **Бэкап** старого конфига: `/root/nginx/nginx.conf.bak-2026-10-26`.
  Откат: `cat` бэкапа в `nginx.conf` → `docker exec nginx nginx -t && docker exec nginx nginx -s reload`.
- Проверено после применения: без пароля `/`, `/rest`, `/admin` → 401; с паролем → 200;
  вебхуки проходят (ассистент на визитке и Telegram-бот ответили). `/api/` отдаёт 401
  `missing initData` — это сам Django на запрос не из Mini App, не nginx.
- Исправлен устаревший путь к конфигу nginx в `CLAUDE.md` и `README.md`
  (`/root/vacuum_remote/...` → `/root/nginx/nginx.conf`), в `CLAUDE.md` — раздел «Доступ к UI».
- Коммит `56b6a8d`, запушен.
- В Search Console отправлен запрос на проверку.

---

### 3. Что дальше

1. Ждать ответ Google (обычно 1–3 дня) — почта и Search Console → «Проблемы безопасности».
2. Если откажут — разобрать их ответ. Запасной вариант: увести UI n8n на поддомен/домен
   без «n8n» в имени.
3. Не открывать UI n8n и Django `/admin` наружу при будущих правках nginx — иначе пометка вернётся.

---

## OpenAI: аккаунт, кред и бесплатная квота

Состояние на **09.11.2026** (со скрина настроек аккаунта).

**Кред в n8n:** `openAiApi` **`SkPovYGQlL1P1Ft5`** («OpenAI account») — один на все воркфлоу. Звать
HTTP-нодой: `POST https://api.openai.com/v1/chat/completions`, `authentication: predefinedCredentialType`,
`nodeCredentialType: openAiApi`, тело `={{ JSON.stringify($json.request) }}` (пример — `kaspi-pay`, нода `Classify LLM`).

**Бесплатная дневная квота** — аккаунт участвует в программе «free daily usage on traffic shared with OpenAI»
(в обмен на передачу трафика OpenAI для обучения):

| Группа | Лимит в день | Модели |
|---|---|---|
| большие | **250 тыс. токенов** суммарно | gpt-5.4, gpt-5.2, gpt-5.1, gpt-5, gpt-4.1, gpt-4o, o1, o3 |
| mini/nano | **2,5 млн токенов** суммарно | gpt-5.4-mini, gpt-5.4-nano, gpt-5-mini, gpt-5-nano, gpt-4.1-mini, gpt-4.1-nano, gpt-4o-mini, o3-mini, o4-mini |

- Сверх лимита и **любые другие модели** (в т.ч. картинки `gpt-image-*`) — по обычному прайсу с баланса.
  Баланс на 09.11 — **чуть больше $5**.
- Раз трафик уходит в OpenAI — **не слать туда секреты и персональные данные** (пароли, токены, паспортные
  данные, номера карт).
- По умолчанию для текстовых задач — **`gpt-5-mini`** (mini-группа, 2,5 млн/день хватает с запасом).
  `reasoning_effort: 'low'` — рассуждения тоже считаются токенами.

**Кто что использует:**

| Проект | Модель | Платно? |
|---|---|---|
| `kaspi-pay` — категории трат | gpt-5-mini | квота |
| `ryzh-content` — тексты постов, сцены | gpt-5-mini | квота |
| `ryzh-content` — картинки (`Ryzh_Image_API`, Post Draft) | gpt-image-2, medium | **да**, ≈ $0,06 за картинку |
| `housewatch` — условия из текста объявлений (залог, оплата, срок) | gpt-5-mini | квота, ~10–20 тыс. токенов в день |
| `fitness-bot`, `vocab-bot` | см. их воркфлоу | — |

**Грабли:** локальный `OPENAI_API_KEY` на маке — **другая организация, без кредитов и без квоты**
(`insufficient_quota`). Живые вызовы проверять только через n8n.


## 2026-11-18 — коллизия хоста `db` с serotonin

`/root/serotonin/docker-compose.yml` подключает свой сервис `db` к нашей сети `n8n-fitness_default`
(external). Docker DNS отдаёт по имени `db` то `fitness-db`, то `serotonin-db` → периодически
`password authentication failed for user "fitness"` (в логах serotonin-db: `Role "fitness" does not exist`).
Фикс: обращаться к базе по имени контейнера `fitness-db` — в compose (`POSTGRES_HOST`) и в credential `PG` в n8n.
