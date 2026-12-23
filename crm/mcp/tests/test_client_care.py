"""Offline tests for purpose client_care (a service message): a service message on the
owner's word, named by owner_ref, to a buyer or to anyone who has written to us. Synthetic data only; the fake API
stands in for the CRM."""

import json
import unittest
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import HINTS, Config
from crm_mcp.contacts import owner_ref_canonical, text_sha256
from crm_mcp.server import CLIENT_CARE_RULES, build_server
from test_write_tools import IDEM, err_body
from test_contacts import CHAT, EVENTS, PERMIT
from test_get_person import KEY, PID, FakeApi, start_fake

TEXT = "Ссылка на созвон: https://example.invalid/call"
CARE_PERMIT = {**PERMIT, "rule": "client_care"}
FINISH = "PATCH /crm/v1/contact-events/5001"

# The five refusals of client_care (backend header): status, code, a phrase the hint must carry.
CARE_REFUSALS = (
    (409, "CLIENT_CARE_NOT_BUYER", "в обход CRM"),
    (409, "CLIENT_CARE_PENDING", "finish_contact"),
    (409, "CLIENT_CARE_OWNER_REF_USED", "до 3 разных сообщений в сутки"),
    (409, "CLIENT_CARE_DUPLICATE_TEXT", "тот же текст"),
    (429, "CLIENT_CARE_CAP", "скажи владельцу"),
)


