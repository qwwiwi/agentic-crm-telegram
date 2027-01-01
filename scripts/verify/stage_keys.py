"""Stage «keys»: who is let in, who is refused and with which code."""

from __future__ import annotations

import re
import time

from expected import DETAILS, HEALTH, KEYS, NOWHERE, PAGE, READ, ROUTES, SCREEN, SESSION
from harness import Crm, Report, Stand
from people import Intake, ago, text_hash


def _table(report: Report, crm: Crm) -> None:
    """The table of routes and the application name the same routes, no more and no less."""
    served = set(crm.routes())
    listed = [(method, path) for method, path, _ in ROUTES]
    report.check("нет маршрутов приложения без строки в expected.py", [], sorted(served - set(listed)))
    report.check("нет строк expected.py без маршрута в приложении", [], sorted(set(listed) - served))
    report.check("в expected.py нет повторных строк", len(set(listed)), len(listed))


def _url(path: str, person: str) -> str:
    """An address for a path of the table: the known person, invented ids elsewhere."""
    values = {"person_id": person, "name": "nobody", "key_name": "nothing", "chat_id": "-1001234567890",
              "path:path": "persons", "rest:path": "nothing-here"}
    return re.sub(r"\{([^}]+)\}", lambda found: values.get(found[1], "1"), path)


def _route(report: Report, crm: Crm, keys: dict[str, str], method: str, path: str,
           opens: str | tuple[str, ...] | frozenset[str], person: str) -> None:
    """One row of the table against every key and against no key at all."""
    if method == "MOUNT":
        method, path = "GET", path + "/"
    url = _url(path, person)
    body = None if method in ("GET", "HEAD", "OPTIONS") else {}
    for name, key in [*keys.items(), ("", "")]:
        rights = KEYS.get(name, ())
        answer = crm.call(method, url, key, body)
        rule = f"{method} {path}: " + (f"ключ «{name}»" if name else "без ключа")
        got = f"{answer.status} {answer.code}"
        if opens == HEALTH:
            report.check(rule, (200, {"status": "ok"}), (answer.status, answer.body))
        elif opens == DETAILS:
            fields = ["db", "linker_enabled", "ok", "version"] if READ in rights else ["ok"]
            report.check(rule, (200, fields), (answer.status, sorted(answer.body)))
        elif opens == PAGE:
            report.true(rule, answer.status in (200, 307), got)
        elif opens == SESSION:
            if method == "GET":
                report.check(rule, (200, {"signed_in": False}), (answer.status, answer.body))
            elif method == "POST":
                report.true(rule + " не входит", 400 <= answer.status < 500
                            and "set-cookie" not in answer.headers, got)
            else:
                report.check(rule, 204, answer.status)
        elif opens == SCREEN:
            report.check(rule, 401, answer.status)
        elif opens == NOWHERE:
            report.check(rule, 404, answer.status)
        elif not name:
            report.check(rule, 401, answer.status)
        elif (opens <= set(rights) if isinstance(opens, frozenset)
              else set(rights) & set((opens,) if isinstance(opens, str) else opens)):
            report.true(rule + " проходит", answer.status not in (401, 403, 429) and answer.status < 500, got)
        else:
            report.check(rule + " нельзя", (403, "FORBIDDEN_SCOPE"), answer.refusal)


