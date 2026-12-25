"""What the system must do, written by hand from the README and docs/SECURITY.md.

Never fill these from the code under test: a table taken from the code agrees with any
mistake in it. Change a line only when the task decided that the behaviour changes.
"""

from __future__ import annotations

READ, WRITE, CONTACT, FOUNDER = "crm:read", "crm:write", "crm:contact", "crm:founder"
DM_WRITE, DM_READ = "agent:dm-archive:write", "agent:dm-archive:read"
EVENTS_WRITE, NOTES_WRITE = "agent:dm-events:write", "agent:notes:write"

# Method, path, the one right that opens it. {person} is filled with a real person.
ROUTES = (
    ("GET", "/crm/v1/persons", READ),
    ("GET", "/crm/v1/persons/{person}", READ),
    ("GET", "/crm/v1/persons/{person}/timeline", READ),
    ("GET", "/crm/v1/persons/{person}/notes", READ),
    ("GET", "/crm/v1/debts", READ),
    ("GET", "/crm/v1/model", READ),
    ("GET", "/crm/v1/openapi.json", READ),
    ("GET", "/crm/v1/agents", READ),
    ("POST", "/crm/v1/persons/{person}/status", WRITE),
    ("POST", "/crm/v1/persons/{person}/notes", WRITE),
    ("POST", "/crm/v1/persons/{person}/tags", WRITE),
    ("POST", "/crm/v1/persons/{person}/next-actions", WRITE),
    ("POST", "/crm/v1/persons/{person}/promises", WRITE),
    ("POST", "/crm/v1/persons/{person}/primary-contact", WRITE),
    ("POST", "/crm/v1/persons/{person}/accompaniment-chat", WRITE),
    ("POST", "/crm/v1/persons/{person}/contact-events", CONTACT),
    ("PATCH", "/crm/v1/contact-events/1", CONTACT),
    ("POST", "/crm/v1/agents", FOUNDER),
    ("POST", "/crm/v1/agents/nobody/keys", FOUNDER),
    ("POST", "/crm/v1/unlogged-outbound/1/1/mine", FOUNDER),
    ("GET", "/crm/people-layer/review", FOUNDER),
    ("POST", "/crm/people-layer/people/merge", FOUNDER),
    ("POST", "/crm/ingest/applications", WRITE),
    ("POST", "/crm/ingest/applications/bind-tg", WRITE),
    ("POST", "/crm/ingest/touches", WRITE),
    ("POST", "/crm/ingest/dm-messages", DM_WRITE),
    ("GET", "/crm/ingest/lead-messages?application_id=00000000-0000-4000-8000-000000000000", DM_READ),
    ("POST", "/crm/ingest/dm-events", EVENTS_WRITE),
    ("POST", "/crm/ingest/notes", NOTES_WRITE),
)

# The keys of the stage: name -> rights. Names of agents never get crm:founder.
KEYS = {
    "reader": (READ,),
    "writer": (READ, WRITE),
    "sales-agent": (READ, WRITE, CONTACT),
    "intake": (WRITE, DM_WRITE, EVENTS_WRITE, NOTES_WRITE),
    "history": (DM_READ,),
    "owner": (FOUNDER,),
}

# The contact rules of a fresh install (the row of crm_policy): time zone, hours in which
# we may start a talk, hours between our messages, messages per silence, minutes a permit lives.
POLICY = "Europe/Moscow|10:00:00|18:00:00|24|2|10"

# The demo people the screen has to show (crm/db/seed-demo.sql, all invented).
DEMO_ON_LIST = ("Анна Примерова", "Борис Тестов", "Вера Образцова")
DEMO_PEOPLE = 10
# A person with an unanswered message and the words of that message.
DEMO_WAITING = ("Анна Примерова", "У меня студия керамики. Когда старт и сколько это стоит?")
