#!/usr/bin/env python3
"""Does a project follow the standard: are the files there, short, true and free of keys.

    python3 check_standard.py [PROJECT] [--code CHECKOUT]

One file without dependencies, so a project may take a copy. It reads and never runs the commands it finds.
Exit code: 0 – follows, 1 – does not. What each rule is for: README.md beside the original of this file.
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

VERSION = "1"
SKILL = ".claude/skills/verify/SKILL.md"
# Bytes, not letters: a Russian letter takes two.
LIMITS = {
    "CLAUDE.md": 3 * 1024,
    "docs/PRODUCT.md": 8 * 1024,
    "docs/DESIGN.md": 8 * 1024,
    "docs/SECURITY.md": 8 * 1024,
    SKILL: 8 * 1024,
}
# Beginnings of the headings, so that every project answers the same questions in the same place.
HEADINGS = {
    "CLAUDE.md": ("Команды", "Карта", "Чего не видно из кода"),
    "docs/PRODUCT.md": ("Для кого", "Кто пользуется", "Решения", "Чего нет", "Спросить"),
    "docs/DESIGN.md": ("Цвет", "Телефон", "Слова", "Чего не делаем", "Спросить"),
    "docs/SECURITY.md": ("Что защищаем", "От кого", "Правила", "Перед выпуском", "Спросить"),
    SKILL: ("Как читать итог", "Чего проверка не видит"),
}
SETTINGS = re.compile(r"<!-- project-standard (\d+): interface=(yes|no) server=(yes|no)( repository=client)? -->")
DESCRIPTION_LIMIT = 1536  # Claude Code cuts a description after this many characters

SHELL = ("bash", "sh", "shell", "console", "zsh")
FENCE = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```", re.M | re.S)
SPAN = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\]\(([^)\s]+)\)")
PATH = re.compile(r"\.?[\w@*][\w@.*-]*(/[\w@.*-]+)*/?")
FILE = re.compile(
    r"\.env[\w.]*|[\w.-]+\.(md|py|js|mjs|cjs|ts|tsx|jsx|css|html|json|ya?ml|toml|sql|sh|txt|cfg|ini|go|rs|swift)"
)
LINE_NUMBER = re.compile(r":\d+(-\d+)?$")

KEYS = {
    "закрытый ключ": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "ключ Anthropic или OpenAI": r"\bsk-[A-Za-z0-9_-]{20,}",
    "ключ GitHub": r"\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})",
    "ключ AWS": r"\bAKIA[0-9A-Z]{16}\b",
    "ключ Google": r"\bAIza[0-9A-Za-z_-]{35}",
    "ключ Slack": r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    "ключ Resend": r"\bre_[A-Za-z0-9]{8,}_[A-Za-z0-9]{16,}",
    "ключ Groq": r"\bgsk_[A-Za-z0-9]{20,}",
    "токен Meta": r"\bEAA[A-Za-z0-9]{30,}",
    "ключ Supabase": r"\b(sb_secret_[A-Za-z0-9_-]{16,}|sbp_[a-f0-9]{32,})",
    "токен бота Telegram": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "токен JWT": r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}",
    "пароль в адресе": r"\b(postgres(ql)?|mysql|redis|mongodb)://[^\s:/@]+:[^\s@<>${}]{6,}@(?!localhost|127\.)",
    # A variable of an environment: SOME_SECRET=…, "SOME_KEY": "…". Without a digit it is a name in the code.
    "секрет в переменной": (
        r"(SECRET|TOKEN|PASSWORD|KEY)[A-Z0-9_]*[\"']?\s*[=:]\s*[\"']?"
        r"(?!CHANGE_ME)(?=[A-Za-z+/_-]*\d)[A-Za-z0-9+/_-]{24,}"
    ),
    # The same in code, any case of the name: only a long hexadecimal value, and not one letter repeated.
    "секрет из шестнадцатеричных знаков": (
        r"(?i)(secret|token|passw(or)?d|api_?key|private_?key)\w*[\"']?\s*[=:]\s*[\"']?"
        r"(?!(?P<one>[0-9a-f])(?P=one)+\b)[0-9a-f]{32,}\b"
    ),
}
# Only in the files of the standard: elsewhere such lines are usually ordinary code.
ASSIGNED = re.compile(r"(?i)\w*(password|passwd|secret|token|api_?key|пароль)\w*\s*[=:]\s*[\"']?[A-Za-z0-9+/_-]{16,}")
KEY_FILES = re.compile(
    r"(^|/)(\.env(\.(?!example$|sample$|template$)[\w.]+)?|id_(rsa|ed25519)|[^/]+\.(env|pem|key|p12|pfx))$"
)
ALLOWED = "not-a-secret"  # a line of a test with an invented key says so itself; elsewhere the word means nothing
TEST_FILES = re.compile(r"(^|/)(tests?|__tests__|e2e)/|\.(test|spec)\.\w+$|(^|/)test_[^/]+\.py$")
SCAN_LIMIT = 1024 * 1024

# Exceptions of this project: checked by hand, placeholders and invented keys only.
# A line is named by the hash of its whole text, so an edited or a new line is reported again.
# Prefer the word not-a-secret in the line when you edit such a file.
ACCEPTED_LINES: dict[str, set[str]] = {
    "oko-bot/.env.example": {"e4d0e707a8f80f7b"},  # the placeholder password of the example DSN
    "watchers/tests/test_watchers.py": {"11f9eff050726c63"},  # an invented DSN a test must not leak
}
# A schema of variable names with placeholders and public defaults, not an env file; its content is still scanned.
ACCEPTED_FILES: set[str] = {"watchers/config.example.env"}  # empty settings and public defaults
# In such a file a variable named after a secret stays empty, however short or invented its value:
# a commented line counts too.
SECRET_SETTING = re.compile(
    r"(?i)^[\s#]*(?:export\s+)?\w*(SECRET|TOKEN|PASS|PWD|KEY|CREDENTIAL|COOKIE|SESSION_STRING|DSN)\w*="
    r"(?!(?:\"\"|'')?(?:\s*$|\s+#))"
)


class Folder:
    """A checkout and the files git holds or would add."""

    def __init__(self, root: Path) -> None:
        """Ask git for the files once."""
        self.root = root.resolve()
        self.files = self.git("ls-files", "--cached", "--others", "--exclude-standard").stdout.split("\n")[:-1]

    def git(self, *words: str) -> subprocess.CompletedProcess[str]:
        """Run a reading command of git here."""
        command = [shutil.which("git") or "git", "-c", "core.quotepath=off", "-C", str(self.root), *words]
        # A hook runs with GIT_DIR of its own repository, and that would win over the folder.
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        return subprocess.run(command, capture_output=True, text=True, check=False, env=env)  # noqa: S603

    def has(self, path: str) -> bool:
        """Whether a path, perhaps with a star, leads somewhere or is left out of git on purpose, as `.env` is."""
        if "*" in path:
            return any(self.root.glob(path))
        place = self.root / path
        if place.exists():
            return place.is_dir() or not path.endswith("/")
        return self.git("check-ignore", "-q", path).returncode == 0

    def knows(self, name: str) -> bool:
        """Whether a file is called so, or the code itself speaks of such a name: it may be what a command writes."""
        if any(path.rsplit("/", 1)[-1] == name for path in self.files):
            return True
        return self.git("grep", "-qF", "--untracked", "-e", name, "--", ".", ":!*.md").returncode == 0


class Check:
    """Findings of one project."""

    def __init__(self, project: Path, code: Path | None = None) -> None:
        """Take the project, and the checkout it is about when the code belongs to a client."""
        self.project = Folder(project)
        self.folders = [self.project, *([Folder(code)] if code else [])]
        self.errors: list[str] = []
        self.notes: list[str] = []
        self.needed = dict(HEADINGS)

    def run(self) -> None:
        """Do everything. The order is that of the report."""
        if not self.project.files:
            self.errors.append(f"{self.project.root}: здесь нет репозитория git или он пуст")
            return
        self._settings()
        for name in self.needed:
            path = self.project.root / name
            if not path.is_file():
                self.errors.append(f"{name}: нет файла")
            elif name not in self.project.files:
                self.errors.append(f"{name}: файл не попадёт в git, проверь .gitignore")
            else:
                self._document(name, path.read_text(encoding="utf-8"))
        self._agents()
        self._keys()

    def _settings(self) -> None:
        """A comment in CLAUDE.md says what kind of a project this is."""
        found = SETTINGS.search(self._read("CLAUDE.md", self.project))
        if found is None:
            line = f"<!-- project-standard {VERSION}: interface=yes server=yes -->"
            self.errors.append(f"CLAUDE.md: нет строки о виде проекта, например {line}")
            return
        version, interface, server, client = found.groups()
        if version != VERSION:
            self.errors.append(f"CLAUDE.md: стандарт версии {version}, а проверка версии {VERSION}")
        if interface == "no" and not (self.project.root / "docs/DESIGN.md").exists():
            del self.needed["docs/DESIGN.md"]
        if server == "no":
            self.needed["docs/SECURITY.md"] = ("Что защищаем", "Перед выпуском", "Спросить")
        if client and len(self.folders) == 1:
            self.errors.append("CLAUDE.md: код у клиента (repository=client), укажи его папку: --code ПАПКА")

    def _document(self, name: str, text: str) -> None:
        """Size, headings, leftovers of the template, paths and commands."""
        size, limit = len(text.encode()), LIMITS[name]
        if size > limit:
            self.errors.append(f"{name}: {size} байт, предел {limit}. Подробности – в отдельный документ")
        prose = FENCE.sub("", text)
        titles = re.findall(r"^##? +(.+)$", prose, re.M)
        for heading in self.needed[name]:
            if not any(title.startswith(heading) for title in titles):
                self.errors.append(f"{name}: нет раздела «{heading}…»")
        if left := re.findall(r"<<[^>\n]*>>", text):
            self.errors.append(f"{name}: не заполнены места из шаблона, их {len(left)}, первое: {left[0][:60]}")
        if name == SKILL:
            self._front(text)
        for number, line in enumerate(text.split("\n"), 1):
            if ASSIGNED.search(line):
                self.errors.append(f"{name}:{number}: похоже на пароль или ключ, значение здесь не показано")
        for language, block in FENCE.findall(text):
            if language in SHELL:
                for line in re.sub(r"\\\n", " ", block).split("\n"):
                    self._command(name, line.strip().removeprefix("$ "), is_block=True)
        for target in LINK.findall(prose):
            path = target.split("#")[0]
            is_ours = path and "://" not in path and not path.startswith("mailto:")
            if is_ours and not (self.project.root / name).parent.joinpath(path).exists():
                self.errors.append(f"{name}: ссылка никуда не ведёт: {target}")
        for span in SPAN.findall(prose):
            if " " in span:
                self._command(name, span, is_block=False)
            else:
                self._path(name, span)

    def _front(self, text: str) -> None:
        """The head of a skill: without it Claude does not know when to use the skill."""
        head = re.match(r"---\n(.*?)\n---\n", text, re.S)
        if head is None:
            self.errors.append(f"{SKILL}: первая строка должна быть «---», за ней name и description")
            return
        fields = dict(re.findall(r"^([\w-]+): *(.*)$", head[1], re.M))
        if fields.get("name") != "verify":
            self.errors.append(f"{SKILL}: name должно быть verify, как папка")
        about = fields.get("description", "")
        if about.strip(">|- ") == "":
            self.errors.append(f"{SKILL}: description – одна строка: что делает и когда звать")
        if len(about) > DESCRIPTION_LIMIT or "<" in about:
            self.errors.append(f"{SKILL}: description длиннее {DESCRIPTION_LIMIT} знаков или с угловыми скобками")

    def _path(self, name: str, word: str) -> None:
        """A word that looks like a path must lead to a file; an address of a page starts with a slash."""
        word = LINE_NUMBER.sub("", word).removeprefix("./")
        if not PATH.fullmatch(word):
            return
        if "/" in word.rstrip("/"):
            is_alive = any(folder.has(word) for folder in self.folders)
        elif word.endswith("/") or FILE.fullmatch(word):
            is_alive = any(folder.has(word) or folder.knows(word.rstrip("/")) for folder in self.folders)
        else:
            return
        if not is_alive:
            self.errors.append(f"{name}: нет такого пути: {word}")

    def _command(self, name: str, line: str, *, is_block: bool) -> None:
        """Every part of a line of shell: the program is there, and so are the files it is given."""
        lexer = shlex.shlex(line, posix=True, punctuation_chars="|&;")
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:
            if is_block:
                self.errors.append(f"{name}: команда не читается: {line[:60]}")
            return
        part: list[str] = []
        for word in [*words, ";"]:
            if word != "--" and word.strip("|&;"):
                part.append(word)
                continue
            while part and re.match(r"\w+=", part[0]):
                part.pop(0)
            if part:
                self._program(name, part, is_block=is_block)
            part = []

    def _program(self, name: str, words: list[str], *, is_block: bool) -> None:
        """One program with its arguments."""
        program, rest = words[0].removeprefix("./"), words[1:]
        if program in ("uv", "poetry") and rest[:1] == ["run"] and len(rest) > 1:
            self._program(name, rest[1:], is_block=is_block)
            return
        for word in words:
            self._path(name, word)
        if "/" in program and PATH.fullmatch(program):
            found = [folder.root / program for folder in self.folders if (folder.root / program).is_file()]
            if found and not found[0].stat().st_mode & 0o111:
                self.errors.append(f"{name}: файл не запускается, нужен chmod +x: {program}")
        elif program in ("npm", "pnpm", "yarn", "bun"):
            script = rest[1] if rest[:1] == ["run"] and len(rest) > 1 else rest[0] if rest else ""
            is_named = rest[:1] == ["run"] or script in ("test", "start")
            if is_named and script not in self._scripts():
                self.errors.append(f"{name}: в package.json нет команды {script}")
        elif program == "make" and rest and "=" not in rest[0] and not rest[0].startswith("-"):
            if not re.search(rf"^{re.escape(rest[0])}\s*:", self._read("Makefile"), re.M):
                self.errors.append(f"{name}: в Makefile нет цели {rest[0]}")
        elif re.fullmatch(r"python[\d.]*", program) and rest[:1] == ["-m"] and len(rest) > 1:
            module = rest[1].replace(".", "/")
            # A module of the project, not of Python or a library: its first folder stands here.
            is_ours = any((folder.root / module.split("/")[0]).is_dir() for folder in self.folders)
            if is_ours and not any(folder.has(f"{module}.py") or folder.has(f"{module}/") for folder in self.folders):
                self.errors.append(f"{name}: нет модуля {rest[1]}")
        elif is_block and re.fullmatch(r"[\w.-]+", program) and shutil.which(program) is None:
            self.notes.append(f"{name}: на этом компьютере нет программы {program}, команда не проверена")

    def _read(self, path: str, only: Folder | None = None) -> str:
        """A file of the code, or nothing."""
        places = [folder.root / path for folder in ([only] if only else reversed(self.folders))]
        return next((place.read_text(encoding="utf-8") for place in places if place.is_file()), "")

    def _scripts(self) -> set[str]:
        """Commands of package.json."""
        try:
            return set(json.loads(self._read("package.json") or "{}").get("scripts", {}))
        except ValueError:
            return set()

    def _agents(self) -> None:
        """Codex reads AGENTS.md. A copy gets old, so it must be the same file or the same text."""
        ours, theirs = self.project.root / "CLAUDE.md", self.project.root / "AGENTS.md"
        if not theirs.exists():
            self.errors.append("AGENTS.md: нет файла, сделай ссылку: ln -s CLAUDE.md AGENTS.md")
        elif ours.is_file() and ours.read_bytes() != theirs.read_bytes():
            self.errors.append("AGENTS.md: текст не тот, что в CLAUDE.md, замени файл ссылкой")
        elif not theirs.is_symlink():
            self.notes.append("AGENTS.md: это копия, а не ссылка, она скоро устареет")

    def _keys(self) -> None:
        """Keys in any file that git holds or would add. The value is never shown."""
        patterns = {title: re.compile(pattern) for title, pattern in KEYS.items()}
        for name in self.project.files:
            path = self.project.root / name
            if KEY_FILES.search(name) and name not in ACCEPTED_FILES:
                self.errors.append(f"{name}: файл с ключами не должен лежать в репозитории")
                continue
            if path.is_symlink() or not path.is_file():
                continue
            data = path.read_bytes()
            if b"\0" in data:  # a picture or an archive
                continue
            if len(data) > SCAN_LIMIT:
                self.errors.append(f"{name}: текст больше {SCAN_LIMIT} байт, ключи в нём не искали")
                continue
            is_test = TEST_FILES.search(name) is not None
            text = data.decode("utf-8", "replace")
            if name in ACCEPTED_FILES:
                self.errors += [f"{name}:{number}: у переменной с секретом значение должно быть пустым, "
                                "здесь оно не показано"
                                for number, line in enumerate(text.split("\n"), 1) if SECRET_SETTING.match(line)]
            # Most files hold nothing at all, so the lines are read only where a pattern is found.
            found = {title: pattern for title, pattern in patterns.items() if pattern.search(text)}
            for number, line in enumerate(text.split("\n") if found else (), 1):
                for title, pattern in found.items():
                    if not pattern.search(line) or (is_test and ALLOWED in line):
                        continue
                    digest = hashlib.sha256(line.encode()).hexdigest()[:16]
                    if digest not in ACCEPTED_LINES.get(name, ()):
                        self.errors.append(f"{name}:{number}: {title}, значение здесь не показано")


def main() -> int:
    """Check a project and print what is wrong."""
    parser = argparse.ArgumentParser(description="Проверка проекта по стандарту: файлы, размеры, пути, команды, ключи")
    parser.add_argument("project", nargs="?", type=Path, default=Path(), help="папка проекта, по умолчанию текущая")
    parser.add_argument("--code", type=Path, help="копия чужого репозитория, если файлы стандарта лежат отдельно")
    given = parser.parse_args()
    for folder in filter(None, (given.project, given.code)):
        if not folder.is_dir():
            parser.error(f"нет папки {folder}")
    check = Check(given.project, given.code)
    check.run()
    errors = list(dict.fromkeys(check.errors))
    for line in dict.fromkeys(check.notes):
        print(f"заметка  {line}")
    for line in errors:
        print(f"ошибка   {line}")
    print(f"Стандарт не соблюдён, ошибок: {len(errors)}" if errors else "Стандарт соблюдён")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
