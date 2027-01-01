"""The content map: your materials in one JSON file, and what to offer a person next.

``CRM_CONTENT_MAP`` names the file, by default ``crm/content/content-map.json`` – your own copy of
``content-map.example.json``. Nothing is sent and nothing is written here: ``suggest`` compares the map with the
person's card (touches ``gift_claim`` and tags ``custom: got_<key>``) and names candidates with a reason.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from crm_mcp.client import CrmError

CONTENT_DIR = Path(__file__).resolve().parents[2] / "content"
GIFT_KIND = "gift_claim"  # the touch of a funnel bot: the person took a material, `source` = its key
TAG_PREFIX = "got_"  # the tag an agent or a person sets after sending a material by hand
CANDIDATES_MAX = 3
TAG_MAX = 48  # the server's limit on a tag (crm_lead_tags.TAG_MAX)
DIGITS_MAX = 6  # seven digits and more look like a phone: the server refuses such a tag
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,43}")
BOUGHT_STATES = ("paid", "comp", "partial")
CLOSED = ("declined", "postponed", "no_response")
# Parameters that only say where a visitor came from: two links that differ in them open the same thing.
TRACKING = frozenset(("fbclid", "gclid", "gbraid", "wbraid", "yclid", "ysclid", "igsh", "igshid", "si", "ttclid",
                      "twclid", "msclkid", "mc_cid", "mc_eid", "_openstat"))

SUGGEST_NEXT_DESCRIPTION = (
    "Что предложить человеку дальше по карте контента. Только чтение: ничего не отправляет и не записывает. "
    "Смотрит, какие материалы человек уже получил (касания gift_claim и метки custom: got_<ключ>), и даёт до трёх "
    "candidates с причиной why: сначала следующий шаг после последнего полученного, потом материал под его боль "
    "(метки pain), потом материал для начала. Пусто – в reason написано почему, сам материал не придумывай. "
    "received – что уже получил; unknown_keys – полученное, которого нет в карте: скажи владельцу. "
    "warnings – что сделать или проверить раньше (человек ждёт ответа, ни разу не писал, закрыт). "
    "Это предложение, а не разрешение писать: путь прежний – reserve_contact, отправка, finish_contact, и сразу "
    "update_tags с меткой из поля tag, чтобы не предложить то же второй раз. Отказ reserve_contact окончателен."
)


def _squash(text: str) -> str:
    """Lower case, one space between words: how the server stores a tag."""
    return " ".join(text.split()).lower()


def _key(value: str) -> str:
    """A key has to be a touch `source` and, behind `got_`, a tag at the same time."""
    if not _KEY_RE.fullmatch(value):
        raise ValueError("key: латиница в нижнем регистре, цифры, - и _, до 44 знаков")
    if sum(c.isdigit() for c in value) > DIGITS_MAX:
        raise ValueError(f"key: не больше {DIGITS_MAX} цифр, иначе метка похожа на телефон")
    return value


def _pain(value: str) -> str:
    """A pain is compared with a tag of the person, so it must be able to be one."""
    tag = _squash(value)
    if not tag or len(tag) > TAG_MAX or not re.fullmatch(r"[\w .+\-]+", tag) or sum(c.isdigit() for c in tag) > DIGITS_MAX:
        raise ValueError(f"боль – короткая метка до {TAG_MAX} знаков: буквы, цифры, пробел, _ - . +")
    return tag


def _word(value: str) -> str:
    word = _squash(value)
    if not word:
        raise ValueError("пустое кодовое слово")
    return word


def _link(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("ссылка должна начинаться с http:// или https://")
    return value.strip()


def link_id(url: str) -> str:
    """What two links are compared by: no scheme, no tracking parameters, no closing slash."""
    parts = urlsplit(url)
    query = sorted((name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
                   if name.lower() not in TRACKING and not name.lower().startswith("utm_"))
    return parts.netloc.lower() + parts.path.rstrip("/") + ("?" + urlencode(query) if query else "")


Key = Annotated[str, AfterValidator(_key)]


class Material(BaseModel):
    """One material of the map."""

    model_config = ConfigDict(extra="forbid", strict=True)

    key: Key
    title: Annotated[str, Field(min_length=1, max_length=200)]
    type: Literal["guide", "video", "lesson", "offer"]
    codewords: list[Annotated[str, AfterValidator(_word)]] = []
    links: Annotated[list[Annotated[str, AfterValidator(_link)]], Field(min_length=1)]
    pains: list[Annotated[str, AfterValidator(_pain)]] = []
    entry: bool = False
    next: list[Key] = []
    active: bool = True

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("пустое название")
        return value.strip()


class ContentMap(BaseModel):
    """The whole map: every key, codeword and link belongs to one material, every `next` leads somewhere."""

    model_config = ConfigDict(extra="forbid", strict=True)

    about: str = ""
    materials: Annotated[list[Material], Field(min_length=1)]

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        owners: dict[tuple[str, str], str] = {}
        for material in self.materials:
            names = [("ключ", material.key)]
            names += [("кодовое слово", word) for word in material.codewords]
            names += [("ссылка", link_id(url)) for url in material.links]
            for name in names:
                if name in owners:
                    raise ValueError(f"{name[0]} «{name[1]}» повторяется: {owners[name]} и {material.key}")
                owners[name] = material.key
        for material in self.materials:
            for key in material.next:
                if ("ключ", key) not in owners:
                    raise ValueError(f"{material.key}: в next нет такого материала: {key}")
                if key == material.key:
                    raise ValueError(f"{material.key}: next ведёт на самого себя")
        return self

    def by_key(self) -> dict[str, Material]:
        """Materials by their keys, in the order of the file."""
        return {m.key: m for m in self.materials}


@dataclass(frozen=True)
class Received:
    """One material the person already has."""

    key: str
    at: datetime | None
    via: Literal["touch", "tag"]


def map_path() -> Path:
    """The file named by CRM_CONTENT_MAP, else your own copy of the example."""
    return Path(os.environ.get("CRM_CONTENT_MAP") or CONTENT_DIR / "content-map.json")


def load_map(path: Path) -> ContentMap:
    """Read and check the map.

    Args:
        path: the JSON file.

    Returns:
        The checked map.

    Raises:
        CrmError: CONTENT_MAP_MISSING without the file, CONTENT_MAP_BROKEN with the first defects named.
    """
    if not path.is_file():
        raise CrmError(
            "CONTENT_MAP_MISSING", f"нет карты контента: {path}",
            hint="скопируй crm/content/content-map.example.json в content-map.json, впиши материалы владельца или "
                 "задай путь в CRM_CONTENT_MAP; до этого материалы не предлагай",
        )
    try:
        return ContentMap.model_validate_json(path.read_bytes())
    except ValidationError as exc:
        defects = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'карта'}: {e['msg'].removeprefix('Value error, ')}" for e in exc.errors()[:5]
        )
        raise CrmError("CONTENT_MAP_BROKEN", f"{path.name}: {defects}",
                       hint="исправь карту контента; пока она с ошибкой, материалы не предлагай") from exc


def _when(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _moment(got: Received) -> datetime:
    """When it was given, for comparing. A tag without a time is set by hand, after the funnel bot did its part."""
    if got.at is not None:
        return got.at
    return (datetime.max if got.via == "tag" else datetime.min).replace(tzinfo=UTC)


def received(card: dict[str, Any]) -> list[Received]:
    """What the person already got, the latest first, each material once, by the last time it was given.

    A touch has the time of the event, a tag the time it was set. A tag without a time counts as later than the
    touches, in the order of the card.
    """
    records = []
    for touch in card.get("acq_touches") or []:
        if touch.get("kind") == GIFT_KIND and touch.get("source"):
            records.append(Received(str(touch["source"]), _when(touch.get("occurred_at")), "touch"))
    for tag in card.get("tags") or []:
        name = str(tag.get("tag") or "")
        if tag.get("kind") == "custom" and name.startswith(TAG_PREFIX):
            records.append(Received(name.removeprefix(TAG_PREFIX), _when(tag.get("at")), "tag"))
    found: dict[str, Received] = {}
    for got in records:
        if got.key not in found or _moment(got) > _moment(found[got.key]):
            found[got.key] = got
    return sorted(found.values(), key=_moment)[::-1]


def _bought(card: dict[str, Any]) -> bool:
    status = card.get("status") if isinstance(card.get("status"), dict) else {}
    return card.get("pay_state") in BOUGHT_STATES or status.get("value") == "bought"


def _warnings(card: dict[str, Any]) -> list[str]:
    """What the agent has to do or know before it offers anything."""
    debt = card.get("reply_debt") if isinstance(card.get("reply_debt"), dict) else {}
    status = card.get("status") if isinstance(card.get("status"), dict) else {}
    out = []
    if debt.get("owes_reply") is True:
        out.append("человек ждёт ответа: сначала ответь на его вопрос, материал – после")
    elif not debt.get("last_inbound_at"):
        out.append("в CRM нет ни одного сообщения от человека: первыми не пишем, предложи, когда напишет сам")
    if status.get("value") in CLOSED:
        out.append(f"статус {status['value']}: сам разговор не начинай, предложи, когда человек вернётся")
    if _bought(card):
        out.append("человек уже купил: продающие материалы (offer) не предлагаем, первыми ему не пишем")
    return out


def _candidates(content: ContentMap, got: list[Received], card: dict[str, Any]) -> list[tuple[Material, str]]:
    """Up to CANDIDATES_MAX materials with a reason, from the first rule that gives any."""
    materials = content.by_key()
    have = {g.key for g in got}

    def fits(material: Material) -> bool:
        return material.active and material.key not in have and not (material.type == "offer" and _bought(card))

    # The steps after the latest material; all taken – the steps after the one before it.
    for last in got:
        if last.key in materials:
            steps = [materials[k] for k in dict.fromkeys(materials[last.key].next) if fits(materials[k])]
            if steps:
                title = materials[last.key].title
                return [(m, f"следующий шаг после «{title}»") for m in steps][:CANDIDATES_MAX]
    pains = [_squash(str(t.get("tag") or "")) for t in card.get("tags") or [] if t.get("kind") == "pain"]
    matched = [(m, pain) for m in content.materials if fits(m) for pain in pains if pain in m.pains]
    if matched:
        firsts = {m.key: (m, f"подходит к боли «{pain}»") for m, pain in reversed(matched)}
        return [firsts[key] for key in dict.fromkeys(m.key for m, _ in matched)][:CANDIDATES_MAX]
    return [(m, "с этого начинают") for m in content.materials if m.entry and fits(m)][:CANDIDATES_MAX]


def suggest(content: ContentMap, card: dict[str, Any]) -> dict[str, Any]:
    """What to offer the person next.

    Args:
        content: the checked map.
        card: the full card of GET /crm/v1/persons/{id}.

    Returns:
        ``received``, up to three ``candidates`` with ``why``, or ``reason`` when there is nothing to offer.
    """
    materials = content.by_key()
    got = received(card)
    known = [g for g in got if g.key in materials]
    # The server could not read the tags: a material marked only by a tag would be offered again.
    blind = card.get("tags_unavailable") is True
    chosen = [] if blind else _candidates(content, known, card)
    out: dict[str, Any] = {
        "person_id": card.get("person_id"),
        "received": [
            {"key": g.key, "title": materials[g.key].title, "via": g.via, **({"at": g.at.isoformat()} if g.at else {})}
            for g in known
        ],
        "candidates": [
            {"key": m.key, "title": m.title, "type": m.type, "link": m.links[0], "why": why, "tag": TAG_PREFIX + m.key}
            for m, why in chosen
        ],
    }
    if unknown := [g.key for g in got if g.key not in materials]:
        out["unknown_keys"] = unknown
    if blind:
        out["reason"] = ("метки человека сейчас не прочитались, received неполный: ничего не предлагай, "
                         "повтори suggest_next через минуту")
    elif not chosen:
        out["reason"] = (
            "предлагать нечего: всё подходящее из карты человек уже получил, остальное ему не подходит или выключено"
            if known else "предлагать нечего: в карте нет включённого материала, с которого начинают"
        )
    if warnings := _warnings(card):
        out["warnings"] = warnings
    if not blind:
        out["next_step"] = "это предложение, а не разрешение: перед отправкой reserve_contact, после – finish_contact и метка tag"
    return out
