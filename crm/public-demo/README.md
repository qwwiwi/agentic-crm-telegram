# Открытое демо CRM

Сайт только для чтения на выдуманных людях из `crm/db/seed-demo.sql`: экран без пароля, страница для агента `/agent/` (она же `/agent.md` и `/llms.txt`) и открытый ключ с правом `crm:read`.

**Настоящую CRM так не открывают.** С `CRM_PUBLIC_DEMO=true` сервер запускается, только если в базе ровно демо-данные. Добавленная, удалённая или изменённая строка, ключ или таблица – отказ запуска.

## Что здесь

| Файл | Что это |
|---|---|
| `docker-compose.yml` | проект `crm-demo`: база в памяти и API на `127.0.0.1:8622` |
| `Dockerfile` | образ API на alpine |
| `db-init.sh` | схема и демо-данные при каждом запуске базы |
| `reset.sh` | перезапуск с чистыми данными, для cron |
| `.env.example` | имена настроек |
| `Caddyfile` | блок для прокси |
| `site/` | текст страницы для агента и её оформление |

## Настройки

Файл `crm/public-demo/.env`, в git не попадает.

| Имя | Нужно | Что это |
|---|---|---|
| `CRM_DEMO_DB_PASSWORD` | да | пароль базы внутри compose, только буквы и цифры |
| `CRM_PUBLIC_DEMO_KEY` | да | открытый ключ: `crmkey_public_` и 20–64 случайных знака |
| `CRM_DEMO_URL` | нет | адрес сайта, по умолчанию `https://crm-demo.edgelab.space` |
| `CRM_DEMO_SUBNET`, `CRM_DEMO_GATEWAY` | нет | сеть compose, если `10.86.22.0/24` занята |

## Выложить

Нужны Linux с Docker (Compose 2.17 или новее) и Caddy, запись DNS `crm-demo.edgelab.space` на этот сервер **без** промежуточного CDN: иначе все посетители придут с адресов CDN и разделят один лимит.

1. Код:

```bash
sudo git clone https://github.com/qwwiwi/agentic-crm-telegram.git /opt/crm-demo
sudo chmod -R a+rX /opt/crm-demo/crm/db /opt/crm-demo/crm/public-demo/db-init.sh
cd /opt/crm-demo/crm/public-demo
```

`chmod` нужен, если у root строгий `umask`: эти файлы читает пользователь `postgres` внутри контейнера.

2. Настройки с новыми паролем и ключом:

```bash
sudo sh -c 'umask 077; set -C; printf "CRM_DEMO_DB_PASSWORD=%s\nCRM_PUBLIC_DEMO_KEY=crmkey_public_%s\n" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env'
```

3. Образ и запуск:

```bash
sudo docker compose up -d --build --wait --wait-timeout 300
```

4. Проверка на самом сервере:

```bash
curl -fsS http://127.0.0.1:8622/health
curl -fsS http://127.0.0.1:8622/api/v1/session
curl -fsS http://127.0.0.1:8622/api/v1/crm/persons | head -c 200
```

Ждём `{"status":"ok"}`, `{"signed_in":true,"public_demo":true}` и список людей.

5. Лимит считается по каждому посетителю. Первая команда кончается на `429`, вторая отвечает `200`. Обе `429` – сервер не верит `X-Forwarded-For`: сверьте `CRM_DEMO_GATEWAY` с `docker network inspect crm-demo_default`.

```bash
for i in $(seq 61); do curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 203.0.113.1' http://127.0.0.1:8622/api/v1/crm/model; done | tail -n 1
curl -s -o /dev/null -w '%{http_code}\n' -H 'X-Forwarded-For: 203.0.113.2' http://127.0.0.1:8622/api/v1/crm/model
```

6. Прокси: добавьте блок из `Caddyfile` в конфигурацию Caddy (обычно `/etc/caddy/Caddyfile`), затем:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

7. Снаружи: `curl -fsS https://crm-demo.edgelab.space/agent.md`, затем откройте `https://crm-demo.edgelab.space` в браузере и на телефоне.

8. Ночной перезапуск, `sudo crontab -e` (04:30 по часам сервера):

```text
30 4 * * * /opt/crm-demo/crm/public-demo/reset.sh 2>&1 | logger -t crm-demo
```

Служба – сам compose: `restart: unless-stopped` поднимет контейнеры после перезагрузки сервера, если Docker включён в автозапуск (`systemctl is-enabled docker`).

## Обновить и откатить

Перед обновлением запомните коммит и сохраните образ:

```bash
cd /opt/crm-demo && git rev-parse HEAD
sudo git switch main && sudo git pull
sudo chmod -R a+rX crm/db crm/public-demo/db-init.sh
cd crm/public-demo && sudo docker compose build && sudo ./reset.sh
```

Перезапускать нужно всё, а не только API: схема и демо-данные ставятся при старте базы, и новый API на старой базе не запустится. Поэтому после `git pull` всегда сразу `build` и `reset.sh`.

Откат: в `/opt/crm-demo` выполните `sudo git checkout <прежний коммит>` и тот же `chmod`, затем `sudo docker compose build && sudo ./reset.sh` в `crm/public-demo`. Данных для восстановления нет: база каждый раз создаётся заново.

## Убрать

```bash
cd /opt/crm-demo/crm/public-demo && sudo docker compose down
```

Затем уберите блок из Caddyfile, перезагрузите Caddy и строку из crontab.

## Сменить ключ

Замените `CRM_PUBLIC_DEMO_KEY` в `.env` и выполните `./reset.sh`. Страница покажет новый ключ сама, прежний перестанет работать.

## Место на диске

Образ базы `postgres:16-alpine` и образ API на `python:3.12-alpine`. После сборки кэш можно убрать: `sudo docker builder prune`.
