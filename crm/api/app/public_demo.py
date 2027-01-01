"""The public read-only demo (``CRM_PUBLIC_DEMO``, off by default; ``crm/public-demo``).

Anybody may open the screen without a password and read the API with one published key.
So the API builds that setup itself and refuses everything around it:

  * one key, ``CRM_PUBLIC_DEMO_KEY``, with ``crm:read`` only; no other key and no password;
  * it starts only when the database holds the demo seed and nothing else (``fingerprint``);
  * its database connections are read-only and the people linker is off;
  * the page for agents (``/agent/``, ``/agent.md``, ``/llms.txt``) and security headers.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import re
from pathlib import Path

import psycopg
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg import sql
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings

log = logging.getLogger(__name__)
KEY_NAME = "public-demo"
# The prefix says what the key is for: a key of a real CRM is never accepted here by a slip.
KEY_RE = re.compile(r"crmkey_public_[A-Za-z0-9_-]{20,64}")
URL_RE = re.compile(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?")
# ``fingerprint`` of db/install.sh --demo. tests/test_public_demo.py compares it with a fresh
# install and prints the new value: change it together with the seed or the schema.
SEED_FINGERPRINT = "c72a0d425a5b927ec60a23b7230a0012d76d6586b3369651c4b95b4f8904b4ad"
# No table of the seed has more rows than this: a bigger one is not read to the end.
MAX_ROWS = 200
# What differs between two installs of the same seed: uuids, moments, random 32-hex tokens.
_VOLATILE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([+-][0-9]{2}(:[0-9]{2})?|Z)?)?"
    r"|[0-9a-f]{32}")
HEADERS = ((b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
           (b"referrer-policy", b"no-referrer"),
           (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"))


def prepare(conf: Settings) -> None:
    """Refuse a setup that is not a demo, then set the one key of the demo.

    Args:
        conf: the settings of the application; changed in place.

    Raises:
        RuntimeError: names the settings that are wrong, never their values.
    """
    wrong = [what for bad, what in (
        (not KEY_RE.fullmatch(conf.public_demo_key),
         "CRM_PUBLIC_DEMO_KEY must be crmkey_public_ and 20-64 letters, digits, _ or -"),
        (not URL_RE.fullmatch(conf.public_demo_url),
         "CRM_PUBLIC_DEMO_URL must be the public address like https://host, no slash at the end"),
        (not (Path(conf.public_demo_dir) / "agent.md").is_file() or not conf.public_demo_dir,
         "CRM_PUBLIC_DEMO_DIR must be the folder crm/public-demo/site"),
        (not conf.ui_dir, "CRM_UI_DIR must be the folder crm/ui"),
        (bool(conf.crm_keys or conf.ui_key or conf.ui_password),
         "CRM_KEYS, CRM_UI_KEY and CRM_UI_PASSWORD must be empty"),
        (bool(conf.postgrest_url), "CRM_POSTGREST_URL must be empty"),
    ) if bad]
    if wrong:
        raise RuntimeError("CRM_PUBLIC_DEMO refused: " + "; ".join(wrong))
    digest = hashlib.sha256(conf.public_demo_key.encode()).hexdigest()
    conf.crm_keys = f"{KEY_NAME}:{digest}:crm:read"
    conf.ui_key = conf.public_demo_key
    conf.crm_linker_enabled = conf.crm_linker_gc_enabled = False
    conf.crm_payment_links = False


def fingerprint(dsn: str) -> str:
    """The content of every table of ``public`` as one digest; "" when a table is too big.

    Ids, moments and random tokens are left out, so two installs of one seed are equal and
    an added, removed or edited row, key or table is not.
    """
    digest = hashlib.sha256()
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        conn.execute("set time zone 'UTC'")
        tables = [row[0] for row in conn.execute(
            "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace"
            " where n.nspname = 'public' and c.relkind in ('r', 'p', 'm', 'f')"
            ' order by c.relname collate "C"')]
        for table in tables:
            query = sql.SQL("select (to_jsonb(t) - 'id')::text from public.{} t limit %s").format(
                sql.Identifier(table))
            rows = conn.execute(query, (MAX_ROWS + 1,)).fetchall()
            if len(rows) > MAX_ROWS:
                return ""
            found = sorted(_VOLATILE.sub("?", row[0]) for row in rows)
            digest.update(json.dumps([table, found]).encode())
    return digest.hexdigest()


def require_demo_data(dsn: str) -> None:
    """Stop the start unless the database is the demo seed and nothing else.

    Raises:
        RuntimeError: the database holds something else.
    """
    if fingerprint(dsn) != SEED_FINGERPRINT:
        raise RuntimeError("CRM_PUBLIC_DEMO refused: the database is not the demo seed "
                           "(db/install.sh --demo into an empty database). A real CRM is "
                           "never shown in public.")
    log.warning("PUBLIC DEMO: the screen and the read-only key are open to anybody")


class SecurityHeaders:
    """nosniff, no framing and a closed content policy on every answer that sets none."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers += [(name, value) for name, value in HEADERS if name not in present]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


