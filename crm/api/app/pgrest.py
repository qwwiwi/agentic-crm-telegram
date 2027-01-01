"""An in-process PostgREST subset over a plain PostgreSQL.

``app.db`` speaks the PostgREST dialect, because the code was written against it. So
that it runs on a bare PostgreSQL, this module answers
exactly the requests ``app.db`` makes, as an ``httpx`` transport – no extra server:

  * GET    /rest/v1/<table>   select, order, limit, offset, the filters eq neq lt lte
           gt gte in is like ilike not and the logic trees or=(…) / and=(…)
  * POST   /rest/v1/<table>   one row or many; ``on_conflict`` with
           ``resolution=ignore-duplicates``
  * PATCH  /rest/v1/<table>   by filters (a compare-and-set returns what it wrote)
  * POST   /rest/v1/rpc/<fn>  named arguments

It is NOT a general PostgREST: no embedded resources, no roles, no DELETE. One request
is one transaction. Errors carry the SQLSTATE in ``code``, as PostgREST's do.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import parse_qsl

import httpx
import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool, PoolTimeout

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_RESERVED = frozenset({"select", "order", "limit", "offset", "on_conflict", "columns"})
_COMPARE = {"eq": "=", "neq": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
_STATUS = {"23505": 409, "23503": 409, "42501": 403, "42P01": 404, "42883": 404}
# A runaway query never holds a connection longer than this.
_STATEMENT_TIMEOUT_MS = 60_000
_POOL_WAIT_S = 15.0
# The public demo (read_only) is open to anybody: a query and the wait for a connection are short.
_DEMO_STATEMENT_TIMEOUT_MS = 5_000
_DEMO_POOL_WAIT_S = 2.0

_T = TypeVar("_T")


class BadRequest(ValueError):
    """The request is outside the supported subset."""


@dataclass(frozen=True)
class _Function:
    """The arguments of one SQL function: name → type, and whether it returns a set."""

    args: dict[str, str]
    returns_set: bool


def _ident(name: str) -> sql.Identifier:
    if not _IDENT.match(name):
        raise BadRequest("bad identifier")
    return sql.Identifier(name)


def _split_top(body: str) -> list[str]:
    """Split on the top-level commas (not inside parentheses or double quotes)."""
    out, depth, quoted, cur = [], 0, False, ""
    for ch in body:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quoted:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [*out, cur] if cur.strip() else out


def _unquote(value: str) -> str:
    value = value.strip()
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def _filter(col: str, expr: str) -> sql.Composable:
    """``col=op.value`` → a condition; the value is always a quoted literal."""
    op, _, arg = expr.partition(".")
    if op == "not":
        return sql.SQL("not ({})").format(_filter(col, arg))
    name = _ident(col)
    if op == "is":
        if arg not in ("null", "true", "false"):
            raise BadRequest("bad is-filter")
        return sql.SQL("{} is " + arg).format(name)
    if op == "in":
        items = [_unquote(i) for i in _split_top(arg.strip()[1:-1]) if i.strip()]
        if not items:
            return sql.SQL("false")
        return sql.SQL("{} in ({})").format(name, sql.SQL(", ").join(map(sql.Literal, items)))
    if op in ("like", "ilike"):
        return sql.SQL("{} " + op + " {}").format(name, sql.Literal(arg.replace("*", "%")))
    if op not in _COMPARE:
        raise BadRequest("unsupported filter")
    return sql.SQL("{} " + _COMPARE[op] + " {}").format(name, sql.Literal(arg))


def _logic(op: str, group: str) -> sql.Composable:
    """A logic tree ``(a.is.true,and(b.gte.x,b.lt.y))`` joined by ``op``."""
    group = group.strip()
    if not (group.startswith("(") and group.endswith(")")):
        raise BadRequest("bad logic tree")
    terms: list[sql.Composable] = []
    for raw in _split_top(group[1:-1]):
        term = raw.strip()
        nested = next((s for s in ("and", "or") if term.startswith(f"{s}(")), None)
        if nested:
            terms.append(_logic(nested, term[len(nested):]))
            continue
        col, _, expr = term.partition(".")
        fop, _, arg = expr.partition(".")
        terms.append(_filter(col, f"{fop}.{_unquote(arg)}"))
    if not terms:
        raise BadRequest("empty logic tree")
    return sql.SQL("({})").format(sql.SQL(f" {op} ").join(terms))


def _order(value: str) -> sql.Composable:
    keys = []
    for item in value.split(","):
        col, *mods = item.strip().split(".")
        if set(mods) - {"asc", "desc", "nullsfirst", "nullslast"}:
            raise BadRequest("bad order")
        tail = " desc" if "desc" in mods else " asc"
        tail += (" nulls first" if "nullsfirst" in mods
                 else " nulls last" if "nullslast" in mods else "")
        keys.append(sql.SQL("{}" + tail).format(_ident(col)))
    return sql.SQL(" order by ") + sql.SQL(", ").join(keys)


def _array(value: list[Any]) -> str:
    """A JSON array as a PostgreSQL array literal."""
    def item(x: Any) -> str:
        if x is None:
            return "null"
        text = str(x).lower() if isinstance(x, bool) else str(x)
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return "{" + ",".join(item(x) for x in value) + "}"


def _argument(value: Any, kind: str) -> sql.Composable:
    """One RPC argument by its declared type (json, an array or a scalar)."""
    if value is None:
        return sql.SQL("null")
    if kind in ("json", "jsonb"):
        return sql.SQL("{}::" + kind).format(sql.Literal(json.dumps(value)))
    if kind.endswith("[]") and isinstance(value, list):
        return sql.Literal(_array(value))
    if isinstance(value, bool):
        return sql.Literal(str(value).lower())
    if isinstance(value, (dict, list)):
        return sql.Literal(json.dumps(value))
    return sql.Literal(str(value))


def session_options(*, read_only: bool) -> str:
    """The settings of a connection of the pool; ``read_only`` is the public demo. They win over
    the settings of the address, the role and the database."""
    if not read_only:
        return f"-c timezone=UTC -c statement_timeout={_STATEMENT_TIMEOUT_MS}"
    return (f"-c timezone=UTC -c statement_timeout={_DEMO_STATEMENT_TIMEOUT_MS}"
            " -c default_transaction_read_only=on -c search_path=pg_catalog,public,pg_temp")


class PgRest:
    """The request handler over a connection pool (blocking: called from threads)."""

    def __init__(self, dsn: str, *, size: int = 10, read_only: bool = False,
                 check: Callable[[psycopg.Connection], None] | None = None) -> None:
        # ``check`` sees every new connection first; when it raises, nobody gets that connection.
        self._pool = ConnectionPool(
            dsn, min_size=1, max_size=size, open=False, configure=check,
            timeout=_DEMO_POOL_WAIT_S if read_only else _POOL_WAIT_S,
            kwargs={"options": session_options(read_only=read_only)})
        self._lock = threading.Lock()
        self._opened = False
        self._functions: dict[str, list[_Function]] = {}

    def close(self) -> None:
        """Close every connection; the handler cannot be used afterwards."""
        self._pool.close()

    def _open(self) -> None:
        with self._lock:
            if not self._opened:
                self._pool.open()
                self._opened = True

    def on_connection(self, work: Callable[[psycopg.Connection], _T]) -> _T:
        """``work`` on a connection of the pool. Raises what it raises and ``PoolTimeout``."""
        self._open()
        with self._pool.connection() as conn:
            return work(conn)

    def _run(self, query: sql.Composable) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute(query).fetchone()
        return row[0] if row else None

    def _function(self, name: str, given: set[str]) -> _Function | None:
        """The overload of ``name`` that takes the ``given`` arguments."""
        if name not in self._functions:
            with self._pool.connection() as conn:
                rows = conn.execute(
                    "select p.proretset, p.proargnames[1:p.pronargs], "
                    "array(select format_type(t, null) from unnest(p.proargtypes) "
                    "with ordinality u(t, n) order by n) "
                    "from pg_proc p where p.pronamespace = 'public'::regnamespace "
                    "and p.proname = %s", (name,)).fetchall()
            if not rows:
                return None
            self._functions[name] = [
                _Function(dict(zip(names or [], types)), bool(retset))
                for retset, names, types in rows]
        return next((f for f in self._functions[name] if given <= set(f.args)), None)

    def handle(self, method: str, path: str, query: str, prefer: str,
               raw: bytes) -> tuple[int, str]:
        """Answer one request: ``(status, JSON body or '')``. Never raises."""
        try:
            self._open()
            status, body = self._dispatch(method, path, query, prefer, raw)
        except psycopg.Error as exc:
            if isinstance(exc, (psycopg.OperationalError, PoolTimeout)) and not exc.sqlstate:
                return 503, json.dumps({"code": "PGRST000", "message": "database unavailable"})
            code = exc.sqlstate or "PGRST"
            return _STATUS.get(code, 400), json.dumps(
                {"code": code, "message": str(exc).splitlines()[0] if str(exc) else ""})
        except ValueError as exc:
            return 400, json.dumps({"code": "PGRST100", "message": str(exc)})
        if method != "GET" and "/rpc/" not in path and "return=representation" not in prefer:
            return (201 if method == "POST" else 204), ""
        return status, body

    def _dispatch(self, method: str, path: str, query: str, prefer: str,
                  raw: bytes) -> tuple[int, str]:
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if "/rpc/" in path:
            if method != "POST":
                raise BadRequest("rpc: POST only")
            return self._rpc(name, json.loads(raw or b"{}"))
        table = _ident(name)
        where: list[sql.Composable] = []
        select: sql.Composable = sql.SQL("*")
        order: sql.Composable = sql.SQL("")
        limit: sql.Composable = sql.SQL("")
        offset: sql.Composable = sql.SQL("")
        params = parse_qsl(query, keep_blank_values=True)
        for key, value in params:
            if key == "select":
                cols = [c.strip() for c in value.split(",") if c.strip()]
                select = sql.SQL(", ").join(
                    sql.SQL("*") if c == "*" else _ident(c) for c in cols)
            elif key == "order":
                order = _order(value)
            elif key == "limit":
                limit = sql.SQL(" limit {}").format(sql.Literal(int(value)))
            elif key == "offset":
                offset = sql.SQL(" offset {}").format(sql.Literal(int(value)))
            elif key in ("or", "and"):
                where.append(_logic(key, value))
            elif key not in _RESERVED:
                where.append(_filter(key, value))
        cond: sql.Composable = sql.SQL("")
        if where:
            cond = sql.SQL(" where ") + sql.SQL(" and ").join(where)
        if method == "GET":
            return 200, self._run(sql.SQL(
                "select coalesce(json_agg(t), '[]'::json)::text from "
                "(select {} from {}{}{}{}{}) t").format(
                    select, table, cond, order, limit, offset)) or "[]"
        if method == "POST":
            doc = json.loads(raw or b"[]")
            rows = doc if isinstance(doc, list) else [doc]
            if not rows:
                return 201, "[]"
            cols_sql = sql.SQL(", ").join(
                _ident(c) for c in sorted({k for r in rows for k in r}))
            ignore = ("resolution=ignore-duplicates" in prefer
                      and any(k == "on_conflict" for k, _ in params))
            return 201, self._run(sql.SQL(
                "with r as (insert into {t} ({c}) select {c} from "
                "json_populate_recordset(null::{t}, {d}::json){x} returning *) "
                "select coalesce(json_agg(r), '[]'::json)::text from r").format(
                    t=table, c=cols_sql, d=sql.Literal(json.dumps(rows)),
                    x=sql.SQL(" on conflict do nothing" if ignore else ""))) or "[]"
        if method == "PATCH":
            if not where:
                raise BadRequest("PATCH without a filter")
            doc = json.loads(raw or b"{}")
            # One statement: a concurrent writer is waited for and the filters are
            # checked again on its result, so a compare-and-set has one winner.
            cols_sql = sql.SQL(", ").join(_ident(c) for c in sorted(doc))
            return 200, self._run(sql.SQL(
                "with r as (update {t} set ({c}) = (select {c} from "
                "json_populate_record(null::{t}, {d}::json)){w} returning *) "
                "select coalesce(json_agg(r), '[]'::json)::text from r").format(
                    t=table, c=cols_sql, d=sql.Literal(json.dumps(doc)), w=cond)) or "[]"
        raise BadRequest("unsupported method")

    def _rpc(self, name: str, args: dict[str, Any]) -> tuple[int, str]:
        fn = self._function(name, set(args))
        if fn is None:
            return 404, json.dumps({"code": "PGRST202", "message": "no such function"})
        call = sql.SQL("public.{}({})").format(_ident(name), sql.SQL(", ").join(
            sql.SQL("{} => {}").format(_ident(k), _argument(v, fn.args[k]))
            for k, v in args.items()))
        if fn.returns_set:
            return 200, self._run(sql.SQL(
                "select coalesce(json_agg(t), '[]'::json)::text from (select * from {}) t"
            ).format(call)) or "[]"
        return 200, self._run(sql.SQL("select to_json({})::text").format(call)) or "null"


class PgRestTransport(httpx.AsyncBaseTransport):
    """An ``httpx`` transport answering from ``PgRest`` instead of the network."""

    def __init__(self, rest: PgRest) -> None:
        self._rest = rest

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw = await request.aread()
        status, body = await asyncio.to_thread(
            self._rest.handle, request.method, request.url.path,
            request.url.query.decode("ascii"), request.headers.get("prefer", ""), raw)
        return httpx.Response(status, headers={"Content-Type": "application/json"},
                              content=body.encode(), request=request)


_shared: PgRest | None = None
_shared_lock = threading.Lock()


def shared(dsn: str, *, size: int = 10, read_only: bool = False,
           check: Callable[[psycopg.Connection], None] | None = None) -> PgRest:
    """The one handler (one pool) of this process."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = PgRest(dsn, size=size, read_only=read_only, check=check)
        return _shared


def close_shared() -> None:
    """Close the process pool (shutdown, tests)."""
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.close()
        _shared = None
