# Открытое демо CRM

Сайт только для чтения на 40 выдуманных людях из `crm/db/seed-demo.sql`: экран без пароля, страница для агента `/agent/` (она же `/agent.md` и `/llms.txt`) и открытый ключ с правом `crm:read`.

**Настоящую CRM так не открывают.** С `CRM_PUBLIC_DEMO=true` сервер запускается, только если в базе ровно демо-данные. Добавленная, удалённая или изменённая строка, ключ или таблица – отказ запуска. Не сравниваются только даты и то, что установка создаёт сама: случайные номера и хеши.

## Что держит защиту

- **Данные.** Проверка идёт при загрузке кода, до первого ответа, и повторяется на каждом новом соединении с базой. Схема `public` закреплена: другую схему той же базы API не читает.
- **Ключ.** Подходит только открытый ключ из настроек, право у него одно – `crm:read`. Ключи в базе сервер не ищет.
- **База.** API входит ролью `crm_demo_api` (`api-role.sql`): чтение таблиц и функции чтения, больше ничего. С ролью, которая может писать, сервер не запустится. Сеанс вдобавок только для чтения. Пароль владельца базы есть только у контейнера базы.
- **Нагрузка.** На посетителя – 60 запросов с ключом и 300 всего в минуту, на всех вместе – 3000. Сеть IPv6 `/56` – один посетитель. Неизвестные адреса и `/health` считаются отдельно, с теми же числами, и общий предел не тратят; у проверки самого контейнера свой счёт. Одновременно выполняются 16 запросов, ещё 128 ждут до 3 секунд, дальше `503`. Запрос живёт не дольше 10 секунд, соединения с базой ждёт 2 секунды. Числа – в `crm/api/app/public_gate.py` и `crm/api/app/pgrest.py`.
- **Файлы.** Раздаются только страница, стили и скрипты экрана из этой сборки.
- **Образ.** Без `CRM_PUBLIC_DEMO=true` не запускается. `/health` отвечает `ok`, только когда открытый режим включён и база проверена не больше 10 секунд назад.

Меняете код: новая функция чтения – строка в `api-role.sql`; поменялись схема или демо-данные – новый `SEED_FINGERPRINT` в `crm/api/app/public_demo.py`, его печатает тест.

Люди и их истории записаны в `seed-demo.sql` коротким языком, он описан в начале файла. Перед каждой историей – номер, случай и урок. `tg_id` человека – 9000000000 плюс номер.

## Что здесь

| Файл | Что это |
|---|---|
| `docker-compose.yml` | проект `crm-demo`: база в памяти и API на `127.0.0.1:8622` |
| `Dockerfile` | образ API на alpine |
| `db-init.sh` | схема, демо-данные и роль для API при каждом запуске базы |
| `api-role.sql` | роль `crm_demo_api`: только чтение |
| `reset.sh` | запуск и перезапуск с чистыми данными, для рук и cron |
| `.env.example` | имена настроек |
| `Caddyfile` | блок сайта для прокси |
| `site/` | текст страницы для агента и её оформление |

## Настройки

Файл `crm/public-demo/.env`, в git не попадает.

| Имя | Нужно | Что это |
|---|---|---|
| `CRM_DEMO_DB_PASSWORD` | да | пароль владельца базы внутри compose, только буквы и цифры |
| `CRM_DEMO_API_PASSWORD` | да | пароль роли `crm_demo_api`, другой, только буквы и цифры |
| `CRM_PUBLIC_DEMO_KEY` | да | открытый ключ: `crmkey_public_` и 20–64 случайных знака |
| `CRM_DEMO_URL` | нет | адрес сайта, по умолчанию `https://crm-demo.edgelab.space` |
| `CRM_DEMO_SUBNET`, `CRM_DEMO_GATEWAY` | нет | сеть compose, если `10.86.22.0/24` занята |

## Выложить

Нужны Linux с Docker (Compose 2.17 или новее) и Caddy, запись DNS `crm-demo.edgelab.space` на этот сервер **без** промежуточного CDN: иначе все посетители придут с адресов CDN и разделят один лимит.

Все шаги выполняйте по порядку в одном сеансе root: откройте его командой `sudo -i` и не закрывайте до конца.

1. Код:

```bash
git clone https://github.com/qwwiwi/agentic-crm-telegram.git /opt/crm-demo
chmod -R a+rX /opt/crm-demo/crm/db /opt/crm-demo/crm/public-demo/db-init.sh /opt/crm-demo/crm/public-demo/api-role.sql
cd /opt/crm-demo/crm/public-demo
```

