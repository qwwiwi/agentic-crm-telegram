"""Offline tests for the contact tools: reserve before a send, finish after it, log an inbound reply."""

import hashlib
import json
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import HINTS, Config
from crm_mcp.contacts import text_sha256
from crm_mcp.server import build_server
from test_write_tools import IDEM, err_body
from test_get_person import KEY, PID, FakeApi, start_fake

EVENTS = f"POST /crm/v1/persons/{PID}/contact-events"
CHAT = 123456789
DRAFT = "  Добрый день!\n\tПодскажите,   получилось с оплатой?  "
DRAFT_SHA = hashlib.sha256("Добрый день! Подскажите, получилось с оплатой?".encode()).hexdigest()
PERMIT = {
    "contact_event_id": 5001,
    "permit_id": "9a8b7c6d-0000-4000-8000-0000000000aa",
    "state": "reserved",
    # Always in the future: an expired permit forbids the send.
    "expires_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(timespec="seconds").replace("+00:00", "Z"),
    "rule": "reply",
    "warnings": [],
    "policy": {"followup_window": "10:00-18:00", "tz": "Europe/Moscow"},
    "next_allowed_at": None,
}
CONTACT_TOOLS = {"reserve_contact", "finish_contact", "log_contact"}

# Every refusal of the anti-spam: status, code.
REFUSALS = (
    (403, "CONTACT_BLOCKED"),
    (409, "NEVER_WROTE"),
    (409, "INBOUND_UNKNOWN"),
    (409, "STALE_VIEW"),
    (409, "PERSON_CLOSED"),
    (409, "PERSON_POSTPONED"),
    (409, "PERSON_BOUGHT_NO_OUTREACH"),
    (409, "FOLLOWUP_LIMIT"),
    (409, "TOO_SOON"),
    (422, "OUTSIDE_WINDOW"),
    (429, "DAILY_CAP"),
)


