"""Stage «contact»: the permit before a message – refusals, one permit at a time, its closing."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

from expected import POLICY
from harness import ROOT, Crm, Report, Reply, Stand
from people import DAY, HOUR, Intake, Person, ago, text_hash


class Agent:
    """The sales agent: read, write, contact."""

    def __init__(self, crm: Crm, name: str = "sales-agent", scopes: str = "crm:read,crm:write,crm:contact") -> None:
        self.crm = crm
        self.key = crm.key(name, scopes)

    def reserve(self, person: Person, purpose: str, text: str, *, idem: str = "") -> Reply:
        """Ask to send ``text``."""
        return self.crm.call("POST", f"/crm/v1/persons/{person.person_id}/contact-events", self.key,
                             {"channel": "founder_dm", "purpose": purpose, "text_sha256": text_hash(text)},
                             idem=idem)

    def finish(self, event: object, state: str, chat: int | None = None, msg: int | None = None) -> Reply:
        """Say what became of the message."""
        body: dict[str, object] = {"state": state}
        if chat is not None:
            body.update(chat_tg_id=chat, msg_ids=[msg])
        return self.crm.call("PATCH", f"/crm/v1/contact-events/{event}", self.key, body)


def _window(crm: Crm, open_now: bool) -> None:
    """Move the hours of initiative so that the answer does not depend on the clock of the run."""
    if open_now:
        start, end = "00:00", "24:00"
    else:
        hour = (datetime.now(timezone.utc) + timedelta(hours=3)).hour  # Moscow
        start, end = ("20:00", "21:00") if hour < 12 else ("02:00", "03:00")
    crm.sql(f"update public.crm_policy set window_start = '{start}', window_end = '{end}'")


def _permits(crm: Crm, person: Person) -> int:
    return crm.count(f"crm_contact_permits where person_id = '{person.person_id}'")


def _events(crm: Crm, person: Person, kind: str) -> int:
    return crm.count(f"crm_events where person_id = '{person.person_id}' and kind = '{kind}'")


def _waiting(intake: Intake, tg_id: int) -> Person:
    """A person who wrote five minutes ago and has no answer."""
    return intake.person(tg_id, [(1, "lead", "Здравствуйте! Когда старт?", ago(5))])


def _silent(intake: Intake, tg_id: int) -> Person:
    """A person who got our answer three days ago and said nothing since."""
    return intake.person(tg_id, [(1, "lead", "Здравствуйте, расскажите про формат", ago(3 * DAY + HOUR)),
                                 (2, "founder", "Добрый день! Чем занимаетесь?", ago(3 * DAY))])


RACERS = 6


def _race(agent: Agent, person: Person, threads: int = RACERS) -> list[Reply]:
    """Several reservations for one person at the same instant; a thread that failed adds nothing."""
    gate = threading.Barrier(threads)
    answers: list[Reply] = []

    def one(number: int) -> None:
        gate.wait()
        answers.append(agent.reserve(person, "reply", f"Ответ номер {number}"))

    running = [threading.Thread(target=one, args=(n,), daemon=True) for n in range(threads)]
    for thread in running:
        thread.start()
    for thread in running:
        thread.join(timeout=60)
    return answers


def run(stand: Stand, report: Report, full: bool) -> None:
    """The road of one message to a person, and every way it has to stop."""
    crm = Crm(stand, "contact")
    intake, agent = Intake(crm), Agent(crm)
    report.check("правила касаний новой установки", POLICY, crm.sql(
        "select timezone, window_start, window_end, followup_after_hours, max_turns_per_silence, "
        "reserve_minutes from public.crm_policy"))
    _window(crm, False)

    # Never wrote, and «we do not know»: no permit, and the refusal holds.
    stranger = intake.person(9000000201)
    report.check("не писал никогда", (409, "NEVER_WROTE"), agent.reserve(stranger, "first_touch", "Привет").refusal)
    report.check("повторная попытка – тот же отказ", (409, "NEVER_WROTE"),
                 agent.reserve(stranger, "reply", "Привет ещё раз").refusal)
    report.check("отказ не создал брони и событий", (0, 0),
                 (_permits(crm, stranger), _events(crm, stranger, "contact_reserved")))
    unread = intake.person(9000000202, covered=False)
    report.check("переписка не прочитана – тоже отказ", (409, "INBOUND_UNKNOWN"),
                 agent.reserve(unread, "first_touch", "Привет").refusal)
    report.check("брони по непрочитанному чату нет", 0, _permits(crm, unread))
    report.check("закрыть несуществующую бронь нельзя", (404, "CONTACT_EVENT_NOT_FOUND"),
                 agent.finish(999999, "sent").refusal)

    # A person waits: an answer at any hour, one permit at a time.
    anna = _waiting(intake, 9000000203)
    text = "Да, есть вечерняя группа. Прислать расписание?"
    first = agent.reserve(anna, "reply", text, idem="11111111-1111-4111-8111-111111111111")
    report.check("ответ ждущему разрешён и вне часов инициативы", (201, "reserved"),
                 (first.status, first.body.get("state")))
    report.check("бронь пишет событие", 1, _events(crm, anna, "contact_reserved"))
    again = agent.reserve(anna, "reply", text, idem="11111111-1111-4111-8111-111111111111")
    report.check("повтор того же запроса – та же бронь, не вторая",
                 (first.body.get("contact_event_id"), 1), (again.body.get("contact_event_id"), _permits(crm, anna)))
    report.check("вторая бронь не проходит", (409, "TOO_SOON"),
                 agent.reserve(anna, "reply", "Ещё один ответ").refusal)
    report.check("после отказа бронь всё та же одна", 1, _permits(crm, anna))

    # Closing the permit writes the event.
    event = first.body.get("contact_event_id")
    done = agent.finish(event, "sent", anna.tg_id, 100)
    report.check("касание закрыто как отправленное", (200, "sent"), (done.status, done.body.get("state")))
    report.check("закрытие пишет одно событие contact_sent", 1, _events(crm, anna, "contact_sent"))
    report.check("повтор закрытия ничего не меняет", (False, 1),
                 (agent.finish(event, "sent", anna.tg_id, 100).body.get("changed"),
                  _events(crm, anna, "contact_sent")))
    report.check("отправленное нельзя переписать в неудачу", (409, "CONTACT_EVENT_CLOSED"),
                 agent.finish(event, "failed").refusal)
    intake.messages(anna.tg_id, [(100, "founder", text, ago(0))])
    report.check("архив переписки подтверждает отправку", "confirmed",
                 crm.sql(f"select state from public.crm_contact_permits where person_id = '{anna.person_id}'"))

    bella = _waiting(intake, 9000000204)
    failed = agent.reserve(bella, "reply", "Первый вариант")
    closed = agent.finish(failed.body.get("contact_event_id"), "failed")
    report.check("неудачная отправка закрыта и записана", (200, 1),
                 (closed.status, _events(crm, bella, "contact_failed")))
    report.check("после неудачи можно забронировать снова", 201,
                 agent.reserve(bella, "reply", "Второй вариант").status)

    # Initiative: only in the window, one follow-up per silence.
    silent = _silent(intake, 9000000205)
    report.check("напоминание вне часов инициативы", (422, "OUTSIDE_WINDOW"),
                 agent.reserve(silent, "followup", "Напомню о себе").refusal)
    report.check("отказ по часам не создал брони", 0, _permits(crm, silent))
    _window(crm, True)
    follow = agent.reserve(silent, "followup", "Напомню о себе")
    report.check("в часы инициативы напоминание разрешено", 201, follow.status)
    agent.finish(follow.body.get("contact_event_id"), "sent", silent.tg_id, 3)
    report.check("второе напоминание на то же молчание", (409, "FOLLOWUP_LIMIT"),
                 agent.reserve(silent, "followup", "И ещё раз напомню").refusal)

    parallel = 5 if full else 2
    for number in range(parallel):
        person = _waiting(intake, 9000000210 + number)
        answers = _race(agent, person)
        # Every thread has to get an answer: a crash or a time-out is not a refusal.
        statuses = sorted(a.status for a in answers)
        report.check(f"одновременные брони, человек {number + 1}: ровно одна прошла, остальные получили отказ",
                     ([201] + [409] * (RACERS - 1), 1), (statuses, _permits(crm, person)))

    if full:
        declined = _silent(intake, 9000000220)
        answer = crm.call("POST", f"/crm/v1/persons/{declined.person_id}/status", agent.key,
                          {"status": "declined", "reason": "price", "note": "Сейчас дорого"},
                          headers={"If-Match": "0"})
        report.check("агент записывает отказ человека", 200, answer.status)
        report.check("закрытому по инициативе не пишем", (409, "PERSON_CLOSED"),
                     agent.reserve(declined, "followup", "Вернётесь?").refusal)
        _around(report, crm, intake, agent)
        _owner(report, crm, intake)
        _mcp(stand, report, intake, agent, stranger)
    crm.close()


def _around(report: Report, crm: Crm, intake: Intake, agent: Agent) -> None:
    """A message sent past the CRM shows up as a debt: the only trace of a missing permit."""
    person = _waiting(intake, 9000000230)
    intake.messages(person.tg_id, [(9, "founder", "Отправлено мимо CRM", ago(0))])
    debts = crm.call("GET", "/crm/v1/debts?kinds=unlogged_outbound", agent.key)
    found = [item for item in debts.body.get("items", []) if item.get("person_id") == person.person_id]
    report.check("отправленное без брони видно в долгах", 1, len(found))


def _owner(report: Report, crm: Crm, intake: Intake) -> None:
    """The owner's own key: the one way past «we do not write first», and only when said aloud."""
    owner = Agent(crm, "owner", "crm:read,crm:write,crm:contact,crm:founder")
    stranger = intake.person(9000000250)
    report.check("ключ владельца без override незнакомому тоже не пишет", (409, "NEVER_WROTE"),
                 owner.reserve(stranger, "first_touch", "Привет").refusal)
    forced = crm.call("POST", f"/crm/v1/persons/{stranger.person_id}/contact-events", owner.key,
                      {"channel": "founder_dm", "purpose": "first_touch", "text_sha256": text_hash("Привет"),
                       "override": True, "override_reason": "Решил владелец"})
    report.check("ключ владельца с override и причиной пишет", 201, forced.status)


def _mcp(stand: Stand, report: Report, intake: Intake, agent: Agent, stranger: Person) -> None:
    """The agent's own road: the MCP tools over stdio."""
    person = _waiting(intake, 9000000240)
    calls = [["reserve_contact", {"person_id": stranger.person_id, "purpose": "first_touch", "text": "Привет"}],
             ["reserve_contact", {"person_id": person.person_id, "purpose": "reply", "text": "Да, с понедельника"}]]
    env = {**stand.env, "CRM_URL": agent.crm.url, "CRM_KEY": agent.key}
    out = stand.must([stand.mcp_python, ROOT / "scripts" / "verify" / "mcp_calls.py", ROOT / "crm" / "mcp"],
                     stdin=json.dumps(calls), env=env)
    refused, allowed = json.loads(out.strip().splitlines()[-1])
    report.check("MCP: отказ говорит «не отправлять»", (False, "NEVER_WROTE"),
                 (refused.get("error", {}).get("send_allowed"), refused.get("error", {}).get("code")))
    report.check("MCP: разрешение говорит «можно»", True, allowed.get("send_allowed"))