class ClientCareTest(unittest.IsolatedAsyncioTestCase):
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

    def error(self, result: CallToolResult) -> dict[str, Any]:
        self.assertTrue(result.isError)
        self.assertNotIn(KEY, json.dumps(result.model_dump(mode="json"), ensure_ascii=False))
        assert result.structuredContent is not None
        return result.structuredContent["error"]

    async def test_client_care_body_carries_purpose_and_owner_ref(self) -> None:
        self.api.routes[EVENTS] = (201, CARE_PERMIT)
        result = await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "123",
        })
        self.assertFalse(result.isError, result.content)
        assert result.structuredContent is not None
        self.assertIs(result.structuredContent["send_allowed"], True)
        self.assertEqual(self.api.requests[0]["body"], {
            "direction": "outbound", "channel": "founder_dm", "purpose": "client_care",
            "text_sha256": text_sha256(TEXT), "parts": 1, "owner_ref": "123",
        })

    async def test_owner_order_to_a_lead_with_dialog_reaches_the_crm(self) -> None:
        # The founder orders a call confirmation to a lead who wrote before (not a buyer): the MCP must forward
        # client_care with the order id and the chat evidence, never turn it into followup; the CRM decides.
        self.api.routes[EVENTS] = (201, CARE_PERMIT)
        result = await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "321",
            "chat_tg_id": CHAT, "seen_inbound_msg_id": 41, "seen_last_msg_id": 42,
        })
        self.assertFalse(result.isError, result.content)
        assert result.structuredContent is not None
        self.assertIs(result.structuredContent["send_allowed"], True)
        self.assertEqual(self.api.requests[0]["body"], {
            "direction": "outbound", "channel": "founder_dm", "purpose": "client_care",
            "text_sha256": text_sha256(TEXT), "parts": 1, "owner_ref": "321", "chat_tg_id": CHAT,
            "seen_inbound_msg_id": 41, "seen_last_msg_id": 42,
        })

    async def test_owner_order_to_a_person_who_never_wrote_is_refused(self) -> None:
        # The order does not open a first message: the CRM answers NEVER_WROTE and the hint says so.
        self.api.routes[EVENTS] = (409, err_body("NEVER_WROTE"))
        err = self.error(await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "321",
        }))
        self.assertEqual((err["code"], err["status"]), ("NEVER_WROTE", 409))
        self.assertIs(err["send_allowed"], False)
        self.assertIn("НЕ отправляй", err["hint"])
        self.assertIn("даже по поручению владельца", err["hint"])

    async def test_one_owner_ref_covers_several_different_messages(self) -> None:
        # One order may cover several messages to the same person. The
        # MCP forwards every reserve with the same owner_ref and never blocks the second one itself; the repeat of
        # the SAME text is the backend's CLIENT_CARE_DUPLICATE_TEXT, not OWNER_REF_USED.
        args = {"person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "321"}
        self.api.routes[EVENTS] = (201, CARE_PERMIT)
        first = await self.call("reserve_contact", args)
        second = await self.call("reserve_contact", {**args, "text": TEXT + " (второе сообщение)"})
        self.assertFalse(first.isError, first.content)
        self.assertFalse(second.isError, second.content)
        self.api.routes[EVENTS] = (409, err_body("CLIENT_CARE_DUPLICATE_TEXT"))
        err = self.error(await self.call("reserve_contact", args))
        self.assertEqual((err["code"], err["status"]), ("CLIENT_CARE_DUPLICATE_TEXT", 409))
        self.assertIs(err["send_allowed"], False)
        self.assertEqual([r["body"]["owner_ref"] for r in self.api.requests], ["321"] * 3)

    async def test_owner_ref_used_hint_speaks_of_up_to_three_different_messages(self) -> None:
        # The code may still come on a late finish: the hint must not teach the old
        # «one order = one send» rule, it names the new limit.
        self.api.routes[EVENTS] = (409, err_body("CLIENT_CARE_OWNER_REF_USED"))
        err = self.error(await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "321",
        }))
        self.assertEqual(err["code"], "CLIENT_CARE_OWNER_REF_USED")
        self.assertIn("до 3 разных сообщений в сутки", err["hint"])
        self.assertNotIn("уже исполнено", err["hint"])

    async def test_evidence_without_a_chat_id_is_refused_before_http(self) -> None:
        # The backend stores the evidence pair on the permit and refuses evidence without a chat id.
        for extra in ({"seen_inbound_msg_id": 41}, {"seen_last_msg_id": 42}):
            with self.subTest(extra=extra):
                err = self.error(await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "321", **extra,
                }))
                self.assertEqual(err["code"], "VALIDATION_ERROR")
        self.assertEqual(self.api.requests, [])

    async def test_other_purposes_never_send_owner_ref(self) -> None:
        self.api.routes[EVENTS] = (201, PERMIT)
        for purpose in ("reply", "followup", "first_touch", "payment_reminder", "service"):
            with self.subTest(purpose=purpose):
                self.api.requests.clear()
                result = await self.call("reserve_contact", {"person_id": PID, "purpose": purpose, "text": TEXT})
                self.assertFalse(result.isError, result.content)
                self.assertNotIn("owner_ref", self.api.requests[0]["body"])

    async def test_owner_ref_with_another_purpose_is_refused_before_http(self) -> None:
        # Backend crm_contacts._check_shape: `elif req.owner_ref is not None: _invalid("owner_ref", "not_with_purpose")`.
        for purpose in ("reply", "followup", "first_touch", "payment_reminder", "service"):
            with self.subTest(purpose=purpose):
                result = await self.call("reserve_contact", {
                    "person_id": PID, "purpose": purpose, "text": TEXT, "owner_ref": "123",
                })
                self.assertIs(self.error(result)["send_allowed"], False)
        self.assertEqual(self.api.requests, [])

    async def test_client_care_without_a_visible_owner_ref_is_refused_before_http(self) -> None:
        # Backend: `if req.owner_ref is None or not owner_ref_canonical(req.owner_ref): _invalid("owner_ref", "missing")`;
        # the field is 1..128 characters. Blank and zero-width-only values have no visible character.
        base = {"person_id": PID, "purpose": "client_care", "text": TEXT}
        cases = ({}, {"owner_ref": ""}, {"owner_ref": "   "}, {"owner_ref": "​﻿"}, {"owner_ref": "x" * 129})
        for extra in cases:
            with self.subTest(owner_ref=extra):
                result = await self.call("reserve_contact", {**base, **extra})
                self.assertTrue(result.isError)
                if result.structuredContent:  # an input-schema error (over 128) comes as a plain tool error
                    self.assertIs(result.structuredContent["error"]["send_allowed"], False)
        self.assertEqual(self.api.requests, [])

    async def test_owner_ref_canonical_matches_the_backend(self) -> None:
        # Backend docstring: "MSG-1" and " msg-1​" are one reference; NFKC, Cf dropped, whitespace, casefold.
        self.assertEqual(owner_ref_canonical("MSG-1"), "msg-1")
        self.assertEqual(owner_ref_canonical(" msg-1​"), "msg-1")
        self.assertEqual(owner_ref_canonical("ｍｓｇ　1"), "msg 1")
        self.assertEqual(owner_ref_canonical("​ ﻿"), "")

    async def test_every_refusal_surfaces_with_its_hint(self) -> None:
        details = {"unfinished_contact_event_ids": [5000], "next_allowed_at": "2026-11-12T07:00:00Z"}
        for status, code, phrase in CARE_REFUSALS:
            with self.subTest(code=code):
                self.api.requests.clear()
                self.api.headers.clear()
                if status == 429:
                    self.api.headers["Retry-After"] = "3600"
                self.api.routes[EVENTS] = (status, err_body(code, details))
                err = self.error(await self.call("reserve_contact", {
                    "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "123",
                    "idempotency_key": IDEM,
                }))
                self.assertEqual((err["code"], err["status"], err["message"]), (code, status, f"m {code}"))
                self.assertIs(err["send_allowed"], False)
                self.assertIn("НЕ отправляй", err["hint"])
                self.assertIn(phrase, err["hint"])
                self.assertEqual(err["details"], details)
                self.assertEqual(len(self.api.requests), 1)
                if status == 429:
                    self.assertEqual(err["retry_after_s"], 3600)

    async def test_client_care_cap_is_not_masked_as_rate_limit(self) -> None:
        self.api.routes[EVENTS] = (429, err_body("CLIENT_CARE_CAP"))
        self.api.headers["Retry-After"] = "7200"
        err = self.error(await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "123",
        }))
        self.assertEqual((err["code"], err["status"], err["retry_after_s"]), ("CLIENT_CARE_CAP", 429, 7200))

    async def test_late_finish_sent_refusal_surfaces_truthfully(self) -> None:
        # Backend: PATCH sent of a client_care is refused 409 CLIENT_CARE_OWNER_REF_USED when another permit of the
        # same owner_ref is already sent; the permit stays as it is and must be closed failed.
        self.api.routes[FINISH] = (409, err_body("CLIENT_CARE_OWNER_REF_USED"))
        err = self.error(await self.call("finish_contact", {
            "contact_event_id": 5001, "state": "sent", "idempotency_key": IDEM,
        }))
        self.assertEqual((err["code"], err["status"]), ("CLIENT_CARE_OWNER_REF_USED", 409))
        self.assertNotIn("send_allowed", err)
        self.assertIn("finish_contact", err["hint"])
        self.assertIn("failed", err["hint"])
        self.assertIn("до 3 разных сообщений в сутки", err["hint"])
        self.assertEqual(err["idempotency_key"], IDEM)
        self.assertEqual(len(self.api.requests), 1)

    async def test_secret_in_a_client_care_error_is_redacted(self) -> None:
        # The choke point server._result still scrubs every error of the new codes.
        self.api.routes[EVENTS] = (409, err_body("CLIENT_CARE_PENDING", {"echo": KEY}))
        result = await self.call("reserve_contact", {
            "person_id": PID, "purpose": "client_care", "text": TEXT, "owner_ref": "123",
        })
        self.assertTrue(result.isError)
        self.assertNotIn(KEY, json.dumps(result.model_dump(mode="json"), ensure_ascii=False))

    async def test_tool_descriptions_teach_the_client_care_rules(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        reserve = tools["reserve_contact"]
        schema = reserve.inputSchema["properties"]
        self.assertIn("owner_ref", schema)
        self.assertIn("client_care", json.dumps(schema["purpose"]))
        text = (reserve.description or "") + json.dumps(schema, ensure_ascii=False)
        for needle in (
            "client_care", "owner_ref", "оплатил", "уже писал", "лид", "NEVER_WROTE", "поручение владельца",
            "id сообщения владельца", "продажи", "finish_contact", "TOO_SOON",
            "failed", "Сначала ответь", "CLIENT_CARE_NOT_BUYER", "CLIENT_CARE_PENDING", "CLIENT_CARE_OWNER_REF_USED",
            "CLIENT_CARE_DUPLICATE_TEXT", "CLIENT_CARE_CAP", "до 3 разных сообщений в сутки",
            "одно поручение",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        for plumbing in ("sha256", "PATCH", "POST", "/crm/v1", "HTTP"):
            self.assertNotIn(plumbing, text)
        self.assertIn("client_care", tools["finish_contact"].description or "")

    def test_every_new_code_has_a_hint(self) -> None:
        for _, code, _ in CARE_REFUSALS:
            self.assertIn(code, HINTS)

    def test_hints_and_descriptions_keep_to_what_the_backend_checks(self) -> None:
        # Backend: the owner_ref is used up per person (not globally), the cap is a policy value (default 3),
        # and the server cannot check that the owner really gave the order. The
        # person may be a lead, so the texts speak of a person, not a client.
        self.assertIn("до 3 разных сообщений в сутки", HINTS["CLIENT_CARE_OWNER_REF_USED"])
        self.assertIn("по умолчанию 3", CLIENT_CARE_RULES)
        self.assertIn("CRM не проверяет", CLIENT_CARE_RULES)
        self.assertIn("этому человеку", CLIENT_CARE_RULES)


if __name__ == "__main__":
    unittest.main()
