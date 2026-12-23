"""Offline tests for ``issue_payment_link``: the body, the derived key, the refusals.

The published API answers 501 PAYMENT_PROVIDER_NOT_CONNECTED until a provider is plugged in;
the success answers below are what a connected provider returns."""

import json
import threading
import unittest
import uuid
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import Config
from crm_mcp.server import INSTRUCTIONS, build_server, payment_link_key
from test_get_person import KEY, PID, PID2, FakeApi, start_fake

LINKS = f"POST /crm/v1/persons/{PID}/payment-links"
DAY = date(2026, 11, 9)
ARGS: dict[str, Any] = {
    "person_id": PID, "product": "main", "tier": "group", "currency": "RUB", "amount_minor": 111100,
}
LINK_OK = {
    "person_id": PID,
    "event_id": 9001,
    "link": {
        "id": "0a1b2c3d-0000-4000-8000-0000000000ee", "provider": "demo", "currency": "RUB", "amount_minor": 111100,
        "payment_url": "https://pay.example/l/abc", "invoice_id": "INV-1", "status": "pending",
        "expires_at": "2026-11-10T09:00:00Z",
    },
}


def err_body(code: str, details: Any = None) -> dict[str, Any]:
    body: dict[str, Any] = {"error": {"code": code, "message": f"m {code}"}}
    if details is not None:
        body["error"]["details"] = details
    return body


class PaymentLinkKeyTest(unittest.TestCase):
    """The key is a pure function of the deal and the day."""

    def key(self, **over: Any) -> str:
        base: dict[str, Any] = {
            "person_id": PID, "product": "main", "tier": "group", "currency": "RUB",
            "amount_minor": 111100, "day": DAY,
        }
        return payment_link_key(**{**base, **over})

    def test_same_deal_same_day_same_key(self) -> None:
        self.assertEqual(self.key(), self.key())
        self.assertEqual(self.key(person_id=PID.upper()), self.key())

    def test_key_is_a_uuid5(self) -> None:
        self.assertEqual(uuid.UUID(self.key()).version, 5)

    def test_any_part_of_the_deal_changes_the_key(self) -> None:
        base = self.key()
        for over in (
            {"person_id": PID2}, {"product": "other"}, {"tier": "plus"}, {"tier": None},
            {"currency": "USD"}, {"amount_minor": 111101}, {"day": date(2026, 11, 10)},
        ):
            with self.subTest(over=over):
                self.assertNotEqual(self.key(**over), base)

    def test_rub_usd_eur_of_one_person_are_three_keys(self) -> None:
        # Currency and amount are part of the key.
        keys = {
            self.key(currency="RUB", amount_minor=111100),
            self.key(currency="USD", amount_minor=111),
            self.key(currency="EUR", amount_minor=222),
        }
        self.assertEqual(len(keys), 3)
        # Even at an equal amount the currency alone separates the deals.
        self.assertEqual(len({self.key(currency=c, amount_minor=111) for c in ("RUB", "USD", "EUR")}), 3)

    def test_fixed_vector(self) -> None:
        # Pins the derivation: a changed namespace or field order would orphan the keys of retries in flight.
        self.assertEqual(self.key(), "59bf8d9b-0153-5ae7-8b35-4805fcb0c4bd")


class PaymentLinkToolTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.httpd = start_fake(self.api)
        host, port = self.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)
        patcher = mock.patch("crm_mcp.server._today", return_value=DAY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    async def call(self, args: dict[str, Any]) -> CallToolResult:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool("issue_payment_link", args)

    def data(self, result: CallToolResult) -> dict[str, Any]:
        self.assertFalse(result.isError, result.content)
        assert result.structuredContent is not None
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)  # type: ignore[union-attr]
        return result.structuredContent

    def error(self, result: CallToolResult) -> dict[str, Any]:
        self.assertTrue(result.isError)
        self.assertNotIn(KEY, json.dumps(result.model_dump(mode="json"), ensure_ascii=False))
        assert result.structuredContent is not None
        return result.structuredContent["error"]

    async def test_listed_with_write_annotations(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        tool = tools["issue_payment_link"]
        assert tool.annotations is not None
        self.assertFalse(tool.annotations.readOnlyHint)
        self.assertFalse(tool.annotations.destructiveHint)
        self.assertTrue(tool.annotations.idempotentHint)
        self.assertEqual(set(tool.inputSchema["properties"]), {
            "person_id", "product", "tier", "currency", "amount_minor", "email", "expires_in",
            "idempotency_key",
        })
        self.assertNotIn("actor_tg", tool.inputSchema["properties"])
        for needle in ("прайс", "владел", "НЕ", "обходные пути", "NOT_FOUND", "PAYMENT_PROVIDER_NOT_CONNECTED"):
            with self.subTest(needle=needle):
                self.assertIn(needle, tool.description or "")

    async def test_happy_path_body_and_derived_key(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        data = self.data(await self.call({**ARGS, "person_id": PID.upper()}))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", f"/crm/v1/persons/{PID}/payment-links"))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertEqual(req["body"], {
            "product": "main", "tier": "group", "currency": "RUB", "amount_minor": 111100,
            "expires_in": "24h",
        })
        expected = payment_link_key(
            person_id=PID, product="main", tier="group", currency="RUB", amount_minor=111100,
            day=DAY,
        )
        self.assertEqual(req["idempotency_key"], expected)
        self.assertEqual(data["idempotency_key"], expected)
        self.assertIs(data["replayed"], False)
        self.assertEqual(data["link"]["payment_url"], "https://pay.example/l/abc")

    async def test_retry_sends_the_same_key(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        await self.call(ARGS)
        self.api.headers["Idempotent-Replayed"] = "true"
        data = self.data(await self.call(ARGS))
        first, second = (r["idempotency_key"] for r in self.api.requests)
        self.assertEqual(first, second)
        self.assertIs(data["replayed"], True)

    async def test_retry_with_other_expiry_or_email_keeps_the_key(self) -> None:
        # The body differs, so the server answers 422 IDEMPOTENCY_KEY_REUSED: loud, never a second link.
        self.api.routes[LINKS] = (201, LINK_OK)
        await self.call(ARGS)
        await self.call({**ARGS, "expires_in": "7d", "email": "anna@example.com"})
        first, second = (r["idempotency_key"] for r in self.api.requests)
        self.assertEqual(first, second)
        self.assertEqual(self.api.requests[1]["body"]["email"], "anna@example.com")
        self.assertEqual(self.api.requests[1]["body"]["expires_in"], "7d")

    async def test_other_amount_or_person_is_another_key(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        await self.call(ARGS)
        await self.call({**ARGS, "amount_minor": 222200})
        self.assertNotEqual(self.api.requests[0]["idempotency_key"], self.api.requests[1]["idempotency_key"])

    async def test_next_day_is_another_key(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        await self.call(ARGS)
        with mock.patch("crm_mcp.server._today", return_value=date(2026, 11, 10)):
            await self.call(ARGS)
        self.assertNotEqual(self.api.requests[0]["idempotency_key"], self.api.requests[1]["idempotency_key"])

    async def test_explicit_key_wins_for_a_retry_after_midnight(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        key = "0b5c2f4e-1111-4abc-8def-000000000042"
        data = self.data(await self.call({**ARGS, "idempotency_key": key.upper()}))
        self.assertEqual(self.api.requests[0]["idempotency_key"], key)
        self.assertEqual(data["idempotency_key"], key)

    async def test_no_uuid4_is_ever_used(self) -> None:
        self.api.routes[LINKS] = (201, LINK_OK)
        with mock.patch("crm_mcp.server.uuid.uuid4", side_effect=AssertionError("random key")):
            self.data(await self.call(ARGS))

    async def test_validation_before_http(self) -> None:
        cases = (
            {**ARGS, "person_id": "../model"},
            {**ARGS, "amount_minor": 0},
            {**ARGS, "amount_minor": -5},
            {**ARGS, "amount_minor": 2**53},
            {**ARGS, "amount_minor": 100.5},
            {**ARGS, "product": "Два слова"},
            {**ARGS, "tier": ""},
            {**ARGS, "currency": "rub"},
            {**ARGS, "expires_in": "30d"},
            {**ARGS, "email": "no-at-sign"},
            {**ARGS, "email": "a" * 250 + "@x.io"},
            {**ARGS, "idempotency_key": "not-a-uuid"},
        )
        for args in cases:
            with self.subTest(args=args):
                self.assertTrue((await self.call(args)).isError)
        self.assertEqual(self.api.requests, [])

    async def test_founder_actor_is_never_sent(self) -> None:
        # actor_tg is a crm:founder field: an agent cannot pass it through this tool.
        self.api.routes[LINKS] = (201, LINK_OK)
        self.data(await self.call({**ARGS, "actor_tg": 900000001}))
        self.assertNotIn("actor_tg", self.api.requests[0]["body"])

    async def test_error_mapping_and_hints(self) -> None:
        cases = (
            (501, "PAYMENT_PROVIDER_NOT_CONNECTED", {"see": "crm_payment_links"}, "НЕ выписывай"),
            (422, "CONTACT_NOT_OF_PERSON", None, "identity"),
            (422, "IDEMPOTENCY_KEY_REUSED", None, "владел"),
            (409, "IDEMPOTENCY_IN_PROGRESS", None, "тем же"),
            (403, "FORBIDDEN_SCOPE", None, "crm:write"),
            (404, "PERSON_NOT_FOUND", None, "get_person"),
        )
        for status, code, details, hint in cases:
            with self.subTest(code=code):
                self.api.requests.clear()
                self.api.routes[LINKS] = (status, err_body(code, details))
                err = self.error(await self.call(ARGS))
                self.assertEqual((err["code"], err["status"]), (code, status))
                self.assertIn(hint, err["hint"])
                self.assertEqual(err["idempotency_key"], self.api.requests[0]["idempotency_key"])
                if details is not None:
                    self.assertEqual(err["details"], details)
                self.assertEqual(len(self.api.requests), 1)

    async def test_flag_off_is_not_found_and_forbids_a_workaround(self) -> None:
        # Backend: `_require_enabled` answers 404 NOT_FOUND before the body is read while a flag is off.
        self.api.routes[LINKS] = (404, err_body("NOT_FOUND"))
        err = self.error(await self.call(ARGS))
        self.assertEqual((err["code"], err["status"]), ("NOT_FOUND", 404))
        self.assertIn("обходные", err["hint"])
        self.assertIn("владел", err["hint"])
        self.assertIn("НЕ", err["hint"])

    async def test_other_tools_keep_their_not_found_hint(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("add_note", {"person_id": PID, "body": "x"})
        assert result.structuredContent is not None
        self.assertNotIn("обходные", result.structuredContent["error"]["hint"])


class StatefulLinksServer:
    """A fake of the CRM route with the backend's idempotency: one stored link per key, another body is a 422."""

    def __init__(self) -> None:
        self.stored: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self.issued = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length))
                key = self.headers["Idempotency-Key"]
                extra: dict[str, str] = {}
                if key in outer.stored and outer.stored[key][0] != body:
                    status, answer = 422, err_body("IDEMPOTENCY_KEY_REUSED")
                elif key in outer.stored:
                    status, answer = 201, outer.stored[key][1]
                    extra["Idempotent-Replayed"] = "true"
                else:
                    outer.issued += 1
                    link = {**LINK_OK["link"], "payment_url": f"https://pay.example/l/{outer.issued}"}
                    answer = {**LINK_OK, "link": link}
                    outer.stored[key] = (body, answer)
                    status = 201
                raw = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class IdempotencyKeyReusedTest(unittest.IsolatedAsyncioTestCase):
    """After a changed body the answer must never steer the agent to a request without the key."""

    def setUp(self) -> None:
        self.server = StatefulLinksServer()
        self.addCleanup(self.server.close)
        host, port = self.server.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)

    async def call(self, args: dict[str, Any], day: date) -> CallToolResult:
        server = build_server(lambda: self.config)
        with mock.patch("crm_mcp.server._today", return_value=day):
            async with create_connected_server_and_client_session(server) as session:
                return await session.call_tool("issue_payment_link", args)

    async def test_changed_body_after_utc_rollover_never_suggests_a_request_without_the_key(self) -> None:
        first = await self.call(ARGS, DAY)
        assert first.structuredContent is not None
        key = first.structuredContent["idempotency_key"]
        self.assertEqual(self.server.issued, 1)

        # Next UTC day, the old key, a changed body: the server answers 422 IDEMPOTENCY_KEY_REUSED.
        second = await self.call({**ARGS, "idempotency_key": key, "expires_in": "7d"}, date(2026, 11, 10))
        self.assertTrue(second.isError)
        assert second.structuredContent is not None
        err = second.structuredContent["error"]
        self.assertEqual((err["code"], err["status"]), ("IDEMPOTENCY_KEY_REUSED", 422))
        self.assertEqual(err["idempotency_key"], key)
        hint = err["hint"]
        for needle in ("владел", "НЕ выписывай", "ключ не меняй"):
            with self.subTest(needle=needle):
                self.assertIn(needle, hint)
        for banned in ("не передавай ключ", "без ключа", "новый ключ", "для новой записи"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, hint)
        self.assertEqual(self.server.issued, 1, "no second provider order")

    async def test_replay_of_the_same_body_after_rollover_returns_the_stored_link(self) -> None:
        first = await self.call(ARGS, DAY)
        assert first.structuredContent is not None
        key = first.structuredContent["idempotency_key"]
        again = await self.call({**ARGS, "idempotency_key": key}, date(2026, 11, 10))
        self.assertFalse(again.isError, again.content)
        assert again.structuredContent is not None
        self.assertIs(again.structuredContent["replayed"], True)
        self.assertEqual(again.structuredContent["link"]["payment_url"], "https://pay.example/l/1")
        self.assertEqual(self.server.issued, 1)

    async def test_same_day_retry_with_a_changed_body_is_loud_and_keeps_the_key(self) -> None:
        first = await self.call(ARGS, DAY)
        assert first.structuredContent is not None
        second = await self.call({**ARGS, "email": "anna@example.com"}, DAY)
        self.assertTrue(second.isError)
        assert second.structuredContent is not None
        err = second.structuredContent["error"]
        self.assertEqual(err["code"], "IDEMPOTENCY_KEY_REUSED")
        self.assertEqual(err["idempotency_key"], first.structuredContent["idempotency_key"])
        self.assertEqual(self.server.issued, 1)


class ToolTextTest(unittest.IsolatedAsyncioTestCase):
    """Texts the agent reads: the tool description, the hints and the server instructions."""

    def setUp(self) -> None:
        self.api = FakeApi()
        self.httpd = start_fake(self.api)
        host, port = self.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    async def call(self, args: dict[str, Any]) -> CallToolResult:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool("issue_payment_link", args)

    async def hint(self, status: int, code: str | None, headers: dict[str, str] | None = None) -> str:
        self.api.headers = headers or {}
        self.api.routes[LINKS] = (status, err_body(code) if code else {"detail": "Not Found"})
        result = await self.call(ARGS)
        assert result.structuredContent is not None
        return str(result.structuredContent["error"]["hint"])

    async def test_404_without_the_envelope_gets_the_flag_off_hint(self) -> None:
        hint = await self.hint(404, None)
        for needle in ("обходные", "владел", "НЕ"):
            with self.subTest(needle=needle):
                self.assertIn(needle, hint)

    def test_instructions_list_the_payment_link_among_the_write_tools(self) -> None:
        self.assertIn("issue_payment_link", INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main()
