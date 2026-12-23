"""«Agents in the CRM»: local checks that mirror the backend (crm/api/app/crm_agents.py) and tool texts.

Every check raises VALIDATION_ERROR before any HTTP call and never echoes a key or a secret.
"""

import functools
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from crm_mcp.client import CrmError

# Registry and key names: the backend's key-name regex.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")
METRICS_MAX_DAYS = 90
PURPOSE_MAX = 200
OWNER_MAX = 80
HOST_MAX = 120
# Per-field text limits of the backend's AgentRequest / AgentUpdateRequest (owner and host: at least 1 character).
FIELD_LIMITS = {"owner": OWNER_MAX, "host": HOST_MAX, "purpose": PURPOSE_MAX}
# Fields PATCH may clear: the backend's AgentUpdateRequest takes null for these (purpose also "").
CLEARABLE_FIELDS = ("owner", "host", "purpose")
AGENT_STATUSES = ("active", "paused", "retired")
UPDATABLE_FIELDS = ("owner", "host", "purpose", "status")
# The registry refuses this name: the metrics baseline row (the founder) uses it.
RESERVED_NAME = "founder"
# A skill or rule version is a free string: a semver or the git short hash of the skill directory.
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
REPLY_WITHIN_MINUTES_MAX = 10
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
# A rule ref is a repository path or glob (rules/sales.md, rules/offers/*.yaml); no parent references.
RULE_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./*-]{0,119}$")
HHMM_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
MAX_SKILLS = 10
MAX_RULES = 20
# name@version,... of all skills of one agent is stored in a 200-character column.
SKILL_STAMP_MAX = 200
NOTE_MAX = 200
MAX_SCOPES = 20
# Overrides the backend knows (Overrides model of crm_agents.py): field -> (min, max); the two window fields are HH:MM.
OVERRIDE_INT_RANGES = {
    "max_turns_per_silence": (1, 5),
    "key_followups_per_day": (1, 1000),
    "followup_after_hours": (1, 720),
    "followup_cooldown_days": (1, 90),
    "reply_within_minutes": (1, 60),
}
OVERRIDE_TIME_FIELDS = ("window_start", "window_end")
# A founder key delegates every key-table scope except crm:founder (backend crm_keys.SCOPES, crm/api/app/crm_agents.py):
# the operational crm:* scopes and the four agent:<name>:<verb> scopes of the background agents. crm:founder is never
# issued through the API (422 SCOPE_NOT_ISSUABLE). The list is a copy: when the backend adds a scope, the server still
# decides (422 SCOPES_INVALID) and this list is updated here.
FOUNDER_SCOPE = "crm:founder"
OPERATIONAL_SCOPES = ("crm:read", "crm:write", "crm:contact", "crm:lookup")
BACKGROUND_AGENT_SCOPES = (
    "agent:dm-archive:write", "agent:dm-archive:read", "agent:dm-events:write", "agent:notes:write",
)
ISSUABLE_SCOPES = OPERATIONAL_SCOPES + BACKGROUND_AGENT_SCOPES
SCOPES_SHAPE = ", ".join(ISSUABLE_SCOPES) + " (never crm:founder)"
# No answer arrived (timeout, network failure, 5xx, an answer without the key): the outcome of a write is unknown.
# One instruction for every registry write: look at the registry first. For an issue a blind repeat mints another key.
ISSUE_UNCERTAIN_MESSAGE = (
    "результат выдачи ключа неизвестен: ответа нет, ключ мог быть выдан; повтор выдаст ещё один ключ, "
    "сначала сверь реестр через get_agent"
)
ISSUE_UNCERTAIN_HINT = (
    "результат неизвестен, ключ мог быть выдан: НЕ повторяй вызов вслепую, повтор выдаст ещё один ключ; сначала "
    "сверь реестр через get_agent (keys), лишний ключ отзови через revoke_agent_key"
)
WRITE_UNCERTAIN_MESSAGE = (
    "результат записи неизвестен: ответа нет, запись могла пройти; сначала сверь состояние через get_agent"
)
WRITE_UNCERTAIN_HINT = (
    "результат неизвестен, запись могла пройти: НЕ повторяй вызов вслепую; сначала сверь состояние через get_agent "
    "(или list_agents), потом реши, нужна ли запись ещё раз"
)
_AWARE_DATETIME = TypeAdapter(AwareDatetime)

AGENT_FLAG_HINT = (
    "реестр агентов выключен на сервере (флаги CRM_API / CRM_WRITE) или путь не найден: если и list_agents отвечает "
    "404 – функция выключена, ничего не делай и скажи владельцу. Нет агента с таким именем сервер отвечает "
    "AGENT_NOT_FOUND, это другой отказ"
)
FEATURE_OFF_HINT = (
    "реестр агентов выключен на сервере (флаги CRM_API / CRM_WRITE): инструмент недоступен, повтор не поможет; "
    "скажи владельцу"
)

FOUNDER_RULES = (
    "Нужен scope crm:founder и включённая запись на сервере (404 = функция выключена). Окончательные отказы, повтор и "
    "обход не помогут, скажи владельцу: 403 FORBIDDEN_SCOPE (у ключа нет crm:founder), 403 FOUNDER_KEY_REQUIRED (вызов "
    "сделан ключом самого агента: реестр ведёт только ключ владельца). Без Idempotency-Key: повтор не безопасен, "
    "MCP-сервер сам не повторяет."
)
CREATE_AGENT_DESCRIPTION = (
    "Завести агента в реестре: name (^[a-z0-9][a-z0-9_.-]{0,39}$, не founder), owner (≤80), host (≤120), purpose "
    "(до 200 символов). Ответ 201: карточка агента, status active, keys_revoked (пусто). Отказы: 409 AGENT_EXISTS "
    "(агент уже есть, смотри get_agent, второй раз не создавай), 409 FOUNDER_KEY_NAME (имя занято ключом владельца: "
    "выбери другое имя). Дальше: issue_agent_key, set_agent_assignment. " + FOUNDER_RULES
)
UPDATE_AGENT_DESCRIPTION = (
    "Изменить агента: fields – любые из owner, host, purpose (до 200 символов), status (active | paused | retired). "
    "owner, host, purpose можно очистить значением null (purpose – ещё пустой строкой); owner ≤80, host ≤120 символов, "
    "status null не принимается. Ответ: карточка агента, changed (какие поля изменились), keys_revoked (имена "
    "отозванных ключей). 404 AGENT_NOT_FOUND – такого агента нет, сверь имя через list_agents. retired отзывает только "
    "ключи из таблицы (source table) и закрывает выдачу новых (409 AGENT_RETIRED): ключ из env (source env) "
    "остаётся рабочим – отзови его revoke_agent_key (отзыв остаётся в силе при любом CRM_WRITE) и убери запись из "
    "CRM_KEYS, чтобы конфиг не врал: выводом из эксплуатации отзыв env-ключа не создаётся. paused ключи не отзывает. Остальные поля не принимаются. Пустой fields – ошибка. "
    + FOUNDER_RULES
)
ISSUE_AGENT_KEY_DESCRIPTION = (
    "Выдать ключ агенту: scopes – непустое подмножество известных не-founder scope: crm:read, crm:write, crm:contact, "
    "crm:lookup и четыре фоновых: " + ", ".join(BACKGROUND_AGENT_SCOPES) + ". Другие agent:* сервер не знает (422 "
    "SCOPES_INVALID, не больше 20 элементов). crm:founder через API не выдаётся никогда (422 SCOPE_NOT_ISSUABLE) – "
    "окончательный отказ, скажи владельцу. Выдаваемые scope от собственных scope вызывающего не зависят. key_name "
    "(по умолчанию имя агента, затем name-2, name-3…; занятое имя – 409 KEY_NAME_TAKEN, в том числе имя ключа из "
    "env), expires_at (ISO-8601 с поясом, в будущем), note (до 200 символов). Агент снят с эксплуатации – 409 "
    "AGENT_RETIRED: ключ ему не выдают. Ответ 201: agent, key_name, sha256_prefix, scopes, issued_at, expires_at, "
    "note и key ОДИН раз: сервер хранит только sha256. Передай key агенту сразу и никуда не записывай, не логируй, не "
    "пересказывай. Вызов НЕ повторяется ни здесь, ни тобой: повтор выдаст ещё один ключ; ответа нет (таймаут, 5xx) – "
    "не повторяй, посмотри get_agent и отзови лишний ключ. " + FOUNDER_RULES
)
REVOKE_AGENT_KEY_DESCRIPTION = (
    "Отозвать ключ агента по имени ключа (из get_agent, keys[].name): отозванный ключ получает 401 KEY_REVOKED сразу "
    "на этом процессе и в пределах 5 секунд на остальных. Ответ: agent, key_name, sha256_prefix, revoked_at, changed "
    "(повтор – changed: false, не ошибка), source (table | env). Нет такого агента – 404 AGENT_NOT_FOUND, нет такого "
    "ключа у этого агента – 404 KEY_NOT_FOUND (имя сверь по get_agent). Ключ, который ты не получил после "
    "issue_agent_key, отзывай так же. Ключ из env отзывается, только если его имя совпадает с именем агента: "
    "записью-перекрытием того же имени, и она читается при любом CRM_WRITE (отзыв env-ключа остаётся в силе); запись "
    "из env всё равно убери из CRM_KEYS отдельно, чтобы конфиг не врал. " + FOUNDER_RULES
)
SET_AGENT_ASSIGNMENT_DESCRIPTION = (
    "Назначить агенту скиллы и правила: ПОЛНАЯ замена, PUT. skills – [{name, version}] (до 10, name "
    "^[a-z0-9][a-z0-9_.-]{0,63}$ без повторов), version – строка ^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$ (semver или git "
    "short hash папки скилла: git log -1 --format=%h -- skills/<name>); name@version всех скиллов через запятую не "
    "длиннее 200 символов (иначе 422 VALIDATION_ERROR). rules – [{ref, version?}] (до 20; ref – путь в репозитории: "
    "rules/sales.md, rules/offers/*.yaml, без .. и без ведущего /). overrides – объект из полей window_start и "
    "window_end (HH:MM), max_turns_per_silence (1–5), key_followups_per_day (1–1000), followup_after_hours (1–720), "
    "followup_cooldown_days (1–90), reply_within_minutes (1–10); он может только ужесточать политику сервера, иначе "
    "422 OVERRIDE_WIDENS, details.field – какое поле – окончательный отказ для этого значения. Все три части "
    "обязательны (пустые – очистить). Ответ: agent, skills, rules, overrides, skill_version (name@version,… по "
    "имени), set_by, set_at, superseded_at. Нет такого агента – 404 AGENT_NOT_FOUND. Смена пишется в журнал агента (два "
    "вызова – две записи), метка skill_version стоит на новых записях журнала и аудита. " + FOUNDER_RULES
)
LIST_AGENTS_DESCRIPTION = (
    "Реестр агентов CRM: ответ {agents, unregistered_keys}. У агента: имя, owner, host, purpose, status (active | "
    "paused | retired), keys и assignment (скиллы, правила, переопределения). У ключа: name, source (table | env), "
    "sha256_prefix, scopes, flags {read, write, contact, founder}, issued_at, expires_at, revoked_at, note, state "
    "(active | revoked | expired | overridden: env-ключ перекрыт записью той же имени); сам ключ не отдаётся никогда. "
    "unregistered_keys – ключи без агента. Нужен scope crm:read (иначе 403 FORBIDDEN_SCOPE – окончательный). 404 = "
    "функция выключена флагом."
)
GET_AGENT_DESCRIPTION = (
    "Карточка агента по имени. Ответ {agent, assignments, log}: agent – данные агента, keys (как в list_agents) и "
    "assignment (skills: name + version, rules, overrides, skill_version); assignments – история назначений (последние "
    "10, новые сверху); log – журнал реестра (последние 50, новые сверху: kind, actor, key_name, at; самих ключей в нём "
    "нет). Нужен scope crm:read. Нет такого агента – 404 AGENT_NOT_FOUND (имя сверь через list_agents); голый 404 "
    "NOT_FOUND – функция выключена флагом."
)
METRICS_SHAPE = (
    "Ответ {rows, unassigned, period, as_of, agent, group_by, ..., auto_reopen, excluded}. excluded {backfilled, system, "
    "ai} и auto_reopen – числа верхнего уровня за период, не блоки строки. Строка в rows: agent, actor_kind (agent | "
    "founder | unknown), baseline, registered, writes и блоки response (answered – число, median_s, p90_s, within_sla, "
    "unanswered), statuses, funnel (touched, form, dialog, link, payment), debts, sends, replies_after_send, antispam; с "
    "group_by – ещё skill_version. Доли within_sla, form, dialog, link, payment, replies_after_send приходят как {n, of, "
    "share, low_data}: low_data: true (of < 10) – показывай «мало данных», не долю; без данных median_s, p90_s и share "
    "равны null (не 0)."
)
AGENT_METRICS_DESCRIPTION = (
    "Метрики одного агента за период (по журналу CRM, не по логам). from / to – ISO-8601 с часовым поясом; по "
    "умолчанию последние 7 дней, не больше 90 (иначе 422 PERIOD_TOO_LONG, окончательный: сузь период). "
    "group_by=skill_version – разбивка по версии скилла (строки без версии – unknown). " + METRICS_SHAPE + " В rows: "
    "строка агента, базовая строка владельца (baseline: true) и строка unknown (сообщения с аккаунта владельца, о которых "
    "неизвестно, кто их отправил; не пишется на владельца и не на агента). Агента с такой строкой нет – 404 "
    "AGENT_NOT_FOUND. Нужен scope crm:read."
)
ALL_AGENTS_METRICS_DESCRIPTION = (
    "Метрики всех агентов за период: параметры и правила как у agent_metrics (from / to с часовым поясом, по умолчанию "
    "7 дней, не больше 90, иначе 422 PERIOD_TOO_LONG; group_by=skill_version – разбивка каждой строки по версии "
    "скилла, строки без версии – unknown). " + METRICS_SHAPE + " В rows: строка на агента (registered: false – у ключа "
    "без агента, который уже писал), базовая строка владельца (baseline: true) и строка unknown. Нужен scope crm:read."
)


def _invalid(message: str) -> CrmError:
    return CrmError("VALIDATION_ERROR", message, 400)


def _refusal(code: str, message: str, details: Any = None) -> CrmError:
    """A local refusal that carries the code the server would answer with (HTTP 422), so the hint and the final-code rules apply."""
    return CrmError(code, message, 422, details=details)


def _now() -> datetime:
    """Current UTC time; a seam for tests."""
    return datetime.now(UTC)


def check_name(field: str, value: str) -> str:
    """An agent or key name in the backend's shape; it goes into URL paths only after this check."""
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise _invalid(f"{field} must match ^[a-z0-9][a-z0-9_.-]{{0,39}}$")
    return value


def aware_datetime(field: str, value: str) -> datetime:
    """Parse an ISO-8601 date-time with a UTC offset the way the server does (pydantic AwareDatetime)."""
    try:
        return _AWARE_DATETIME.validate_json(json.dumps(value))
    except ValidationError as exc:
        raise _invalid(f"{field} must be an ISO-8601 date-time with a UTC offset, e.g. 2026-01-15T00:00:00Z") from exc


def metric_datetime(field: str, value: str) -> datetime:
    """Parse `from` / `to` the way the backend's metrics routes do (crm_agents._when).

    `datetime.fromisoformat` after `Z` -> `+00:00`, and a zone is required. pydantic's AwareDatetime is wider:
    it reads "1" as a unix time, which the backend refuses with 422, so it must not be used here.
    """
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise _invalid(f"{field} must be an ISO-8601 date-time with a UTC offset, e.g. 2026-01-15T00:00:00Z") from exc
    if at.tzinfo is None:
        raise _invalid(f"{field} must carry a UTC offset, e.g. 2026-01-15T00:00:00Z")
    return at


def period_params(from_: str | None, to: str | None, group_by: str | None = None) -> dict[str, str]:
    """Query for the metrics routes; the period is at most 90 days, as the server (else 422 PERIOD_TOO_LONG)."""
    params: dict[str, str] = {}
    start = metric_datetime("from", from_) if from_ is not None else None
    end = metric_datetime("to", to) if to is not None else None
    if start is not None:
        params["from"] = from_ or ""
    if end is not None:
        params["to"] = to or ""
    if start is not None:
        stop = end if end is not None else _now()
        if stop <= start:
            raise _invalid("to must be after from")
        if stop - start > timedelta(days=METRICS_MAX_DAYS):
            raise _refusal(
                "PERIOD_TOO_LONG", f"the period is at most {METRICS_MAX_DAYS} days", {"max_days": METRICS_MAX_DAYS}
            )
    if group_by is not None:
        params["group_by"] = group_by
    return params


def body_without_none(**values: Any) -> dict[str, Any]:
    """JSON body without unset fields."""
    return {k: v for k, v in values.items() if v is not None}


def from_alias(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Expose the Python-safe parameter `from_` as `from` in the tool schema.

    `from` is a keyword, so the tool function takes `from_` with `Field(alias="from")`; FastMCP then calls it with
    the alias as the keyword, and this wrapper maps it back. The signature of `fn` stays what FastMCP reads.
    """

    @functools.wraps(fn)
    async def wrapper(**kwargs: Any) -> Any:
        if "from" in kwargs:
            kwargs["from_"] = kwargs.pop("from")
        return await fn(**kwargs)

    return wrapper


def _nullable_text(field: str, value: Any) -> str | None:
    """A clearable profile field of PATCH: null clears it; purpose may also be empty (the backend's rule)."""
    if value is None:
        return None
    if field == "purpose":
        if not isinstance(value, str):
            raise _invalid("purpose must be a string or null")
        text = value.strip()
        if len(text) > PURPOSE_MAX:
            raise _invalid(f"purpose must be at most {PURPOSE_MAX} characters")
        return text
    return _text(field, value, FIELD_LIMITS[field])


def _text(field: str, value: Any, limit: int | None = None) -> str:
    """A non-blank string, stripped; at most `limit` characters when given."""
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{field} must be a non-blank string")
    text = value.strip()
    if limit is not None and len(text) > limit:
        raise _invalid(f"{field} must be at most {limit} characters")
    return text


def create_body(name: str, owner: str, host: str, purpose: str) -> dict[str, Any]:
    """Body for POST /agents, checked like the backend's registry row."""
    check_name("name", name)
    if name == RESERVED_NAME:
        raise _invalid(f"name {RESERVED_NAME} is reserved for the founder's baseline row")
    return {
        "name": name,
        "owner": _text("owner", owner, OWNER_MAX),
        "host": _text("host", host, HOST_MAX),
        "purpose": _text("purpose", purpose, PURPOSE_MAX),
    }


def update_body(fields: dict[str, Any]) -> dict[str, Any]:
    """Body for PATCH /agents/{name}: only owner, host, purpose, status; null clears owner / host / purpose."""
    if not isinstance(fields, dict) or not fields:
        raise _invalid("fields must be a non-empty object")
    unknown = sorted(set(fields) - set(UPDATABLE_FIELDS))
    if unknown:
        raise _invalid(f"fields allows only {', '.join(UPDATABLE_FIELDS)}; got {', '.join(unknown)}")
    body: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "status":
            if value not in AGENT_STATUSES:
                raise _invalid(f"status must be one of {', '.join(AGENT_STATUSES)}")
            body[key] = value
        else:
            body[key] = _nullable_text(key, value)
    return body


def issue_body(
    scopes: list[str], key_name: str | None, expires_at: str | None, note: str | None
) -> dict[str, Any]:
    """Body for POST /agents/{name}/keys, checked in the backend's order: scope list, unknown scopes, crm:founder.

    Raises:
        CrmError: VALIDATION_ERROR (shape), SCOPES_INVALID (empty or unknown scope), SCOPE_NOT_ISSUABLE (crm:founder).
    """
    if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        raise _invalid(f"scopes must be a list of: {SCOPES_SHAPE}")
    if len(scopes) > MAX_SCOPES:
        raise _invalid(f"scopes must have at most {MAX_SCOPES} items")
    unknown = sorted({s for s in scopes if s not in ISSUABLE_SCOPES and s != FOUNDER_SCOPE})
    if not scopes or unknown:
        raise _refusal(
            "SCOPES_INVALID", f"scopes: a non-empty list of known scopes is required: {SCOPES_SHAPE}", {"unknown": unknown}
        )
    if FOUNDER_SCOPE in scopes:
        raise _refusal(
            "SCOPE_NOT_ISSUABLE", "crm:founder is not issued through the registry", {"scopes": [FOUNDER_SCOPE]}
        )
    if expires_at is not None and aware_datetime("expires_at", expires_at) <= _now():
        raise _invalid("expires_at must be in the future")
    return body_without_none(
        scopes=list(dict.fromkeys(scopes)),
        key_name=check_name("key_name", key_name) if key_name is not None else None,
        expires_at=expires_at,
        note=_text("note", note, NOTE_MAX) if note is not None else None,
    )


def check_issued(answer: dict[str, Any]) -> dict[str, Any]:
    """The issue answer must carry the key: without it the caller could never use what was issued.

    Raises:
        CrmError: BAD_RESPONSE; the message never echoes the answer.
    """
    key = answer.get("key")
    if not isinstance(key, str) or not key:
        raise CrmError("BAD_RESPONSE", "CRM answered the key issue without a key", 201)
    return answer


def _pattern(field: str, value: Any, regex: re.Pattern[str]) -> str:
    """A string that fully matches the backend's pattern (checked as sent: no trimming)."""
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise _invalid(f"{field} must match {regex.pattern}")
    return value


def _items(field: str, value: Any, required: str, regex: re.Pattern[str], version_required: bool, limit: int) -> list[dict[str, Any]]:
    """A list (at most `limit`) of objects with `required` (a string of the given pattern) and a version, nothing else."""
    if not isinstance(value, list):
        raise _invalid(f"{field} must be a list")
    if len(value) > limit:
        raise _invalid(f"{field} must have at most {limit} items")
    allowed = {required, "version"}
    out: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        where = f"{field}[{index}]"
        if not isinstance(item, dict) or set(item) - allowed:
            raise _invalid(f"{where} must be an object with only: {', '.join(sorted(allowed))}")
        clean: dict[str, Any] = {required: _pattern(f"{where}.{required}", item.get(required), regex)}
        if "version" in item:
            clean["version"] = _pattern(f"{where}.version", item["version"], VERSION_RE)
        elif version_required:
            raise _invalid(f"{where}.version is required")
        out.append(clean)
    return out


def _overrides(value: Any) -> dict[str, Any]:
    """Overrides in the backend's shape; only the server knows whether one widens its anti-spam policy."""
    if not isinstance(value, dict):
        raise _invalid("overrides must be an object")
    clean: dict[str, Any] = {}
    for key, item in value.items():
        if key not in OVERRIDE_INT_RANGES and key not in OVERRIDE_TIME_FIELDS:
            known = ", ".join((*OVERRIDE_TIME_FIELDS, *OVERRIDE_INT_RANGES))
            raise _invalid(f"overrides allows only: {known}; got {key}")
        if item is None:
            continue
        if key in OVERRIDE_TIME_FIELDS:
            clean[key] = _pattern(f"overrides.{key}", item, HHMM_RE)
            continue
        low, high = OVERRIDE_INT_RANGES[key]
        if isinstance(item, bool) or not isinstance(item, int) or not low <= item <= high:
            raise _invalid(f"overrides.{key} must be an integer from {low} to {high}")
        clean[key] = item
    start, end = clean.get("window_start"), clean.get("window_end")
    if start is not None and end is not None and start >= end:
        raise CrmError("VALIDATION_ERROR", "window_start must be before window_end", 422, details={"field": "window_start"})
    if clean.get("reply_within_minutes", 0) > REPLY_WITHIN_MINUTES_MAX:
        raise _refusal(
            "OVERRIDE_WIDENS",
            f"an agent override may only tighten the server policy: reply_within_minutes is at most {REPLY_WITHIN_MINUTES_MAX}",
            {"field": "reply_within_minutes"},
        )
    return clean


def assignment_body(skills: list[Any], rules: list[Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Body for PUT /agents/{name}/assignment, checked like the backend's AssignmentRequest."""
    skill_items = _items("skills", skills, "name", SKILL_NAME_RE, True, MAX_SKILLS)
    names = [s["name"] for s in skill_items]
    if len(names) != len(set(names)):
        raise _invalid("skills must not repeat a skill name")
    stamp = ",".join(f"{s['name']}@{s['version']}" for s in skill_items)
    if len(stamp) > SKILL_STAMP_MAX:
        raise CrmError(
            "VALIDATION_ERROR", f"skills: name@version,... is longer than {SKILL_STAMP_MAX}", 422,
            details={"field": "skills", "max_length": SKILL_STAMP_MAX},
        )
    rule_items = _items("rules", rules, "ref", RULE_REF_RE, False, MAX_RULES)
    if any(".." in r["ref"] for r in rule_items):
        raise _invalid("rules[].ref must not contain parent references (..)")
    return {"skills": skill_items, "rules": rule_items, "overrides": _overrides(overrides)}
