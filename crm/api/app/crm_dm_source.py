"""What brought a person to the DM: ``dm_source`` of the card.

The first message of the person in the archive decides. It starts with a text one of the
site's buttons puts into the chat (table ``crm_dm_phrases``) – ``via: button``. Otherwise
the last touch before it (a bot start, a gift, an order) – ``via: touch``. Neither, or no
archived message – null: unknown, never a guess. ``acq_source`` is another thing: the very
first touch of the person, whether they wrote or not.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from app import db

logger = logging.getLogger(__name__)


class DmSource(BaseModel):
    source: str
    via: Literal["button", "touch"]
    # The first message itself, not the touch.
    first_message_at: str


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold().replace("ё", "е")


def match_phrase(text: str, phrases: dict[str, str]) -> str | None:
    """The source of the longest phrase the text starts with, as whole words.

    Phrases are compared as the text is: without extra spaces, capitals and «ё». The same
    words under two sources name neither: that would be a guess."""
    said = _plain(text)
    sources: dict[str, set[str]] = {}
    for phrase, source in phrases.items():
        sources.setdefault(_plain(phrase), set()).add(source)
    for start in sorted(sources, key=len, reverse=True):
        if said.startswith(start) and not said[len(start):][:1].isalnum():
            if len(sources[start]) == 1:
                return next(iter(sources[start]))
            logger.warning("crm: crm_dm_phrases has one phrase for several sources: %s",
                           ", ".join(sorted(sources[start])))
            return None
    return None


def resolve(facts: Any) -> DmSource | None:
    """The answer of ``crm_dm_source_facts`` → the field of the card."""
    if not isinstance(facts, dict) or not facts.get("at"):
        return None
    if button := match_phrase(facts.get("text") or "", facts.get("phrases") or {}):
        return DmSource(source=button, via="button", first_message_at=facts["at"])
    if facts.get("touch"):
        return DmSource(source=facts["touch"], via="touch", first_message_at=facts["at"])
    return None


async def of_person(tg_ids: list[int]) -> DmSource | None:
    """The source for a person's chats. A failed read is null: a hint never breaks the card."""
    if not tg_ids:
        return None
    try:
        return resolve(await db.crm_people_rpc("crm_dm_source_facts", {"p_tg_ids": tg_ids}))
    except (db.DatabaseRequestError, httpx.HTTPError):
        logger.warning("crm: dm_source is unavailable (db/install.sh applies the updates)")
        return None
