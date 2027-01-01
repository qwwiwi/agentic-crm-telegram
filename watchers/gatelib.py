"""Helpers shared by the chat watcher gates (Python 3.9+, standard library only).

Everything that comes from Telegram (names, titles, texts) is data: it is cleaned,
quoted and printed, never evaluated or passed to a shell.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import List, Optional, Set, Tuple

# Invisible filler that people use for a "blank" Telegram name.
BLANK_CHARS = "\ufe0e\ufe0f\u200b\u200c\u200d\u2060\u3164\u115f\u1160\uffa0"
ACK_MAX_CHARS = 60
# The longest line of one chat with its place in the WAKE line, in bytes.
ITEM_MAX_BYTES = 1300
# A closing acknowledgement consists of these words only ...
CLOSING_WORDS = frozenset(
    "спасибо спасибочки спс благодарю благодарим большое огромное за ответ ответы помощь информацию инфу "
    "вам тебе понял поняла понятно ясно ок окей хорошо отлично супер принято класс круто договорились жду "
    "да ага ну и а теперь все всё хорошего отличного дня вечера "
    "ok okay thanks thank you thx got it great cool".split()
)
# ... and has at least one of these (a bare «да» may be an answer that needs a reaction).
ACK_ANCHORS = frozenset(
    "спасибо спасибочки спс благодарю благодарим понял поняла понятно ясно ок окей хорошо отлично супер "
    "принято договорились ok okay thanks thank thx".split()
)
# Thumbs up, folded hands, ok hand, fire, heart.
ACK_EMOJI = frozenset("\U0001F44D\U0001F64F\U0001F44C\U0001F525\u2764")
EMOJI_MODIFIERS_RE = re.compile("[\ufe0e\ufe0f\u200d\U0001F3FB-\U0001F3FF]")
AUTOREPLY_RE = re.compile(
    r"^\W*(?:(?:это )?автоответ|(?:сейчас )?(?:у меня )?нерабочее время|i(?:['’]m| am) away\b|отвечу позже\W*$)", re.I)
# Phrases event-wake.sh reads as an open dialog. Somebody's message left on the screen must
# not look like one, so their spaces become non-breaking ones.
DIALOG_PHRASES_RE = re.compile(
    r"do you want|would you like|yes, and|no, and tell|1\. yes|approve this|permission to|select an option", re.I)


class ConfigError(Exception):
    """A required setting is missing or malformed."""


def env_required(name: str) -> str:
    """Return a non-empty environment variable or raise ConfigError."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set (see config.example.env)")
    return value


def env_int(name: str, default: int) -> int:
    """Return a non-negative integer setting."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isdigit():
        raise ConfigError(f"{name} must be a non-negative integer")
    return int(raw)


def env_ids(name: str) -> Set[int]:
    """Parse a comma or space separated list of Telegram ids."""
    ids: Set[int] = set()
    for item in re.split(r"[,\s]+", os.environ.get(name, "").strip()):
        if not item:
            continue
        if not re.fullmatch(r"-?\d+", item):
            raise ConfigError(f"{name} must contain numeric ids only")
        ids.add(int(item))
    return ids


def now() -> float:
    """Current epoch time; GATE_NOW overrides it in tests."""
    return float(os.environ.get("GATE_NOW") or time.time())


def dry_run() -> bool:
    """DRY_RUN=1: report only, write no state."""
    return os.environ.get("DRY_RUN") == "1"


def in_active_hours(name: str, ts: float) -> bool:
    """Check the «from-to» hour window in the setting `name` (empty means always)."""
    spec = os.environ.get(name, "").strip() or "0-24"
    match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", spec)
    if not match:
        raise ConfigError(f"{name} must look like 9-21")
    start, end = int(match.group(1)), int(match.group(2))
    zone = os.environ.get("WATCH_TZ", "").strip()
    if zone:
        os.environ["TZ"] = zone
        time.tzset()
    hour = time.localtime(ts).tm_hour
    return start <= hour < end if start <= end else hour >= start or hour < end


def clean(text: object, limit: int) -> str:
    """Flatten to one line, drop control and invisible characters, cut to `limit`."""
    safe = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in str(text))
    flat = " ".join(safe.strip(BLANK_CHARS + " ").split())[:limit].replace("\u276f", ">")
    return DIALOG_PHRASES_RE.sub(lambda m: m.group(0).replace(" ", "\u00a0"), flat)


def quoted(text: str) -> str:
    """Show untrusted text as one quoted literal."""
    return json.dumps(text, ensure_ascii=False)


def is_ack(text: str) -> bool:
    """True for a short «thanks / ok» that asks nothing."""
    text = text.strip()
    if not text or len(text) > ACK_MAX_CHARS or "?" in text:
        return False
    words = re.findall(r"[^\W_]+", text.lower())
    if words:
        rest = re.sub(r"[^\W_]+|[\s.,!:;()\-–—]+", "", EMOJI_MODIFIERS_RE.sub("", text))
        return (all(w in CLOSING_WORDS for w in words) and any(w in ACK_ANCHORS for w in words)
                and all(ch in ACK_EMOJI for ch in rest))
    symbols = "".join(EMOJI_MODIFIERS_RE.sub("", text).split())
    return bool(symbols) and all(ch in ACK_EMOJI for ch in symbols)


def tail_is_closing(texts: List[str]) -> bool:
    """True when the unanswered messages need no reply: only acks, or an auto-reply."""
    if not texts:
        return False
    if AUTOREPLY_RE.search(texts[-1]):
        return not any("?" in t for t in texts)
    return all(is_ack(t) for t in texts)


def load_exclude(path: Path) -> Set[int]:
    """Read chat ids, one per line, «#» starts a comment. A missing file excludes nothing."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    items = (line.split("#")[0].strip() for line in lines)
    return {int(item) for item in items if re.fullmatch(r"-?\d+", item)}