`chmod` нужен, если у root строгий `umask`: эти файлы читает пользователь `postgres` внутри контейнера.

2. Настройки. Обязательны три: `CRM_DEMO_DB_PASSWORD`, `CRM_DEMO_API_PASSWORD` и `CRM_PUBLIC_DEMO_KEY`. Команда создаст `.env` с новыми значениями, а готовый файл не перезапишет:

```bash
(umask 077; set -C; printf "CRM_DEMO_DB_PASSWORD=%s\nCRM_DEMO_API_PASSWORD=%s\nCRM_PUBLIC_DEMO_KEY=crmkey_public_%s\n" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)
```

3. Образ и запуск:

```bash
docker compose build && ./reset.sh
```

`reset.sh` работает только с проектом `crm-demo` из этой папки на местном Docker. Нашёл контейнеры `crm-demo` из другой папки – ничего не остановит и выйдет с ошибкой.

4. Проверка на самом сервере:

```bash
curl -fsS http://127.0.0.1:8622/health
curl -fsS http://127.0.0.1:8622/api/v1/session
curl -fsS http://127.0.0.1:8622/api/v1/crm/persons | head -c 200
```

Ждём `{"status":"ok","public_demo":true}`, `{"signed_in":true,"public_demo":true}` и список людей.

5. Лимит считается по каждому посетителю. Первая команда кончается на `429`, вторая отвечает `200`. Обе `429` – сервер не верит `X-Forwarded-For`: сверьте `CRM_DEMO_GATEWAY` с `docker network inspect crm-demo_default`.

```bash
for i in $(seq 61); do curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 203.0.113.1' http://127.0.0.1:8622/api/v1/crm/model; done | tail -n 1
curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 203.0.113.2' http://127.0.0.1:8622/api/v1/crm/model
```

6. Прокси: добавьте блок сайта из `Caddyfile` в конец конфигурации Caddy (обычно `/etc/caddy/Caddyfile`). Он действует только на этот сайт: соседние сайты и общие настройки не меняются. Тело запроса – не больше 64 КБ, Caddy его не копит. Медленный запрос обрывает сам API через 10 секунд. Соединение с Caddy такой посетитель иногда может держать дольше: места в API оно не занимает. Срок чтения тела в самом Caddy (`read_body`) задаётся только сразу для всех сайтов, поэтому его здесь нет. Затем:

```bash
caddy validate --config /etc/caddy/Caddyfile
systemctl reload caddy
```

7. Снаружи: `curl -fsS https://crm-demo.edgelab.space/agent.md`, затем откройте `https://crm-demo.edgelab.space` в браузере и на телефоне.

8. Ночной перезапуск, `crontab -e` (04:30 по часам сервера):

```text
30 4 * * * /opt/crm-demo/crm/public-demo/reset.sh 2>&1 | logger -t crm-demo
```

Служба – сам compose: `restart: unless-stopped` поднимет контейнеры после перезагрузки сервера, если Docker включён в автозапуск (`systemctl is-enabled docker`).

## Обновить и откатить

Тоже в сеансе root (`sudo -i`). Перед обновлением запомните коммит и сохраните образ:

```bash
cd /opt/crm-demo && git rev-parse HEAD
git switch main && git pull
chmod -R a+rX crm/db crm/public-demo/db-init.sh crm/public-demo/api-role.sql
cd crm/public-demo && docker compose build && ./reset.sh
```

**База и API перезапускаются только вместе, через `reset.sh`.** Схема и демо-данные ставятся при старте базы, и новый API на старой базе не запустится. Базу работающего демо не меняйте: уже открытое соединение API покажет изменённые данные. Поэтому после `git pull` всегда сразу `build` и `reset.sh`.

Откат: в `/opt/crm-demo` выполните `git checkout <прежний коммит>` и тот же `chmod`, затем `docker compose build && ./reset.sh` в `crm/public-demo`. Данных для восстановления нет: база каждый раз создаётся заново.

## Убрать

```bash
cd /opt/crm-demo/crm/public-demo && docker compose -p crm-demo down
```

Затем уберите блок из Caddyfile, перезагрузите Caddy и строку из crontab.

## Сменить ключ

Замените `CRM_PUBLIC_DEMO_KEY` в `.env` и выполните `./reset.sh` от root. Страница покажет новый ключ сама, прежний перестанет работать.

## Место на диске

Образ базы `postgres:16-alpine` и образ API на `python:3.12-alpine`. После сборки кэш можно убрать: `docker builder prune`.
