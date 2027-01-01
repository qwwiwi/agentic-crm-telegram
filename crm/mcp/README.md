# MCP-сервер CRM

Даёт агенту инструменты для работы с CRM: посмотреть долги и карточку, спросить разрешение на сообщение, записать заметку, статус, обещание. Сам ничего людям не отправляет. Это наш рабочий сервер, перенесённый на API из `crm/api`.

## Подключить к Claude Code

Нужны `uv`, адрес API и ключ агента (как выпустить ключ – `crm/README.md`).

```bash
claude mcp add crm \
  --env CRM_URL=http://127.0.0.1:8000 \
  --env CRM_KEY=<ключ агента> \
  -- uv run --frozen --directory <путь к репозиторию>/crm/mcp python -m crm_mcp
```

Так ключ попадёт в настройки Claude Code. Надёжнее хранить его в файле с правами 600 и подключить маленький скрипт-обёртку, который читает файл, кладёт ключ в `CRM_KEY` и запускает ту же команду `uv run`.

| Переменная | Нужна | Что это |
|---|---|---|
| `CRM_URL` | да | адрес API без `/crm/v1` |
| `CRM_KEY` | да | ключ агента |
| `CRM_TIMEOUT_S` | нет | сколько ждать ответа, по умолчанию 10 секунд |
| `CRM_ANSWERS_DIR` | нет | папка готовых ответов, по умолчанию `crm/mcp/answers` |
| `CRM_CONTENT_MAP` | нет | файл карты контента, по умолчанию `crm/content/content-map.json` |

## Инструменты

| Группа | Инструменты | Право ключа |
|---|---|---|
| Чтение | `list_debts`, `get_person`, `list_persons`, `get_timeline`, `list_notes`, `get_model`, `get_accompaniment_chat` | `crm:read` |
| Карточка из лички | `open_person_from_dm` | `crm:read` и `crm:write` |
| Запись | `set_status`, `add_note`, `update_tags`, `set_next_action`, `close_next_action`, `record_promise`, `resolve_promise`, `set_primary_contact`, `set_accompaniment_chat` | `crm:write` |
| Касания | `reserve_contact`, `finish_contact`, `log_contact` | `crm:contact` |
| Реестр агентов | `list_agents`, `get_agent`, `agent_metrics`, `all_agents_metrics` | `crm:read` |
| Управление агентами | `create_agent`, `update_agent`, `issue_agent_key`, `revoke_agent_key`, `set_agent_assignment` | `crm:founder`, только ключ владельца |
| Готовые ответы | `list_answers`, `find_answer` | ключ не нужен, читает файлы |
| Что предложить дальше | `suggest_next` | `crm:read`; сравнивает карточку с файлом карты контента |
| Оплата | `issue_payment_link` | `crm:write`; **заглушка** |

`issue_payment_link` проверяет запрос и получает отказ: пока флаг `CRM_PAYMENT_LINKS` выключен – `NOT_FOUND`, со включённым – `PAYMENT_PROVIDER_NOT_CONNECTED`. Как подключить своего провайдера, написано в начале `crm/api/app/crm_payment_links.py`.

## Как агент пишет человеку

1. `reserve_contact` – до каждого сообщения. Отказ значит «не отправлять», в поле `hint` написано, что делать дальше.
2. Отправка – вашим способом, CRM в ней не участвует.
3. `finish_contact` – `sent`, если ушло, `failed`, если точно не ушло. Неизвестно – оставить касание открытым.

Текст сообщения в CRM не уходит: сервер отправляет только его sha256. По этому отпечатку CRM потом узнаёт сообщение в архиве переписки.

`client_care` – служебное сообщение по прямому слову владельца (подтвердить созвон, прислать файл). Нужен `owner_ref` – номер сообщения владельца с этим поручением. CRM не может проверить, что поручение было: это на совести агента.

## Ошибки и повторы

Любая ошибка приходит как `isError: true` и `structuredContent.error` с полями `code`, `message`, `status`, часто с `hint`. Ключ из текста ошибок вырезается.

Записи идут с ключом повтора. После сетевой ошибки повторите тот же вызов с `idempotency_key` из ответа: вторая запись не появится. Исключение – `issue_agent_key`: повтор выпустит ещё один ключ, поэтому сначала смотрите `get_agent`.

Лимит API – 60 запросов в минуту на ключ, общий для всех инструментов.

## Тесты

```bash
uv run --frozen pytest -q
```

Тесты идут без сети: поддельный API на `127.0.0.1` и клиент MCP в памяти. Работу с настоящим API проверяет `crm/check.sh`.

## Зависимости

- `mcp` 1.x – SDK протокола; в 2.x класс FastMCP переименован, поэтому версия закреплена.
- `httpx` – клиент HTTP, `mcp` и так его ставит.
- `pytest` – только для тестов.