def run(stand: Stand, report: Report, full: bool) -> None:
    """No key, a stranger's, a revoked, an expired key, a key without the right, a key with it."""
    # Payment links are off on a fresh install (404): on here, so their right is checked too.
    crm = Crm(stand, "keys", screen=True, flags={"CRM_PAYMENT_LINKS": "true"})
    _table(report, crm)
    keys = {name: crm.key(name, ",".join(scopes)) for name, scopes in KEYS.items() if name != "intake"}
    intake = Intake(crm)
    keys["intake"] = intake.key
    person = intake.person(9000000101, [(1, "lead", "Здравствуйте, сколько стоит?", ago(5))])
    card = f"/crm/v1/persons/{person.person_id}"

    # Refusals by the key itself.
    report.check("без ключа", (401, "UNAUTHORIZED"), crm.call("GET", "/crm/v1/persons").refusal)
    report.check("чужой ключ, которого CRM не выпускала", (401, "UNAUTHORIZED"),
                 crm.call("GET", "/crm/v1/persons", "crmkey_" + "x" * 43).refusal)
    revoked = crm.key("revoked", "crm:read,crm:write")
    crm.sql("update public.crm_api_keys set revoked_at = now() where name = 'revoked'")
    report.check("отозванный ключ: чтение", (401, "KEY_REVOKED"),
                 crm.call("GET", "/crm/v1/persons", revoked).refusal)
    report.check("отозванный ключ: запись", (401, "KEY_REVOKED"),
                 crm.call("POST", f"{card}/notes", revoked, {"body": "x"}).refusal)
    expired = crm.key("expired", "crm:read")
    crm.sql("update public.crm_api_keys set expires_at = now() - interval '1 minute' where name = 'expired'")
    report.check("просроченный ключ", (401, "KEY_EXPIRED"),
                 crm.call("GET", "/crm/v1/persons", expired).refusal)
    health = crm.call("GET", "/crm/v1/health")
    report.check("health без ключа говорит только ok", (200, ["ok"]), (health.status, sorted(health.body)))

    # A key without the right, and the same request with the right.
    note = {"body": "Проверка: спросить про расписание", "kind": "summary"}
    report.check("ключ только на чтение не пишет", (403, "FORBIDDEN_SCOPE"),
                 crm.call("POST", f"{card}/notes", keys["reader"], note).refusal)
    report.check("отказ не оставил заметку", 0, crm.count("crm_events where kind = 'note_added'"))
    report.check("ключ с crm:write пишет", 201, crm.call("POST", f"{card}/notes", keys["writer"], note).status)
    report.check("заметка записана", 1, crm.count("crm_events where kind = 'note_added'"))
    permit = {"channel": "founder_dm", "purpose": "reply", "text_sha256": text_hash("Да, расскажу")}
    report.check("без crm:contact нет брони", (403, "FORBIDDEN_SCOPE"),
                 crm.call("POST", f"{card}/contact-events", keys["writer"], permit).refusal)
    report.check("отказ не создал бронь", 0, crm.count("crm_contact_permits"))
    granted = crm.call("POST", f"{card}/contact-events", keys["sales-agent"], permit)
    report.check("ключ с crm:contact получает бронь", 201, granted.status)
    report.check("ключ агента не выпускает агентов", (403, "FORBIDDEN_SCOPE"),
                 crm.call("POST", "/crm/v1/agents", keys["sales-agent"], {"name": "helper"}).refusal)
    report.check("ключ владельца выпускает агента", 201,
                 crm.call("POST", "/crm/v1/agents", keys["owner"], {"name": "helper"}).status)
    other = crm.key("other-agent", "crm:read,crm:contact")
    event = granted.body["contact_event_id"] if granted.status == 201 else 1
    report.check("чужую бронь другой ключ не закрывает", (404, "CONTACT_EVENT_NOT_FOUND"),
                 crm.call("PATCH", f"/crm/v1/contact-events/{event}", other, {"state": "failed"}).refusal)

    # The screen: nothing without the password, and it only reads.
    report.check("экран без входа не отдаёт людей", 401, crm.call("GET", "/api/v1/crm/persons").status)
    report.check("экран: неверный пароль", 401,
                 crm.call("POST", "/api/v1/session", body={"password": "не тот пароль"}).status)
    signed = crm.call("POST", "/api/v1/session", body={"password": crm.password})
    cookie = {"Cookie": signed.headers.get("set-cookie", "").split(";")[0]}
    report.check("экран: верный пароль", 204, signed.status)
    report.check("экран после входа читает людей", 200,
                 crm.call("GET", "/api/v1/crm/persons", headers=cookie).status)
    report.check("экран ничего не пишет", 405,
                 crm.call("POST", f"/api/v1/crm/persons/{person.person_id}/notes", body=note,
                          headers=cookie).status)

    if not full:
        return
    # Every route against every key: only the named right opens it.
    for method, path, opens in ROUTES:
        _route(report, crm, keys, method, path, opens, person.person_id)

    lookup = keys["lookup"]
    report.check("crm:lookup ищет по tg_id", 200,
                 crm.call("POST", "/crm/v1/persons:lookup", lookup, {"tg_id": person.tg_id}).status)
    report.check("crm:lookup не ищет по почте", (403, "FORBIDDEN_SCOPE"),
                 crm.call("POST", "/crm/v1/persons:lookup", lookup, {"email": "a@demo.example"}).refusal)
    report.check("crm:lookup не видит список", (403, "FORBIDDEN_SCOPE"),
                 crm.call("GET", "/crm/v1/persons", lookup).refusal)
    # A registered agent never holds crm:founder, not even through a key added by hand.
    try:
        crm.key("helper", "crm:read,crm:founder")
        stored = True
    except RuntimeError:
        stored = False
    report.check("ключу с именем агента база не даёт crm:founder", False, stored)
    leaving = crm.key("leaving", "crm:read")
    report.check("ключ до отзыва работает", 200, crm.call("GET", "/crm/v1/persons", leaving).status)
    crm.sql("update public.crm_api_keys set revoked_at = now() where name = 'leaving'")
    time.sleep(5.5)
    report.check("отзыв действует не позже чем через 5 секунд", (401, "KEY_REVOKED"),
                 crm.call("GET", "/crm/v1/persons", leaving).refusal)
    crm.close()
