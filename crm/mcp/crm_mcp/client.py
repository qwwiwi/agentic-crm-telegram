"""HTTP client for the CRM REST API v1 (crm/api).

Lookup is POST with a JSON body: contacts never travel in URLs. List filters go as csv query params.
Writes carry `Idempotency-Key` (and `If-Match` where the API supports it).
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT_S = 10.0

# An issued CRM key as the backend mints it: KEY_PREFIX "crmkey_" + secrets.token_urlsafe(32)
# (crm/api/app/crm_agents.py), i.e. 43 characters of [A-Za-z0-9_-]. The tail length is a floor,
# not an exact count: a longer token is still caught whole.
ISSUED_KEY_RE = re.compile(r"crmkey_[A-Za-z0-9_-]{20,}")
REDACTED = "***"
# Keys this process authenticated with (CrmClient registers each one): redacted from every tool error.
_AUTH_KEYS: set[str] = set()

# What the agent should do next, per error code; the server message stays as is.
HINTS = {
    "UNAUTHORIZED": "ключ CRM неверный, истёк или отозван: проверь CRM_KEY, повтор не поможет",
    "KEY_EXPIRED": "ключ CRM истёк: нужен новый ключ",
    "KEY_REVOKED": "ключ CRM отозван: нужен новый ключ",
    "FORBIDDEN_SCOPE": (
        "у ключа нет нужного права (чтение – crm:read, запись – crm:write, касания – crm:contact, "
        "решения владельца – crm:founder)"
    ),
    "OWNER_ONLY": "это может только владелец: агент не меняет, скажи владельцу",
    "NOT_FOUND": "путь не найден или CRM API выключен флагом",
    "PERSON_NOT_FOUND": "человека с таким person_id нет: найди его через get_person по ключу поиска",
    "VALIDATION_ERROR": "параметры не прошли проверку: смотри details (type, loc) и get_model",
    "IDEMPOTENCY_KEY_REQUIRED": "запись без Idempotency-Key: ошибка MCP-сервера, сообщи разработчику",
    "BAD_CURSOR": "курсор устарел или от другого запроса: повтори список без cursor/before",
    "RATE_LIMITED": "подожди retry_after_s и повтори один раз, не в цикле",
    "CRM_UNAVAILABLE": "CRM временно недоступна: повтори весь вызов позже; запись – с тем же idempotency_key",
    # Writes.
    "IDEMPOTENCY_KEY_REUSED": "этот idempotency_key уже был с другими параметрами: для новой записи не передавай ключ",
    "IDEMPOTENCY_IN_PROGRESS": "запись с этим idempotency_key ещё выполняется: повтори тот же вызов с тем же ключом позже",
    "VERSION_MISMATCH": "карточка изменилась: перечитай get_person (details.version – текущая) и реши заново",
    "FOUNDER_DECISION": "статус поставил владелец: агент его не меняет, скажи владельцу",
    "TRANSITION_NOT_ALLOWED": "такой переход запрещён: допустимые – details.allowed, правила – get_model",
    "PERSON_BOUGHT": "человек оплатил: закрыть его нельзя",
    "DUE_IN_PAST": "срок в прошлом: укажи будущее время",
    "DUE_TOO_FAR": "срок дальше чем через 90 дней: укажи ближе",
    "CONTACT_NOT_OF_PERSON": "этот контакт не принадлежит человеку: сверь с identity в get_person",
    "NOTE_NOT_FOUND": "заметки с таким note_id нет у этого человека: смотри list_notes",
    "PROMISE_NOT_FOUND": "обещания с таким promise_id нет",
    # Accompaniment chat.
    "ACCOMPANIMENT_CHAT_NOT_FOUND": (
        "этот чат ни разу не привязывали к человеку: чат сопровождения бери только из "
        "get_person(person_id).accompaniment_chat, по имени не ищи"
    ),
    "ACCOMPANIMENT_CHAT_HAS_OWNER": (
        "у этого чата уже есть владелец (details.owner_person_id): не повторяй с role: owner и не подбирай "
        "другой чат – скажи владельцу; второго человека в этот чат можно записать только как member"
    ),
    # Payment links: the agent never works around a refusal.
    "PAYMENT_PROVIDER_NOT_CONNECTED": (
        "к CRM не подключён платёжный провайдер: ссылку НЕ выписывай и не повторяй, скажи владельцу "
        "(как подключить – crm/api/app/crm_payment_links.py)"
    ),
    # Contacts: refusals of the anti-spam. Every one means: do not send this message.
    "CONTACT_BLOCKED": "человек запретил писать (стоп-лист или отписка): НЕ отправляй и больше не пиши ему",
    "NEVER_WROTE": "человек ни разу не писал: первыми не пишем, даже по поручению владельца (client_care), НЕ отправляй",
    "INBOUND_UNKNOWN": (
        "CRM не знает, писал ли человек (чат не архивируется): НЕ отправляй; прочитай чат и повтори "
        "reserve_contact с chat_tg_id и seen_inbound_msg_id его последнего сообщения"
    ),
    "STALE_VIEW": (
        "в чате есть наше сообщение новее того, что ты видел (details): НЕ отправляй, перечитай чат и реши заново"
    ),
    "PERSON_CLOSED": "человек закрыт (отказ или нет ответа): НЕ отправляй; пишем снова, только когда он сам напишет",
    "PERSON_POSTPONED": "человек отложил разговор: НЕ отправляй до срока «отложил» (status в get_person)",
    "PERSON_BOUGHT_NO_OUTREACH": "человек уже купил: продажи ему не пишут, НЕ отправляй; нужен контакт – скажи владельцу",
    "FOLLOWUP_LIMIT": "фоллоуп молчащему уже был, второй запрещён: НЕ отправляй, ждём, пока человек напишет сам",
    "TOO_SOON": "с нашего последнего сообщения прошло мало времени: НЕ отправляй, повтори не раньше details.next_allowed_at",
    "OUTSIDE_WINDOW": "инициатива – только 10:00–18:00 МСК: НЕ отправляй сейчас, повтори не раньше details.next_allowed_at",
    "DAILY_CAP": (
        "дневной лимит касаний исчерпан (общий или этому человеку): НЕ отправляй, повтори не раньше "
        "retry_after_s или details.next_allowed_at"
    ),
    # client_care (backend): a service message on the owner's word to a buyer or to anyone
    # who has written to us. CLIENT_CARE_NOT_BUYER comes only from a backend that allows buyers only.
    "CLIENT_CARE_NOT_BUYER": (
        "CRM пока открывает поручение владельца (client_care) только оплатившему, а этот человек не покупал: НЕ отправляй "
        "и не отправляй в обход CRM (chip без резерва); скажи владельцу, что поручение лиду не прошло в CRM"
    ),
    "CLIENT_CARE_PENDING": (
        "по этому человеку прошлый client_care ещё не закрыт: НЕ отправляй новое (одно поручение – до 3 разных "
        "сообщений в сутки, но по одному); сначала finish_contact по старому "
        "(details.unfinished_contact_event_ids): sent – если ушло, failed – если не ушло"
    ),
    "CLIENT_CARE_OWNER_REF_USED": (
        "по этому поручению владельца (owner_ref) этому человеку уже ушло или ждёт в резерве то, что CRM не даёт "
        "повторить: НЕ отправляй. Одно поручение – до 3 разных сообщений в сутки (client_care_per_day), одно и то же "
        "дважды нельзя. Если отказ пришёл на finish_contact sent: другое касание по этому owner_ref уже sent, этот "
        "резерв остаётся как есть – закрой его finish_contact failed и скажи владельцу, что сообщение могло уйти дважды"
    ),
    "CLIENT_CARE_DUPLICATE_TEXT": (
        "тот же текст этому человеку уже уходил недавно (или ждёт в резерве): НЕ отправляй; перечитай чат, "
        "повторять без нужды не надо, нужен другой текст – спроси владельца"
    ),
    "CLIENT_CARE_CAP": (
        "лимит client_care на этого человека за сутки исчерпан (по умолчанию 3 за 24 часа): НЕ отправляй, на сегодня "
        "стоп; скажи владельцу, повтор – не раньше retry_after_s или details.next_allowed_at"
    ),
    # Agents in the CRM.
    "PERIOD_TOO_LONG": "период метрик длиннее 90 дней: сузь from / to",
    "KEY_NAME_TAKEN": "имя ключа занято (в том числе ключом из env): передай другой key_name или не передавай его",
    "SCOPES_INVALID": (
        "scopes пусты или неизвестны: допустимы crm:read, crm:write, crm:contact, crm:lookup и четыре фоновых "
        "agent:dm-archive:write, agent:dm-archive:read, agent:dm-events:write, agent:notes:write; crm:founder не выдаётся никогда; список сервера главный"
    ),
    "SCOPE_NOT_ISSUABLE": (
        "crm:founder через API не выдаётся никогда: отказ окончательный, ключ владельца заводят вручную; скажи владельцу"
    ),
    "OVERRIDE_WIDENS": (
        "переопределение агента может только ужесточать политику сервера (окно уже, лимиты меньше, паузы больше, "
        "reply_within_minutes ≤ 10): поле – в details.field"
    ),
    "AGENT_EXISTS": "агент с таким именем уже есть: смотри get_agent, второй раз его не создают",
    "AGENT_NOT_FOUND": "агента с таким именем нет в реестре: сверь имя через list_agents, угадывать не надо",
    "AGENT_RETIRED": "агент снят с эксплуатации: ключ ему НЕ выдают и вызов не повторяй; вернуть агента – решение владельца",
    "FOUNDER_KEY_NAME": "это имя занято ключом владельца: имя агента выбери другое, ключ владельца не трогай",
    "FOUNDER_KEY_REQUIRED": "реестр ведёт только ключ владельца, вызов сделан ключом агента: НЕ повторяй, скажи владельцу",
    "KEY_NOT_FOUND": "у этого агента нет ключа с таким именем: сверь keys[].name через get_agent",
    "KEY_EXISTS": "такой ключ уже записан (тот же digest): новый не выдан, смотри keys в get_agent, повтор не поможет",
    "CONTACT_EVENT_NOT_FOUND": "касания с таким contact_event_id нет: id бери из ответа reserve_contact",
    "CONTACT_EVENT_CLOSED": (
        "касание уже закрыто (sent, failed или резерв истёк): второй раз не закрывай; новое сообщение – новый "
        "reserve_contact"
    ),
}


# No answer arrived: a read is safe to ask again, a write may or may not have been applied.
OUTCOME_UNKNOWN = "no answer arrived, so whether the request took effect is unknown"


def redact_secrets(value: Any) -> Any:
    """Copy of a JSON-like value with every secret replaced by `***`, at any depth (strings and dict keys).

    Secrets: the keys this process authenticated with, and anything shaped like an issued CRM key
    (`ISSUED_KEY_RE`). Other values, numbers and the structure stay as they are.
    """
    if isinstance(value, str):
        for key in _AUTH_KEYS:
            value = value.replace(key, REDACTED)
        return ISSUED_KEY_RE.sub(REDACTED, value)
    if isinstance(value, dict):
        return {redact_secrets(k): redact_secrets(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_secrets(v) for v in value]
    return value


class CrmError(Exception):
    """An API or transport error in the API's error shape."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int | None = None,
        retry_after_s: int | None = None,
        details: Any = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.retry_after_s = retry_after_s
        self.details = details
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        """Return `{code, message, status[, retry_after_s, details, hint]}` for structuredContent.error."""
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.status is not None:
            out["status"] = self.status
        if self.retry_after_s is not None:
            out["retry_after_s"] = self.retry_after_s
        if self.details is not None:
            out["details"] = self.details
        hint = self.hint or HINTS.get(self.code)
        if hint:
            out["hint"] = hint
        return out


