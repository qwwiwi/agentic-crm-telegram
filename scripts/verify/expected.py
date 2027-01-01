"""What the system must do, written by hand from the README and docs/SECURITY.md.

Never fill these from the code under test: a table taken from the code agrees with any
mistake in it. Change a line only when the task decided that the behaviour changes.
"""

from __future__ import annotations

READ, WRITE, CONTACT, FOUNDER = "crm:read", "crm:write", "crm:contact", "crm:founder"
LOOKUP = "crm:lookup"
DM_WRITE, DM_READ = "agent:dm-archive:write", "agent:dm-archive:read"
EVENTS_WRITE, NOTES_WRITE = "agent:dm-events:write", "agent:notes:write"

# Routes that no single right opens, and how each has to behave.
HEALTH = "open: says it is alive to anybody"
DETAILS = "open: says ok to anybody, more only to crm:read"
PAGE = "open: the page of the screen, no people in it"
SESSION = "open: signing in and out with the password, a key gives no session"
SCREEN = "closed to every key: only the signed-in screen"
NOWHERE = "nothing there: 404 to everybody"

_ANY = ("DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT")

# Every route of the application: method, path as the application names it, and what opens
# it – one right, a tuple of rights (any of them), a frozenset (all of them at once), or
# one of the words above. The stage
# compares the first two columns with the application itself; the third is written by hand.
ROUTES: tuple[tuple[str, str, str | tuple[str, ...] | frozenset[str]], ...] = (
    ("GET", "/crm/v1/persons", READ),
    ("GET", "/crm/v1/persons/{person_id}", READ),
    ("GET", "/crm/v1/persons/{person_id}/timeline", READ),
    ("GET", "/crm/v1/persons/{person_id}/notes", READ),
    ("POST", "/crm/v1/persons:lookup", (READ, LOOKUP)),
    ("POST", "/crm/v1/persons:from-dm", frozenset((READ, WRITE))),
    ("GET", "/crm/v1/debts", READ),
    ("GET", "/crm/v1/model", READ),
    ("GET", "/crm/v1/openapi.json", READ),
    ("GET", "/crm/v1/accompaniment-chats/{chat_id}", READ),
    ("GET", "/crm/v1/agents", READ),
    ("GET", "/crm/v1/agents:metrics", READ),
    ("GET", "/crm/v1/agents/{name}", READ),
    ("GET", "/crm/v1/agents/{name}/metrics", READ),
    ("GET", "/crm/v1/agents/{name}/actions", READ),
    ("POST", "/crm/v1/persons/{person_id}/status", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/notes", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/tags", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/next-actions", WRITE),
    ("PATCH", "/crm/v1/next-actions/{action_id}", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/promises", WRITE),
    ("PATCH", "/crm/v1/promises/{promise_id}", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/primary-contact", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/accompaniment-chat", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/payment-links", WRITE),
    ("POST", "/crm/v1/persons/{person_id}/contact-events", CONTACT),
    ("PATCH", "/crm/v1/contact-events/{event_id}", CONTACT),
    ("POST", "/crm/v1/agents", FOUNDER),
    ("PATCH", "/crm/v1/agents/{name}", FOUNDER),
    ("POST", "/crm/v1/agents/{name}/keys", FOUNDER),
    ("POST", "/crm/v1/agents/{name}/keys/{key_name}/revoke", FOUNDER),
    ("PUT", "/crm/v1/agents/{name}/assignment", FOUNDER),
    ("POST", "/crm/v1/unlogged-outbound/{chat_tg_id}/{msg_id}/mine", FOUNDER),
    ("GET", "/crm/people-layer/people/resolve", FOUNDER),
    ("GET", "/crm/people-layer/people/{person_id}", FOUNDER),
    ("GET", "/crm/people-layer/review", FOUNDER),
    ("GET", "/crm/people-layer/linker/health", FOUNDER),
    ("POST", "/crm/people-layer/people/merge", FOUNDER),
    ("POST", "/crm/people-layer/people/unmerge", FOUNDER),
    ("POST", "/crm/ingest/applications", WRITE),
    ("POST", "/crm/ingest/applications/bind-tg", WRITE),
    ("POST", "/crm/ingest/touches", WRITE),
    ("POST", "/crm/ingest/dm-messages", DM_WRITE),
    ("GET", "/crm/ingest/lead-messages", DM_READ),
    ("POST", "/crm/ingest/dm-events", EVENTS_WRITE),
    ("POST", "/crm/ingest/notes", NOTES_WRITE),
    ("GET", "/health", HEALTH),
    ("GET", "/crm/v1/health", DETAILS),
    ("GET", "/", PAGE),
    ("MOUNT", "/ui", PAGE),
    ("GET", "/api/v1/session", SESSION),
    ("POST", "/api/v1/session", SESSION),
    ("DELETE", "/api/v1/session", SESSION),
    ("GET", "/api/v1/crm/{path:path}", SCREEN),
    *((method, path, NOWHERE) for path in ("/crm/v1", "/crm/v1/{rest:path}") for method in _ANY),
)

# Routes that exist only in the public demo (CRM_PUBLIC_DEMO), open to anybody, no people in
# them. The stage runs with the demo off and does not see them: crm/api/tests/test_public_demo.py.
PUBLIC_DEMO_ROUTES: tuple[tuple[str, str], ...] = tuple(
    (method, path) for path in ("/agent", "/agent/", "/agent.md", "/llms.txt") for method in ("GET", "HEAD"))

# The keys of the stage: name -> rights. Names of agents never get crm:founder.
KEYS = {
    "reader": (READ,),
    "writer": (READ, WRITE),
    "sales-agent": (READ, WRITE, CONTACT),
    "intake": (WRITE, DM_WRITE, EVENTS_WRITE, NOTES_WRITE),
    "history": (DM_READ,),
    "lookup": (LOOKUP,),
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