def _inline(text: str) -> str:
    """Code, bold and links of one line of markdown, everything else escaped."""
    parts = re.split(r"(`[^`]*`)", text)
    for n, part in enumerate(parts):
        if part.startswith("`") and part.endswith("`") and len(part) > 1:
            parts[n] = f"<code>{html.escape(part[1:-1])}</code>"
            continue
        part = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(part))
        parts[n] = re.sub(r"\[([^\]]+)\]\(((?:https?://|/)[^)\s]*)\)", r'<a href="\2">\1</a>', part)
    return "".join(parts)


def _table(lines: list[str]) -> str:
    """A pipe table; each cell repeats its column name for the narrow layout."""
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in lines]
    head = rows[0]
    body = "".join(
        "<tr>" + "".join(f'<td data-label="{html.escape(head[n])}">{_inline(cell)}</td>'
                         for n, cell in enumerate(row)) + "</tr>" for row in rows[2:])
    return ("<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head)
            + f"</tr></thead><tbody>{body}</tbody></table>")


def render(markdown: str) -> str:
    """The subset of markdown that ``site/agent.md`` is written in, as HTML."""
    out: list[str] = []
    lines = markdown.split("\n")
    n = 0
    while n < len(lines):
        line = lines[n]
        if line.startswith("```"):
            end = lines.index("```", n + 1)
            code = html.escape("\n".join(lines[n + 1:end]))
            wrap = ' class="wrap"' if line == "```text" else ""
            out.append('<div class="code"><button type="button">Копировать</button>'
                       f"<pre{wrap}><code>{code}</code></pre></div>")
            n = end + 1
        elif heading := re.match(r"(#{1,3}) (.+)", line):
            level = len(heading[1])
            out.append(f"<h{level}>{_inline(heading[2])}</h{level}>")
            n += 1
        elif line.startswith("|"):
            end = n
            while end < len(lines) and lines[end].startswith("|"):
                end += 1
            out.append(_table(lines[n:end]))
            n = end
        elif item := re.match(r"(- |\d+\. )", line):
            tag, marker = ("ul", r"- ") if item[1] == "- " else ("ol", r"\d+\. ")
            items = []
            while n < len(lines) and (found := re.match(marker + r"(.*)", lines[n])):
                items.append(f"<li>{_inline(found[1])}</li>")
                n += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif line.strip():
            out.append(f"<p>{_inline(line)}</p>")
            n += 1
        else:
            n += 1
    return "\n".join(out)


def install(app: FastAPI, conf: Settings) -> None:
    """The page for agents in its three forms and the security headers."""
    folder = Path(conf.public_demo_dir)
    markdown = (folder / "agent.md").read_text(encoding="utf-8")
    markdown = markdown.replace("__CRM_URL__", conf.public_demo_url)
    markdown = markdown.replace("__CRM_KEY__", conf.public_demo_key)
    page = (folder / "page.html").read_text(encoding="utf-8").replace("<!--body-->",
                                                                     render(markdown))
    script = re.search(r"<script>(.*?)</script>", page, re.S)
    allowed = base64.b64encode(hashlib.sha256(script[1].encode()).digest()).decode() if script else ""
    policy = (f"default-src 'none'; script-src 'sha256-{allowed}'; style-src 'unsafe-inline'; "
              "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    methods = ["GET", "HEAD"]
    cached = {"Cache-Control": "no-cache"}

    @app.api_route("/agent/", methods=methods, include_in_schema=False)
    async def agent_page() -> Response:
        """The page for a person."""
        return HTMLResponse(page, headers={**cached, "Content-Security-Policy": policy})

    @app.api_route("/agent", methods=methods, include_in_schema=False)
    async def agent_slash() -> Response:
        """The address without the slash."""
        return RedirectResponse("/agent/")

    @app.api_route("/agent.md", methods=methods, include_in_schema=False)
    async def agent_markdown() -> Response:
        """The same for an agent."""
        return Response(markdown, headers=cached, media_type="text/markdown; charset=utf-8")

    @app.api_route("/llms.txt", methods=methods, include_in_schema=False)
    async def llms() -> Response:
        """The same under the name agents look for."""
        return Response(markdown, headers=cached, media_type="text/plain; charset=utf-8")

    app.add_middleware(SecurityHeaders)