@dataclass(frozen=True)
class Config:
    """Connection settings. The key is excluded from repr so it never lands in logs."""

    base_url: str
    key: str = field(repr=False)
    timeout_s: float = DEFAULT_TIMEOUT_S

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        """Read CRM_URL and CRM_KEY (optional CRM_TIMEOUT_S).

        Raises:
            CrmError: CONFIG_ERROR when a variable is missing or malformed.
        """
        env = os.environ if env is None else env
        base_url = env.get("CRM_URL", "").strip().rstrip("/")
        key = env.get("CRM_KEY", "").strip()
        if not base_url or not key:
            raise CrmError("CONFIG_ERROR", "CRM_URL and CRM_KEY must be set")
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise CrmError("CONFIG_ERROR", "CRM_URL must be an http(s) URL")
        try:
            timeout_s = float(env.get("CRM_TIMEOUT_S", DEFAULT_TIMEOUT_S))
        except ValueError as exc:
            raise CrmError("CONFIG_ERROR", "CRM_TIMEOUT_S must be a number") from exc
        return cls(base_url=base_url, key=key, timeout_s=timeout_s)


class CrmClient:
    """Calls used by the MCP tools: reads, and writes with an idempotency key."""

    def __init__(self, config: Config) -> None:
        self._config = config
        if config.key:
            _AUTH_KEYS.add(config.key)
        # What the last exchange did, for the MCP's per-write debug line (no bodies).
        self.last_idempotency_header = False
        self.last_status: int | None = None

    async def get_person(self, person_id: str, expand: list[str] | None = None) -> dict[str, Any]:
        """GET /crm/v1/persons/{person_id}. `person_id` must already be a validated UUID."""
        params = {"expand": ",".join(expand)} if expand else None
        return await self._request("GET", f"/crm/v1/persons/{person_id}", params=params)

    async def lookup(self, key: str, value: str | int) -> dict[str, Any]:
        """POST /crm/v1/persons:lookup with `{key: value}` → `{matches: [...], truncated}`.

        The value goes only in the JSON body: contacts never appear in a URL or a log line.
        """
        return await self._request("POST", "/crm/v1/persons:lookup", body={key: value})

    async def list_persons(self, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/persons with already validated, csv-joined filters."""
        return await self._request("GET", "/crm/v1/persons", params=params or None)

    async def list_debts(self, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/debts."""
        return await self._request("GET", "/crm/v1/debts", params=params or None)

    async def get_timeline(self, person_id: str, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/persons/{person_id}/timeline. `person_id` must already be a validated UUID."""
        return await self._request("GET", f"/crm/v1/persons/{person_id}/timeline", params=params or None)

    async def get_model(self) -> dict[str, Any]:
        """GET /crm/v1/model: stages, statuses, transitions, windows, limits."""
        return await self._request("GET", "/crm/v1/model")

    async def list_notes(self, person_id: str, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/persons/{person_id}/notes, newest first."""
        return await self._request("GET", f"/crm/v1/persons/{person_id}/notes", params=params or None)

    # Writes. `person_id` and path ids must already be validated.

    async def set_status(self, person_id: str, body: dict[str, Any], key: str, if_match: int | None) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/status."""
        return await self._write("POST", f"/persons/{person_id}/status", body, key, if_match)

    async def add_note(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/notes → 201 {person_id, note_id, at}."""
        return await self._write("POST", f"/persons/{person_id}/notes", body, key)

    async def update_tags(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/tags → {added, removed, tags}."""
        return await self._write("POST", f"/persons/{person_id}/tags", body, key)

    async def set_next_action(
        self, person_id: str, body: dict[str, Any], key: str, if_match: int | None
    ) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/next-actions → 201."""
        return await self._write("POST", f"/persons/{person_id}/next-actions", body, key, if_match)

    async def close_next_action(self, next_action_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """PATCH /crm/v1/next-actions/{next_action_id} with {state}."""
        return await self._write("PATCH", f"/next-actions/{next_action_id}", body, key)

    async def record_promise(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/promises → 201."""
        return await self._write("POST", f"/persons/{person_id}/promises", body, key)

    async def resolve_promise(self, promise_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """PATCH /crm/v1/promises/{promise_id} with {state}."""
        return await self._write("PATCH", f"/promises/{promise_id}", body, key)

    async def set_primary_contact(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/primary-contact; the contact goes only in the body."""
        return await self._write("POST", f"/persons/{person_id}/primary-contact", body, key)

    # Accompaniment chat. Backend flag off: 404 NOT_FOUND.

    async def get_accompaniment_chat(self, chat_id: int) -> dict[str, Any]:
        """GET /crm/v1/accompaniment-chats/{chat_id}. `chat_id` must already be a validated supergroup id."""
        return await self._request("GET", f"/crm/v1/accompaniment-chats/{chat_id}")

    async def set_accompaniment_chat(
        self, person_id: str, body: dict[str, Any], key: str, if_match: int
    ) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/accompaniment-chat; `If-Match` is required by the server."""
        return await self._write("POST", f"/persons/{person_id}/accompaniment-chat", body, key, if_match)

    # Payment links: 501 PAYMENT_PROVIDER_NOT_CONNECTED until a provider is plugged into the API.

    async def issue_payment_link(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/payment-links; 404 NOT_FOUND while a backend flag is off."""
        return await self._write("POST", f"/persons/{person_id}/payment-links", body, key)

    # Contacts. Texts never travel: the body carries only text_sha256.

    async def add_contact_event(self, person_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """POST /crm/v1/persons/{person_id}/contact-events: reserve an outbound or log an inbound contact."""
        return await self._write("POST", f"/persons/{person_id}/contact-events", body, key)

    async def finish_contact_event(self, event_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        """PATCH /crm/v1/contact-events/{event_id} with {state: sent | failed, chat_tg_id?, msg_ids?}."""
        return await self._write("PATCH", f"/contact-events/{event_id}", body, key)

    # Agents (crm/api/app/crm_agents.py of the backend). No Idempotency-Key: these routes do not take one
    # (a stored answer of a key issue would hold the key). Names in paths must already be validated.

    async def list_agents(self) -> dict[str, Any]:
        """GET /crm/v1/agents: the registry with every agent's keys and assignment."""
        return await self._request("GET", "/crm/v1/agents")

    async def get_agent(self, name: str) -> dict[str, Any]:
        """GET /crm/v1/agents/{name}: the card with keys, assignment and the registry journal."""
        return await self._request("GET", f"/crm/v1/agents/{name}")

    async def agent_metrics(self, name: str, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/agents/{name}/metrics."""
        return await self._request("GET", f"/crm/v1/agents/{name}/metrics", params=params or None)

    async def all_agents_metrics(self, params: dict[str, str]) -> dict[str, Any]:
        """GET /crm/v1/agents:metrics: every agent and the founder baseline."""
        return await self._request("GET", "/crm/v1/agents:metrics", params=params or None)

    async def create_agent(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /crm/v1/agents with {name, owner, host, purpose} → 201 (`crm:founder`)."""
        return await self._request("POST", "/crm/v1/agents", body=body)

    async def update_agent(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        """PATCH /crm/v1/agents/{name} with any of {owner, host, purpose, status} (`crm:founder`)."""
        return await self._request("PATCH", f"/crm/v1/agents/{name}", body=body)

    async def issue_agent_key(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST /crm/v1/agents/{name}/keys → 201 with the new `key`, shown once. One attempt, never repeated."""
        return await self._request("POST", f"/crm/v1/agents/{name}/keys", body=body)

    async def revoke_agent_key(self, name: str, key_name: str) -> dict[str, Any]:
        """POST /crm/v1/agents/{name}/keys/{key_name}/revoke (no body); a repeat answers `changed: false`."""
        return await self._request("POST", f"/crm/v1/agents/{name}/keys/{key_name}/revoke")

    async def set_agent_assignment(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        """PUT /crm/v1/agents/{name}/assignment with {skills, rules, overrides}: replaces the whole assignment."""
        return await self._request("PUT", f"/crm/v1/agents/{name}/assignment", body=body)

    async def _write(
        self,
        method: str,
        path: str,
        body: dict[str, Any],
        idempotency_key: str,
        if_match: int | None = None,
    ) -> dict[str, Any]:
        """POST/PATCH under /crm/v1 with `Idempotency-Key` and optional `If-Match: "<version>"`.

        Path ids must already be validated. Adds `replayed: true` when the server answers
        from its idempotency store (`Idempotent-Replayed: true`), otherwise `replayed: false`.
        """
        headers = {"Idempotency-Key": idempotency_key}
        if if_match is not None:
            headers["If-Match"] = f'"{if_match}"'
        data, resp_headers = await self._exchange(method, "/crm/v1" + path, body=body, headers=headers)
        replayed = resp_headers.get("Idempotent-Replayed", "").strip().lower() == "true"
        return {**data, "replayed": replayed}

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data, _ = await self._exchange(method, path, params=params, body=body)
        return data

    async def _exchange(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[dict[str, Any], httpx.Headers]:
        headers = {**(headers or {}), "Authorization": f"Bearer {self._config.key}", "Accept": "application/json"}
        self.last_idempotency_header = "Idempotency-Key" in headers
        self.last_status = None
        try:
            async with httpx.AsyncClient(timeout=self._config.timeout_s) as http:
                resp = await http.request(
                    method, self._config.base_url + path, params=params, json=body, headers=headers
                )
        except httpx.TimeoutException as exc:
            raise CrmError("CRM_UNAVAILABLE", f"CRM API timed out: {OUTCOME_UNKNOWN}") from exc
        except httpx.HTTPError as exc:
            # The exception text holds only the URL, never the request headers or body.
            raise CrmError("CRM_UNAVAILABLE", f"CRM API unreachable ({type(exc).__name__}): {OUTCOME_UNKNOWN}") from exc
        self.last_status = resp.status_code
        try:
            data: Any = resp.json()
        except ValueError:
            data = None
        if resp.is_success:
            if not isinstance(data, dict):
                raise CrmError("BAD_RESPONSE", "CRM API returned non-object JSON", resp.status_code)
            return data, resp.headers
        err = _error_from(resp.status_code, data)
        if resp.status_code == 429:
            # 429 is the request rate limit, or an anti-spam DAILY_CAP / CLIENT_CARE_CAP that must keep its own code.
            if err.code in ("RATE_LIMITED", "HTTP_429"):
                raise _rate_limited(resp.headers.get("Retry-After"))
            err.retry_after_s = _seconds(resp.headers.get("Retry-After"))
        raise err


def _rate_limited(retry_after: str | None) -> CrmError:
    """429: no retry here, the agent decides when to call again (limit 60/min per key, shared by all tools)."""
    seconds = _seconds(retry_after)
    wait = f"in {seconds} s" if seconds is not None else "in a minute"
    message = f"CRM API rate limit (60 requests/min per key, shared by all tools): call again {wait}, not in a loop"
    return CrmError("RATE_LIMITED", message, 429, retry_after_s=seconds)


def _seconds(retry_after: str | None) -> int | None:
    """`Retry-After` in whole seconds, or None when absent or not a number."""
    return int(retry_after) if retry_after and retry_after.strip().isdigit() else None


def _error_from(status: int, body: Any) -> CrmError:
    """Map a non-2xx response to CrmError, preferring the error envelope {"error": {...}}."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("code"), str):
            message = err.get("message")
            return CrmError(err["code"], message if isinstance(message, str) else "", status, details=err.get("details"))
    return CrmError(f"HTTP_{status}", "CRM API error without the error envelope", status)
