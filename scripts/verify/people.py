"""Invented people of a stage, created the way a real one appears: a touch, then the DM archive."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from harness import Crm, Reply

MINUTE, HOUR, DAY = 1.0, 60.0, 1440.0


def ago(minutes: float) -> str:
    """A moment this many minutes back, as the intake takes it."""
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def text_hash(text: str) -> str:
    """The fingerprint of a message: the text itself never goes to a reservation."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


@dataclass
class Person:
    """One invented person."""

    tg_id: int
    person_id: str


class Intake:
    """The collector of incoming things: the key of the archiver."""

    def __init__(self, crm: Crm) -> None:
        self.crm = crm
        self.key = crm.key("intake", "crm:write,agent:dm-archive:write,agent:dm-events:write,agent:notes:write")

    def touch(self, tg_id: int, source_ref: str) -> Reply:
        """The person pressed «Start» in the bot."""
        return self.crm.call("POST", "/crm/ingest/touches", self.key, {
            "kind": "bot_start", "source_ref": source_ref, "source": "dm", "tg_id": tg_id,
            "name": f"Выдуманный {tg_id % 1000}", "occurred_at": ago(8 * DAY)})

    def messages(self, tg_id: int, items: list[tuple[int, str, str, str]], *, covered: bool = True) -> Reply:
        """(msg_id, author, text, sent_at) of one chat; ``covered`` = the chat is read to the end."""
        body: dict[str, object] = {"items": [
            {"chat_tg_id": tg_id, "msg_id": number, "author": author, "text": text, "sent_at": sent}
            for number, author, text, sent in items]}
        if covered:
            body["chat_status"] = [{"tg_id": tg_id, "status": "covered", "covered_through": ago(0)}]
        return self.crm.call("POST", "/crm/ingest/dm-messages", self.key, body)

    def link(self) -> None:
        """What the API does every two minutes: rows of the sources become people."""
        self.crm.sql("select public.crm_link_batch(1000, true)")

    def person(self, tg_id: int, items: list[tuple[int, str, str, str]] | None = None, *,
               covered: bool = True) -> Person:
        """A touch, the chat (if any), the linking pass; then the person's id."""
        answer = self.touch(tg_id, f"verify-{tg_id}")
        if answer.status != 200:
            raise RuntimeError(f"касание не принято: {answer.status} {answer.body}")
        if items is not None or covered:
            answer = self.messages(tg_id, items or [], covered=covered)
            if answer.status != 200:
                raise RuntimeError(f"переписка не принята: {answer.status} {answer.body}")
        self.link()
        found = self.crm.sql(
            "select public.crm_person_root(l.person_id) from public.crm_person_links l "
            "join public.crm_acq_touches t on l.source_table = 'crm_acq_touches' and l.source_id = t.id::text "
            f"where t.tg_id = {tg_id} limit 1")
        if not found:
            raise RuntimeError(f"человек {tg_id} не собран из касания")
        return Person(tg_id, found)