class TextSha256Test(unittest.TestCase):
    """The same normalisation as the backend: NFC, NUL as space, trimmed, whitespace collapsed."""

    def test_fixed_vectors(self) -> None:
        # Expected values computed independently: printf '%s' '<normalised>' | sha256sum.
        vectors = (
            ("  Привет,\n\tмир  ", "2a2e76364df5ab8f0441d9c88bf7688f7f565f0f6b92a877cc94263e123021e3"),
            ("Привет, мир", "2a2e76364df5ab8f0441d9c88bf7688f7f565f0f6b92a877cc94263e123021e3"),
            ("a b c", "0e9f64031fcb2bc708b531c2a20441580425d151a38503f38592a7dd36019d3b"),
            ("a\x00b  c", "0e9f64031fcb2bc708b531c2a20441580425d151a38503f38592a7dd36019d3b"),
            ("é", "4a99557e4033c3539de2eb65472017cad5f9557f7a0625a09f1c3f6e2ba69c4c"),
            ("é", "4a99557e4033c3539de2eb65472017cad5f9557f7a0625a09f1c3f6e2ba69c4c"),
            (" \n\t ", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
        )
        for text, expected in vectors:
            with self.subTest(text=text):
                self.assertEqual(text_sha256(text), expected)


class F4ContactToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.httpd = start_fake(self.api)
        host, port = self.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    async def call(self, tool: str, args: dict[str, Any]) -> CallToolResult:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool(tool, args)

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

    # reserve_contact

    async def test_reserve_happy_path_sends_only_the_hash(self) -> None:
        self.api.routes[EVENTS] = (201, PERMIT)
        data = self.data(await self.call("reserve_contact", {
            "person_id": PID.upper(), "purpose": "reply", "text": DRAFT, "chat_tg_id": CHAT,
            "seen_inbound_msg_id": 4600, "seen_last_msg_id": 4601, "draft_note": "про оплату",
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", f"/crm/v1/persons/{PID}/contact-events"))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertEqual(req["body"], {
            "direction": "outbound", "channel": "founder_dm", "purpose": "reply", "text_sha256": DRAFT_SHA,
            "parts": 1, "draft_note": "про оплату", "chat_tg_id": CHAT, "seen_inbound_msg_id": 4600,
            "seen_last_msg_id": 4601,
        })
        self.assertNotIn("оплатой", json.dumps(req["body"], ensure_ascii=False))
        key = req["idempotency_key"]
        self.assertEqual(uuid.UUID(key).version, 4)
        self.assertIs(data["send_allowed"], True)
        self.assertEqual(data["idempotency_key"], key)
        self.assertEqual((data["contact_event_id"], data["state"]), (5001, "reserved"))
        self.assertEqual(data["expires_at"], PERMIT["expires_at"])
        self.assertIs(data["replayed"], False)
        self.assertNotIn("next_allowed_at", data)
        self.assertIn("finish_contact", data["hint"])
        self.assertIn("неизвестно", data["hint"])

    async def test_reserve_minimal_body(self) -> None:
        self.api.routes[EVENTS] = (201, PERMIT)
        self.data(await self.call("reserve_contact", {
            "person_id": PID, "purpose": "followup", "text": "Как успехи?", "parts": 2,
        }))
        self.assertEqual(self.api.requests[0]["body"], {
            "direction": "outbound", "channel": "founder_dm", "purpose": "followup",
            "text_sha256": text_sha256("Как успехи?"), "parts": 2,
        })

    async def test_reserve_retry_reuses_the_key_and_surfaces_replay(self) -> None:
        self.api.routes[EVENTS] = (201, PERMIT)
        self.api.headers["Idempotent-Replayed"] = "true"
        data = self.data(await self.call("reserve_contact", {
            "person_id": PID, "purpose": "reply", "text": DRAFT, "idempotency_key": IDEM.upper(),
        }))
        self.assertEqual(self.api.requests[0]["idempotency_key"], IDEM)
        self.assertEqual(data["idempotency_key"], IDEM)
        self.assertIs(data["replayed"], True)

    async def test_reserve_each_call_gets_a_new_key(self) -> None:
        self.api.routes[EVENTS] = (201, PERMIT)
        for _ in range(2):
            self.data(await self.call("reserve_contact", {"person_id": PID, "purpose": "reply", "text": DRAFT}))
        first, second = (r["idempotency_key"] for r in self.api.requests)
        self.assertNotEqual(first, second)

    async def test_reserve_every_refusal_says_do_not_send(self) -> None:
        details = {"next_allowed_at": "2026-11-09T07:00:00Z"}
        for status, code in REFUSALS:
            with self.subTest(code=code):
                self.api.requests.clear()
                self.api.headers.clear()
                if status == 429:
                    self.api.headers["Retry-After"] = "3600"
                self.api.routes[EVENTS] = (status, err_body(code, details))
                err = self.error(await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "followup", "text": DRAFT, "idempotency_key": IDEM,
                }))
                self.assertEqual((err["code"], err["status"], err["message"]), (code, status, f"m {code}"))
                self.assertIs(err["send_allowed"], False)
                self.assertIn("НЕ отправляй", err["hint"])
                self.assertEqual(err["details"], details)
                self.assertEqual(err["idempotency_key"], IDEM)
                self.assertEqual(len(self.api.requests), 1)

    async def test_daily_cap_is_not_masked_as_rate_limit(self) -> None:
        self.api.routes[EVENTS] = (429, err_body("DAILY_CAP", {"retry_after_s": 3600}))
        self.api.headers["Retry-After"] = "3600"
        err = self.error(await self.call("reserve_contact", {"person_id": PID, "purpose": "followup", "text": DRAFT}))
        self.assertEqual((err["code"], err["status"], err["retry_after_s"]), ("DAILY_CAP", 429, 3600))

    async def test_reserve_with_contacts_switched_off_says_stop(self) -> None:
        """CRM_CONTACTS=false: the route answers 404, a proxy may answer it without the envelope."""
        for body in (err_body("NOT_FOUND"), "nothing here"):
            with self.subTest(body=body):
                self.api.routes[EVENTS] = (404, body)
                err = self.error(await self.call("reserve_contact", {"person_id": PID, "purpose": "reply", "text": DRAFT}))
                self.assertIs(err["send_allowed"], False)
                self.assertIn("НЕ отправляй", err["hint"])
                self.assertIn("CRM_CONTACTS", err["hint"])

    async def test_reserve_other_errors_are_also_do_not_send(self) -> None:
        for status, code in ((403, "FORBIDDEN_SCOPE"), (422, "CONTACT_NOT_OF_PERSON"), (503, "CRM_UNAVAILABLE"),
                             (404, "PERSON_NOT_FOUND"), (400, "VALIDATION_ERROR")):
            with self.subTest(code=code):
                self.api.routes[EVENTS] = (status, err_body(code))
                err = self.error(await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "reply", "text": DRAFT, "chat_tg_id": CHAT,
                }))
                self.assertEqual(err["code"], code)
                self.assertIs(err["send_allowed"], False)
        self.assertIn("crm:contact", HINTS["FORBIDDEN_SCOPE"])

    async def test_reserve_malformed_permit_is_bad_response_do_not_send(self) -> None:
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        no_id = {k: v for k, v in PERMIT.items() if k != "contact_event_id"}
        no_permit = {k: v for k, v in PERMIT.items() if k != "permit_id"}
        no_expiry = {k: v for k, v in PERMIT.items() if k != "expires_at"}
        bodies = (
            {},
            {"state": "failed"},
            err_body("PERSON_CLOSED"),
            {"send_allowed": False},
            no_id,
            no_permit,
            no_expiry,
            {**PERMIT, "contact_event_id": "5001"},
            {**PERMIT, "contact_event_id": 0},
            {**PERMIT, "contact_event_id": True},
            {**PERMIT, "permit_id": ""},
            {**PERMIT, "state": "sent"},
            {**PERMIT, "expires_at": past},
            {**PERMIT, "expires_at": "2099-01-01T00:00:00"},
            {**PERMIT, "expires_at": "soon"},
        )
        for body in bodies:
            with self.subTest(body=body):
                self.api.routes[EVENTS] = (201, body)
                err = self.error(await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "reply", "text": DRAFT, "idempotency_key": IDEM,
                }))
                self.assertEqual(err["code"], "BAD_RESPONSE")
                self.assertIs(err["send_allowed"], False)
                self.assertEqual(err["idempotency_key"], IDEM)

    async def test_reserve_contradictory_permit_is_bad_response_do_not_send(self) -> None:
        # An otherwise valid permit that also carries a refusal or an error envelope is not a permit;
        # the denial is checked before the permit fields and is never overwritten with send_allowed: true.
        bodies = (
            ({**PERMIT, "send_allowed": False}, "send_allowed"),
            ({**PERMIT, "send_allowed": "true"}, "send_allowed"),
            ({**PERMIT, "send_allowed": None}, "send_allowed"),
            ({**PERMIT, **err_body("PERSON_CLOSED")}, "error"),
            ({**PERMIT, "send_allowed": True, **err_body("DAILY_CAP")}, "error"),
            ({**PERMIT, "errors": [{"code": "STALE_VIEW"}]}, "error"),
        )
        for body, what in bodies:
            with self.subTest(body=body):
                self.api.routes[EVENTS] = (201, body)
                result = await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "reply", "text": DRAFT, "idempotency_key": IDEM,
                })
                err = self.error(result)
                self.assertEqual(err["code"], "BAD_RESPONSE")
                self.assertIn(what, err["message"])
                self.assertIs(err["send_allowed"], False)
                self.assertNotIn("contact_event_id", result.structuredContent or {})

    async def test_reserve_explicit_send_allowed_true_is_kept(self) -> None:
        self.api.routes[EVENTS] = (201, {**PERMIT, "send_allowed": True})
        data = self.data(await self.call("reserve_contact", {"person_id": PID, "purpose": "reply", "text": DRAFT}))
        self.assertIs(data["send_allowed"], True)

    async def test_reserve_validation_before_http(self) -> None:
        base = {"person_id": PID, "purpose": "reply", "text": DRAFT}
        cases = (
            {**base, "person_id": "../model"},
            {**base, "purpose": "spam"},
            {**base, "text": ""},
            {**base, "text": " \n\t "},
            {**base, "text": "x" * 4097},
            {**base, "parts": 3},
            {**base, "parts": 0},
            {**base, "channel": "crm_bot"},
            {**base, "channel": "email", "chat_tg_id": CHAT},
            {**base, "seen_inbound_msg_id": 4600},
            {**base, "seen_last_msg_id": 4601},
            {**base, "chat_tg_id": 0},
            {**base, "chat_tg_id": 2**53},
            {**base, "draft_note": "x" * 201},
            {**base, "idempotency_key": "not-a-uuid"},
        )
        for args in cases:
            with self.subTest(args={k: v for k, v in args.items() if k != "text"}):
                result = await self.call("reserve_contact", args)
                self.assertTrue(result.isError)
                if result.structuredContent:
                    self.assertIs(result.structuredContent["error"]["send_allowed"], False)
        self.assertEqual(self.api.requests, [])

    # finish_contact

    async def test_finish_sent(self) -> None:
        route = "PATCH /crm/v1/contact-events/5001"
        self.api.routes[route] = (200, {"contact_event_id": 5001, "state": "sent", "confirmed": True})
        data = self.data(await self.call("finish_contact", {
            "contact_event_id": 5001, "state": "sent", "chat_tg_id": CHAT, "msg_ids": [4602, 4603],
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("PATCH", "/crm/v1/contact-events/5001"))
        self.assertEqual(req["body"], {"state": "sent", "chat_tg_id": CHAT, "msg_ids": [4602, 4603]})
        self.assertEqual(uuid.UUID(req["idempotency_key"]).version, 4)
        self.assertEqual(data["state"], "sent")
        self.assertEqual(data["idempotency_key"], req["idempotency_key"])

    async def test_finish_failed(self) -> None:
        self.api.routes["PATCH /crm/v1/contact-events/5001"] = (200, {"contact_event_id": 5001, "state": "failed"})
        self.data(await self.call("finish_contact", {"contact_event_id": 5001, "state": "failed"}))
        self.assertEqual(self.api.requests[0]["body"], {"state": "failed"})

    async def test_finish_errors(self) -> None:
        route = "PATCH /crm/v1/contact-events/5001"
        for status, code in ((404, "CONTACT_EVENT_NOT_FOUND"), (409, "CONTACT_EVENT_CLOSED"),
                             (403, "FORBIDDEN_SCOPE"), (503, "CRM_UNAVAILABLE")):
            with self.subTest(code=code):
                self.api.routes[route] = (status, err_body(code))
                err = self.error(await self.call("finish_contact", {
                    "contact_event_id": 5001, "state": "sent", "idempotency_key": IDEM,
                }))
                self.assertEqual((err["code"], err["status"]), (code, status))
                self.assertIn("hint", err)
                self.assertEqual(err["idempotency_key"], IDEM)

    async def test_finish_validation_before_http(self) -> None:
        cases = (
            {"contact_event_id": 0, "state": "sent"},
            {"contact_event_id": "../persons", "state": "sent"},
            {"contact_event_id": 5001, "state": "reserved"},
            {"contact_event_id": 5001, "state": "sent", "msg_ids": [1, 2, 3], "chat_tg_id": CHAT},
            {"contact_event_id": 5001, "state": "sent", "msg_ids": [0], "chat_tg_id": CHAT},
            {"contact_event_id": 5001, "state": "sent", "msg_ids": [4602]},
            {"contact_event_id": 5001, "state": "failed", "chat_tg_id": CHAT},
            {"contact_event_id": 5001, "state": "failed", "msg_ids": [4602], "chat_tg_id": CHAT},
        )
        for args in cases:
            with self.subTest(args=args):
                self.assertTrue((await self.call("finish_contact", args)).isError)
        self.assertEqual(self.api.requests, [])

    # log_contact (inbound by e-mail, call, other)

    async def test_log_inbound(self) -> None:
        self.api.routes[EVENTS] = (201, {"contact_event_id": 5002, "state": "logged", "direction": "inbound"})
        data = self.data(await self.call("log_contact", {"person_id": PID, "channel": "call", "ref": " call-77 "}))
        req = self.api.requests[0]
        self.assertEqual(req["body"], {"direction": "inbound", "channel": "call", "ref": "call-77"})
        self.assertEqual(uuid.UUID(req["idempotency_key"]).version, 4)
        self.assertEqual(data["contact_event_id"], 5002)

    async def test_log_inbound_validation_before_http(self) -> None:
        cases = (
            {"person_id": PID, "channel": "founder_dm", "ref": "x"},
            {"person_id": PID, "channel": "crm_bot", "ref": "x"},
            {"person_id": PID, "channel": "email"},
            {"person_id": PID, "channel": "email", "ref": "  "},
            {"person_id": PID, "channel": "email", "ref": "x" * 129},
            {"person_id": "x", "channel": "email", "ref": "msg-1"},
        )
        for args in cases:
            with self.subTest(args=args):
                self.assertTrue((await self.call("log_contact", args)).isError)
        self.assertEqual(self.api.requests, [])

    async def test_log_inbound_errors(self) -> None:
        for status, code in ((404, "PERSON_NOT_FOUND"), (403, "FORBIDDEN_SCOPE"), (422, "IDEMPOTENCY_KEY_REUSED")):
            with self.subTest(code=code):
                self.api.routes[EVENTS] = (status, err_body(code))
                err = self.error(await self.call("log_contact", {"person_id": PID, "channel": "email", "ref": "m-1"}))
                self.assertEqual(err["code"], code)
                self.assertIn("idempotency_key", err)

    # metadata

    async def test_contact_tools_metadata(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            listed = await session.list_tools()
            init_instructions = server.instructions or ""
        tools = {t.name: t for t in listed.tools}
        self.assertLessEqual(CONTACT_TOOLS, set(tools))
        for name in CONTACT_TOOLS:
            tool = tools[name]
            with self.subTest(tool=name):
                assert tool.annotations is not None
                self.assertFalse(tool.annotations.readOnlyHint)
                self.assertFalse(tool.annotations.destructiveHint)
                self.assertFalse(tool.annotations.openWorldHint)
                self.assertIn("idempotency_key", tool.inputSchema["properties"])
                # Domain words only: no transport or hashing plumbing in what the agent reads.
                text = (tool.description or "") + json.dumps(tool.inputSchema, ensure_ascii=False)
                for plumbing in ("sha256", "PATCH", "POST", "/crm/v1", "HTTP", "Idempotency-Key"):
                    self.assertNotIn(plumbing, text)
        self.assertEqual(set(tools["reserve_contact"].inputSchema["properties"]), {
            "person_id", "purpose", "text", "channel", "parts", "chat_tg_id", "seen_inbound_msg_id",
            "seen_last_msg_id", "draft_note", "owner_ref", "idempotency_key",
        })
        reserve_desc = tools["reserve_contact"].description or ""
        for needle in ("ДО", "НЕ отправляй", "finish_contact", "10:00–18:00"):
            self.assertIn(needle, reserve_desc)
        # an unknown delivery is not «failed»: keep the reservation, re-read the chat, never resend.
        finish_desc = tools["finish_contact"].description or ""
        for needle in ("неизвестно", "НЕ failed", "перечитай чат", "не переотправляй"):
            with self.subTest(finish=needle):
                self.assertIn(needle, finish_desc)
        # Delayed delivery. The send timed out, the chat read shows no message yet, the chip still
        # delivers it a minute later. A negative readback is therefore never «failed»: failed only when chip
        # rejected or cancelled the send; otherwise the touch stays open for the CRM's DM-archive reconcile.
        self.assertNotIn("точно нет в чате", finish_desc)
        self.assertNotRegex(finish_desc, r"(?i)нет[^.;]*–\s*failed")
        for needle in ("отклонил или отменил", "может дойти позже", "оставь касание открытым", "сверит"):
            with self.subTest(finish=needle):
                self.assertIn(needle, finish_desc)
        reserve_hint_desc = reserve_desc + (tools["finish_contact"].description or "")
        self.assertNotIn("точно нет в чате", reserve_hint_desc)
        self.assertIn("reserve_contact", init_instructions)
        self.assertIn("finish_contact", init_instructions)
        self.assertNotIn("(sent или failed)", init_instructions)
        self.assertIn("отклонил или отменил", init_instructions)


if __name__ == "__main__":
    unittest.main()
