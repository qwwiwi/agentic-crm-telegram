"""Stage «people»: the same incoming thing taken twice doubles neither people nor events."""

from __future__ import annotations

from harness import Crm, Report, Stand
from people import Intake, ago

PEOPLE = "crm_people where merged_into is null"


def run(stand: Stand, report: Report, full: bool) -> None:
    """A touch, messages, a form, a call, a note – each twice."""
    crm = Crm(stand, "people")
    intake = Intake(crm)
    agent = crm.key("sales-agent", "crm:read,crm:write,crm:contact")
    before = crm.count(PEOPLE)

    tg = 9000000301
    first, second = intake.touch(tg, "start-301"), intake.touch(tg, "start-301")
    report.check("повтор касания не записывается", [(200, True), (200, False)],
                 [(a.status, a.body.get("recorded")) for a in (first, second)])
    intake.link()
    intake.link()
    report.check("из касания собран один человек", 1, crm.count(PEOPLE) - before)

    batch = [(1, "lead", "Здравствуйте!", ago(30)), (2, "founder", "Добрый день!", ago(20))]
    answers = [intake.messages(tg, batch) for _ in range(2)]
    report.check("обе пачки переписки приняты", [200, 200], [a.status for a in answers])
    report.check("сообщение с тем же номером хранится один раз", 2,
                 crm.count(f"crm_dm_messages where chat_tg_id = {tg}"))
    lookup = crm.call("POST", "/crm/v1/persons:lookup", agent, {"tg_id": tg})
    matches = lookup.body.get("matches", [])
    report.check("человек находится один", 1, len(matches))
    person = matches[0]["person_id"] if matches else ""
    timeline = crm.call("GET", f"/crm/v1/persons/{person}/timeline?limit=50", agent)
    texts = [str(item) for item in timeline.body.get("items", [])]
    report.check("в ленте каждое сообщение по разу", (1, 1),
                 tuple(sum(words in item for item in texts) for words in ("Здравствуйте!", "Добрый день!")))

    call = {"direction": "inbound", "channel": "call", "ref": "call-0001"}
    path = f"/crm/v1/persons/{person}/contact-events"
    once, twice = crm.call("POST", path, agent, call), crm.call("POST", path, agent, call)
    report.check("один звонок, записанный дважды, – одно событие",
                 (201, 200, once.body.get("contact_event_id"), 1),
                 (once.status, twice.status, twice.body.get("contact_event_id"),
                  crm.count(f"crm_events where person_id = '{person}' and kind = 'contact_inbound'")))

    note = {"body": "Спрашивает про расписание", "kind": "summary"}
    key = "22222222-2222-4222-8222-222222222222"
    for _ in range(2):
        crm.call("POST", f"/crm/v1/persons/{person}/notes", agent, note, idem=key)
    report.check("повтор записи с тем же ключом повтора – одна заметка", 1, crm.count("crm_events where kind = 'note_added'"))

    unknown = intake.messages(9000000399, [(1, "lead", "Я не из CRM", ago(5))])
    intake.link()
    report.check("сообщения незнакомого не хранятся и человека не создают", (1, 0, 1),
                 (unknown.body.get("unknown"), crm.count("crm_dm_messages where chat_tg_id = 9000000399"),
                  crm.count(PEOPLE) - before))

    # Every submission of the form is its own row (by design); the person is still one.
    form = {"name": "Анна Пример", "email": "anna@verify.example", "telegram": "@anna_verify",
            "role": "владелец", "business": "студия", "task": "отвечать быстрее",
            "experience": "нет", "consent": True}
    sent = [crm.call("POST", "/crm/ingest/applications", intake.key, form) for _ in range(2)]
    intake.link()
    intake.link()
    report.check("анкета принята дважды", [201, 201], [a.status for a in sent])
    report.check("две заявки с одной почтой – один человек", 2, crm.count(PEOPLE) - before)

    if full:
        events = {"items": [{"tg_id": tg, "lead_wrote": True, "last_dm_at": ago(1)}]}
        total = crm.count("crm_events")
        answers = [crm.call("POST", "/crm/ingest/dm-events", intake.key, events) for _ in range(2)]
        report.check("повтор отметок сторожа не плодит событий", ([200, 200], total),
                     ([a.status for a in answers], crm.count("crm_events")))
        report.check("после всех повторов людей столько же", 2, crm.count(PEOPLE) - before)
    crm.close()