def exclude_path(env_name: str, default_name: str) -> Path:
    """Exclude file: the setting `env_name`, else a file next to the scripts."""
    custom = os.environ.get(env_name, "").strip()
    return Path(custom) if custom else Path(__file__).resolve().parent / default_name


def report_id(items: List[str]) -> str:
    """A short stable name of a report. An item is what was reported and when it was delivered before:
    the same items that were not committed give the same id, a later reminder gets another one."""
    return hashlib.sha256("\n".join(sorted(items)).encode("utf-8")).hexdigest()[:12]


class Room:
    """What is left of REPORT_MAX while a report is being formed.

    Counted in bytes, which are never fewer than characters, whatever the locale of event-wake.sh.
    """

    def __init__(self, *fixed: str) -> None:
        self.left = env_int("REPORT_MAX", 6000) - self._size(fixed)
        if self.left < ITEM_MAX_BYTES:
            raise ConfigError("REPORT_MAX is too small, one chat may not fit: set 2000 or more")

    @staticmethod
    def _size(parts: Tuple[str, ...]) -> int:
        return sum(len(part.encode("utf-8")) + 2 for part in parts)  # a line end or ", "

    def take(self, *parts: str) -> bool:
        """Keep place for these texts; False when they do not fit."""
        size = self._size(parts)
        if size > self.left:
            return False
        self.left -= size
        return True


def load_json(path: Path) -> dict:
    """Read a state file; missing or broken means empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_json(path: Path, data: dict) -> None:
    """Atomically write a private state file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def as_int(value: object) -> Optional[int]:
    """An int that is not a bool, else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class State:
    """Two-phase state: a wake is remembered only after it was really delivered.

    Quiet run: saved at once. Wake: written to `.pending` with the id of its report, moved
    into place by `--commit <id>`, so a wake that could not be injected is repeated on the next run.
    """

    def __init__(self, name: str) -> None:
        directory = Path(env_required("WATCHERS_STATE_DIR"))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / f"{name}.state.json"
        self.pending = directory / f"{name}.state.json.pending"

    def load(self) -> dict:
        """Last committed state."""
        return load_json(self.path)

    def save(self, data: dict, report: str = "") -> None:
        """Store the result of a run; `report` is the id of a wake (nothing in a dry run)."""
        if dry_run():
            return
        if report:
            save_json(self.pending, dict(data, report=report))
            return
        save_json(self.path, data)
        if self.pending.exists():
            self.pending.unlink()

    def commit(self, report: str = "") -> bool:
        """Make the pending state current. With an id: of that report only, False when it is another one."""
        if dry_run():
            return True
        if self.pending.exists() and report in ("", load_json(self.pending).get("report")):
            self.pending.replace(self.path)
            return True
        return report in ("", self.load().get("report"))

    def files(self) -> List[Path]:
        """Committed state and, if present, the pending one."""
        return [self.path] + ([self.pending] if self.pending.exists() else [])

    def dismiss(self, chat_id: str, message_id: int) -> None:
        """Record «stay silent up to this message» (nothing in a dry run)."""
        if dry_run():
            return
        for path in self.files():
            data = load_json(path)
            dismissed = data.get("dismissed") if isinstance(data.get("dismissed"), dict) else {}
            dismissed[chat_id] = message_id
            data["dismissed"] = dismissed
            save_json(path, data)
