"""Ready answers with screenshots: one file per answer in crm/mcp/answers (or CRM_ANSWERS_DIR), images next to it.

A file is `<id>.md`: a `---` frontmatter block of `key: <JSON value>` lines (valid YAML, parsed without a
YAML library), then the answer text. Local files only: no CRM HTTP call, no key.
"""

import datetime
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from crm_mcp.client import CrmError

ANSWERS_DIR = Path(os.environ.get("CRM_ANSWERS_DIR") or Path(__file__).resolve().parents[1] / "answers")
Product = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,40}$")]
# Fillers only: «где», «куда», «как» stay, they are what keeps «где домашка» apart from «я сделал домашку».
STOP_WORDS = frozenset("а и в на я мне не у вы для к по это же ли бы то".split())
ENDINGS = "аеиоуыэюяьй"

LIST_ANSWERS_DESCRIPTION = (
    "Все готовые ответы на частые вопросы клиентов и лидов (папка answers): id, product, questions "
    "(как спрашивают), text (голос владельца, отправлять дословно), images (абсолютные пути к скринам на этой машине), "
    "date, source_msg. Читает только файлы репозитория, ничего не отправляет."
)
FIND_ANSWER_DESCRIPTION = (
    "Готовый ответ со скринами на частый вопрос: передай вопрос человека как есть в query. Совпадение – по словам "
    "из questions, поэтому перед отправкой проверь, что ответ подходит к вопросу. Пусто – посмотри list_answers, "
    "ответ не выдумывай. Ответ: answers [{id, product, questions, text, images, date, source_msg}], лучшие первыми. "
    "Отправка – отдельно: reserve_contact, затем chip (см. mcp/answers/README.md)."
)


@dataclass(frozen=True)
class Answer:
    """One library entry; `images` are absolute paths."""

    id: str
    product: str
    questions: list[str]
    text: str
    images: list[str]
    date: str
    source_msg: list[int]


def _real_date(value: str) -> str:
    """Refuse a date that is not in the calendar."""
    datetime.date.fromisoformat(value)
    return value


NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]


class _Frontmatter(BaseModel):
    """The frontmatter of one entry; strict: a JSON value of another type is refused, not converted."""

    model_config = ConfigDict(strict=True)

    id: NonBlank
    product: Product
    questions: Annotated[list[NonBlank], Field(min_length=1)]
    images: Annotated[list[NonBlank], Field(min_length=1)]
    date: Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_real_date)]
    source_msg: Annotated[list[int], Field(min_length=1)]


def _inside(folder: Path, path: Path) -> Path:
    """The real path of a file of the folder; a symlink that leads out of it is refused."""
    if not path.is_file():
        raise ValueError(f"no file {path.name} in the folder")
    real = path.resolve()
    if not real.is_relative_to(folder.resolve()):
        raise ValueError(f"{path.name} points outside the folder")
    return real


def _parse(path: Path) -> Answer:
    """Read one entry; any defect is a ValueError naming it."""
    parts = _inside(path.parent, path).read_text(encoding="utf-8").split("---\n", 2)
    if len(parts) != 3 or parts[0]:
        raise ValueError("no frontmatter")
    meta: dict[str, Any] = {}
    for line in parts[1].splitlines():
        key, _, value = line.partition(":")
        meta[key.strip()] = json.loads(value)
    try:
        head = _Frontmatter.model_validate(meta)
    except ValidationError as exc:
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
        raise ValueError(f"missing or invalid fields: {fields}") from exc
    if head.id != path.stem:
        raise ValueError("id differs from the file name")
    images = []
    for name in head.images:
        if Path(name).name != name:
            raise ValueError(f"no image {name} in the folder")
        images.append(str(_inside(path.parent, path.parent / name)))
    text = parts[2].strip()
    if not text:
        raise ValueError("empty answer text")
    return Answer(**{**head.model_dump(), "images": images, "text": text})


def load_answers(folder: Path, product: Product | None = None) -> list[Answer]:
    """All entries of the folder; a broken one fails the call, so it never silently drops out."""
    if not folder.is_dir():
        raise CrmError("ANSWERS_BROKEN", f"no answers folder: {folder}")
    answers = []
    for path in sorted(folder.glob("*.md")):
        if path.name == "README.md":
            continue
        try:
            answers.append(_parse(path))
        except (OSError, TypeError, ValueError) as exc:
            raise CrmError("ANSWERS_BROKEN", f"{path.name}: {exc}") from exc
    return [a for a in answers if product is None or a.product == product]


def _stems(text: str) -> set[str]:
    """Significant words cut to a crude stem: «домашку», «домашнее» -> «домаш»."""
    words = re.findall(r"\w+", text.lower().replace("ё", "е"))
    return {(word.rstrip(ENDINGS) or word)[:5] for word in words if word not in STOP_WORDS}


def list_answers(folder: Path, product: Product | None = None) -> dict[str, Any]:
    """Payload of the list_answers tool."""
    return {"answers": [asdict(a) for a in load_answers(folder, product)]}


def find_answer(folder: Path, query: str, product: Product | None = None) -> dict[str, Any]:
    """Payload of find_answer: entries with a question pattern whose every word is in the query."""
    asked = _stems(query)
    if not asked:
        raise CrmError("VALIDATION_ERROR", "query: no words to search for")
    scored: list[tuple[int, Answer]] = []
    for answer in load_answers(folder, product):
        score = max((len(s) for s in map(_stems, answer.questions) if s and s <= asked), default=0)
        if score:
            scored.append((score, answer))
    scored.sort(key=lambda pair: -pair[0])
    out: dict[str, Any] = {"answers": [asdict(a) for _, a in scored]}
    if not scored:
        out["hint"] = "готового ответа по этим словам нет: посмотри list_answers, ответ не выдумывай"
    return out
