"""Stage «keys»: who is let in, who is refused and with which code."""

from __future__ import annotations

import time

from expected import KEYS, ROUTES
from harness import Crm, Report, Stand
from people import Intake, ago, text_hash


def run(stand: Stand, report: Report, full: bool) -> None:
    """No key, a stranger's, a revoked, an expired key, a key without the right, a key with it."""
    crm = Crm(stand, "keys", screen=True)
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
    for method, path, scope in ROUTES:
        path = path.format(person=person.person_id)
        body = None if method == "GET" else {}
        for name, scopes in KEYS.items():
            answer = crm.call(method, path, keys[name], body)
            if scope in scopes:
                report.true(f"{method} {path}: ключ «{name}» проходит",
                            answer.status not in (401, 403, 429) and answer.status < 500,
                            f"{answer.status} {answer.code}")
            else:
                report.check(f"{method} {path}: ключу «{name}» нельзя", (403, "FORBIDDEN_SCOPE"), answer.refusal)
        report.check(f"{method} {path}: без ключа", 401, crm.call(method, path, body=body).status)

    lookup = crm.key("lookup", "crm:lookup")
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
