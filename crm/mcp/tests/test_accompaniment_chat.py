"""Offline tests for the accompaniment-chat tools. Synthetic ids only."""

import json
import unittest
import uuid
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import Config
from crm_mcp.server import build_server
from test_get_person import KEY, PID, FakeApi, full_card, start_fake

CHAT = -1002000000001
OTHER_CHAT = -1002000000002
IDEM = "0b5c2f4e-1111-4abc-8def-000000000042"
SET_ROUTE = f"POST /crm/v1/persons/{PID}/accompaniment-chat"
LOOKUP_ROUTE = f"GET /crm/v1/accompaniment-chats/{CHAT}"
ACTIVE = {"chat_id": CHAT, "title": "Synthetic chat", "status": "active", "role": "owner"}
CONFLICT = {"chat_id": None, "title": None, "status": "conflict", "role": None, "chat_ids": [CHAT, OTHER_CHAT]}
REMOVED = {"chat_id": CHAT, "title": "Synthetic chat", "status": "removed", "role": "member"}
WRITE_OK = {
    "person_id": PID,
    "accompaniment_chat": {"chat_id": CHAT, "status": "active", "role": "owner"},
    "previous_chat_id": None,
    "changed": True,
    "version": 7,
    "event_id": 123,
}


class AccompanimentBase(unittest.IsolatedAsyncioTestCase):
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
        return result.structuredContent

    def error(self, result: CallToolResult) -> dict[str, Any]:
        self.assertTrue(result.isError, result.content)
        assert result.structuredContent is not None, result.content
        return result.structuredContent["error"]

    def assert_refused(self, result: CallToolResult, tool: str, kind: str, needle: str) -> None:
        """A local refusal of this tool. kind "code": our VALIDATION_ERROR (message has `needle`);
        kind "schema": the argument-schema refusal of this very tool (text names the tool and `needle`).
        An unknown tool, a transport error or a backend error does not match either."""
        self.assertTrue(result.isError, result.content)
        if kind == "code":
            err = self.error(result)
            self.assertEqual(err["code"], "VALIDATION_ERROR")
            self.assertIn(needle, err["message"])
            self.assertEqual(err["status"], 400)
        else:
            text = "".join(getattr(c, "text", "") for c in result.content)
            self.assertIn(f"validation error for {tool}Arguments", text)
            self.assertIn(needle, text)


class PersonFieldTest(AccompanimentBase):
    async def card_with(self, **extra: Any) -> dict[str, Any]:
        self.api.routes[f"GET /crm/v1/persons/{PID}"] = (200, {**full_card(), **extra})
        return self.data(await self.call("get_person", {"person_id": PID}))

    async def test_get_person_keeps_active_chat_unchanged(self) -> None:
        data = await self.card_with(accompaniment_chat=ACTIVE)
        self.assertEqual(data["accompaniment_chat"], ACTIVE)

    async def test_get_person_keeps_conflict_with_chat_ids(self) -> None:
        data = await self.card_with(accompaniment_chat=CONFLICT)
        self.assertEqual(data["accompaniment_chat"], CONFLICT)

    async def test_get_person_keeps_removed(self) -> None:
        data = await self.card_with(accompaniment_chat=REMOVED)
        self.assertEqual(data["accompaniment_chat"], REMOVED)

    async def test_get_person_keeps_null_as_no_chat(self) -> None:
        data = await self.card_with(accompaniment_chat=None)
        self.assertIn("accompaniment_chat", data)
        self.assertIsNone(data["accompaniment_chat"])

    async def test_get_person_without_key_stays_without_key(self) -> None:
        data = await self.card_with()
        self.assertNotIn("accompaniment_chat", data)

    async def list_with(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        self.api.routes["GET /crm/v1/persons"] = (200, {"items": items, "has_more": False})
        return self.data(await self.call("list_persons", {}))

    async def test_list_persons_passes_each_shape_through(self) -> None:
        items = [
            {"person_id": PID, "display_name": "A", "accompaniment_chat": ACTIVE},
            {"person_id": "6f1c2a3b-0000-4000-8000-000000000002", "display_name": "B", "accompaniment_chat": CONFLICT},
            {"person_id": "6f1c2a3b-0000-4000-8000-000000000003", "display_name": "C", "accompaniment_chat": None},
            {"person_id": "6f1c2a3b-0000-4000-8000-000000000004", "display_name": "D"},
        ]
        out = (await self.list_with(items))["items"]
        self.assertEqual(out[0]["accompaniment_chat"], ACTIVE)
        self.assertEqual(out[1]["accompaniment_chat"], CONFLICT)
        self.assertIn("accompaniment_chat", out[2])
        self.assertIsNone(out[2]["accompaniment_chat"])
        self.assertNotIn("accompaniment_chat", out[3])

    async def test_list_persons_passes_removed_state(self) -> None:
        out = (await self.list_with([{"person_id": PID, "display_name": "A", "accompaniment_chat": REMOVED}]))["items"]
        self.assertEqual(out[0]["accompaniment_chat"], REMOVED)

    async def test_list_persons_flag_off_items_have_no_key_at_all(self) -> None:
        items = [{"person_id": PID, "display_name": "A"}, {"person_id": "6f1c2a3b-0000-4000-8000-000000000002", "display_name": "B"}]
        out = (await self.list_with(items))["items"]
        self.assertEqual(len(out), 2)
        for item in out:
            self.assertNotIn("accompaniment_chat", item)


class GetAccompanimentChatTest(AccompanimentBase):
    async def test_lookup_path_method_and_answer(self) -> None:
        body = {"chat_id": CHAT, "title": "Synthetic chat", "status": "active",
                "owner": {"person_id": PID, "linked_at": "2026-11-01T10:00:00Z"}, "members": []}
        self.api.routes[LOOKUP_ROUTE] = (200, body)
        data = self.data(await self.call("get_accompaniment_chat", {"chat_id": CHAT}))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("GET", f"/crm/v1/accompaniment-chats/{CHAT}"))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertIsNone(req["body"])
        self.assertEqual(data["owner"]["person_id"], PID)
        self.assertEqual(data["members"], [])

    async def test_lookup_keeps_null_owner(self) -> None:
        self.api.routes[LOOKUP_ROUTE] = (200, {"chat_id": CHAT, "status": "removed", "owner": None, "members": []})
        data = self.data(await self.call("get_accompaniment_chat", {"chat_id": CHAT}))
        self.assertIn("owner", data)
        self.assertIsNone(data["owner"])

    async def test_lookup_not_found_gets_hint(self) -> None:
        self.api.routes[LOOKUP_ROUTE] = (404, {"error": {"code": "ACCOMPANIMENT_CHAT_NOT_FOUND", "message": "нет"}})
        result = await self.call("get_accompaniment_chat", {"chat_id": CHAT})
        self.assertTrue(result.isError)
        assert result.structuredContent is not None
        err = result.structuredContent["error"]
        self.assertEqual(err["code"], "ACCOMPANIMENT_CHAT_NOT_FOUND")
        self.assertIn("hint", err)

    async def test_lookup_validates_chat_id_locally(self) -> None:
        cases: list[tuple[Any, str]] = [
            (5, "code"), (1234567, "code"), (-5000000001, "code"), (-1000000000000, "code"),
            (True, "schema"), ("abc", "schema"), (None, "schema"), (-1002000000001.0, "schema"),
        ]
        for bad, kind in cases:
            with self.subTest(chat_id=bad):
                result = await self.call("get_accompaniment_chat", {"chat_id": bad})
                self.assert_refused(result, "get_accompaniment_chat", kind, "chat_id")
        self.assertEqual(self.api.requests, [])

    async def test_lookup_flag_off_not_found_does_not_read_as_no_chat(self) -> None:
        self.api.routes[LOOKUP_ROUTE] = (404, {"error": {"code": "NOT_FOUND", "message": "нет пути"}})
        err = self.error(await self.call("get_accompaniment_chat", {"chat_id": CHAT}))
        self.assertEqual(err["code"], "NOT_FOUND")
        self.assertEqual(err["status"], 404)
        self.assertNotEqual(err["code"], "ACCOMPANIMENT_CHAT_NOT_FOUND")
        self.assertIn("выключен", err["hint"])


class SetAccompanimentChatTest(AccompanimentBase):
    async def test_link_sends_post_body_and_headers(self) -> None:
        self.api.routes[SET_ROUTE] = (200, WRITE_OK)
        data = self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "title": "Synthetic chat",
            "idempotency_key": IDEM,
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", f"/crm/v1/persons/{PID}/accompaniment-chat"))
        self.assertEqual(req["body"], {"chat_id": CHAT, "role": "owner", "title": "Synthetic chat"})
        self.assertEqual(req["if_match"], '"6"')
        self.assertEqual(req["idempotency_key"], IDEM)
        self.assertEqual(data["idempotency_key"], IDEM)
        self.assertEqual(data["version"], 7)

    async def test_link_without_title_omits_it_and_generates_key(self) -> None:
        self.api.routes[SET_ROUTE] = (200, WRITE_OK)
        self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "member", "if_match": 0,
        }))
        req = self.api.requests[0]
        self.assertEqual(req["body"], {"chat_id": CHAT, "role": "member"})
        self.assertEqual(req["if_match"], '"0"')
        self.assertEqual(uuid.UUID(req["idempotency_key"]).version, 4)

    async def test_unlink_body_has_chat_id_null_and_no_role(self) -> None:
        self.api.routes[SET_ROUTE] = (200, {**WRITE_OK, "accompaniment_chat": None, "previous_chat_id": CHAT})
        self.data(await self.call("set_accompaniment_chat", {"person_id": PID, "chat_id": None, "if_match": 6}))
        req = self.api.requests[0]
        self.assertEqual(req["body"], {"chat_id": None})
        self.assertNotIn("role", req["body"])

    async def test_answer_keeps_changed_false_object_and_null_previous(self) -> None:
        self.api.routes[SET_ROUTE] = (200, {**WRITE_OK, "changed": False, "event_id": None})
        data = self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6,
        }))
        self.assertIs(data["changed"], False)
        self.assertEqual(data["accompaniment_chat"], WRITE_OK["accompaniment_chat"])
        self.assertIn("previous_chat_id", data)
        self.assertIsNone(data["previous_chat_id"])
        self.assertEqual(data["version"], 7)

    async def test_answer_keeps_previous_chat_id_value(self) -> None:
        self.api.routes[SET_ROUTE] = (200, {**WRITE_OK, "previous_chat_id": OTHER_CHAT})
        data = self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6,
        }))
        self.assertEqual(data["previous_chat_id"], OTHER_CHAT)

    async def test_unlink_answer_keeps_null_object(self) -> None:
        self.api.routes[SET_ROUTE] = (200, {**WRITE_OK, "accompaniment_chat": None, "previous_chat_id": CHAT})
        data = self.data(await self.call("set_accompaniment_chat", {"person_id": PID, "chat_id": None, "if_match": 6}))
        self.assertIn("accompaniment_chat", data)
        self.assertIsNone(data["accompaniment_chat"])

    async def test_has_owner_error_gets_hint(self) -> None:
        self.api.routes[SET_ROUTE] = (409, {"error": {
            "code": "ACCOMPANIMENT_CHAT_HAS_OWNER", "message": "m", "details": {"owner_person_id": OTHER_CHAT_OWNER},
        }})
        result = await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "idempotency_key": IDEM,
        })
        self.assertTrue(result.isError)
        assert result.structuredContent is not None
        err = result.structuredContent["error"]
        self.assertEqual(err["code"], "ACCOMPANIMENT_CHAT_HAS_OWNER")
        self.assertIn("hint", err)
        self.assertEqual(err["idempotency_key"], IDEM)

    async def test_local_validation_refuses_before_http(self) -> None:
        base = {"person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6}
        without = lambda key: {k: v for k, v in base.items() if k != key}  # noqa: E731
        cases: dict[str, tuple[dict[str, Any], str, str]] = {
            "positive id": ({**base, "chat_id": 1002000000001}, "code", "chat_id"),
            "small group id": ({**base, "chat_id": -5000000001}, "code", "chat_id"),
            "boundary id": ({**base, "chat_id": -1000000000000}, "code", "chat_id"),
            "bool id": ({**base, "chat_id": True}, "schema", "chat_id"),
            "string id": ({**base, "chat_id": "-1002000000001"}, "schema", "chat_id"),
            "float id": ({**base, "chat_id": -1002000000001.0}, "schema", "chat_id"),
            "missing chat_id": (without("chat_id"), "schema", "chat_id"),
            "missing if_match": (without("if_match"), "schema", "if_match"),
            "null if_match": ({**base, "if_match": None}, "schema", "if_match"),
            "negative if_match": ({**base, "if_match": -1}, "schema", "if_match"),
            "bad person": ({**base, "person_id": "not-a-uuid"}, "code", "person_id"),
            "missing role": (without("role"), "code", "role"),
            "bad role": ({**base, "role": "admin"}, "schema", "role"),
            "role with unlink": ({**base, "chat_id": None}, "code", "role"),
            "long title": ({**base, "title": "x" * 201}, "code", "title"),
            "bad key": ({**base, "idempotency_key": "nope"}, "code", "idempotency_key"),
        }
        for name, (args, kind, needle) in cases.items():
            with self.subTest(case=name):
                result = await self.call("set_accompaniment_chat", args)
                self.assert_refused(result, "set_accompaniment_chat", kind, needle)
        self.assertEqual(self.api.requests, [])

    async def test_title_padding_is_cleaned_not_refused_by_raw_length(self) -> None:
        self.api.routes[SET_ROUTE] = (200, WRITE_OK)
        self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "title": " " * 600 + "A",
        }))
        self.assertEqual(self.api.requests[0]["body"]["title"], "A")

    async def test_title_with_long_padding_and_clean_length_200_is_sent_cleaned(self) -> None:
        self.api.routes[SET_ROUTE] = (200, WRITE_OK)
        padded = "\n".join(["x" * 100, " " * 1500, "y" * 99])
        self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "title": padded,
        }))
        self.assertEqual(self.api.requests[0]["body"]["title"], "x" * 100 + " " + "y" * 99)

    async def test_title_clean_length_201_is_refused_even_when_padded(self) -> None:
        padded = " " * 700 + "x" * 100 + " " * 700 + "y" * 101
        result = await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "title": padded,
        })
        self.assert_refused(result, "set_accompaniment_chat", "code", "title")
        self.assertEqual(self.api.requests, [])

    async def test_version_mismatch_keeps_details_version(self) -> None:
        self.api.routes[SET_ROUTE] = (412, {"error": {"code": "VERSION_MISMATCH", "message": "m", "details": {"version": 21}}})
        err = self.error(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "idempotency_key": IDEM,
        }))
        self.assertEqual(err["code"], "VERSION_MISMATCH")
        self.assertEqual(err["details"]["version"], 21)
        self.assertEqual(err["idempotency_key"], IDEM)

    async def test_title_of_200_chars_is_accepted(self) -> None:
        self.api.routes[SET_ROUTE] = (200, WRITE_OK)
        self.data(await self.call("set_accompaniment_chat", {
            "person_id": PID, "chat_id": CHAT, "role": "owner", "if_match": 6, "title": "x" * 200,
        }))
        self.assertEqual(len(self.api.requests[0]["body"]["title"]), 200)


class DescriptionTest(AccompanimentBase):
    async def tools(self) -> dict[str, Any]:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            return {t.name: t for t in (await session.list_tools()).tools}

    async def test_person_tools_say_chat_comes_only_from_field(self) -> None:
        tools = await self.tools()
        for name in ("get_person", "list_persons"):
            text = tools[name].description or ""
            with self.subTest(tool=name):
                for needle in ("accompaniment_chat", "status = active", "по имени", "conflict", "removed"):
                    self.assertIn(needle, text)

    async def test_person_tools_say_absent_key_is_switched_off_not_no_chat(self) -> None:
        tools = await self.tools()
        for name in ("get_person", "list_persons"):
            with self.subTest(tool=name):
                text = tools[name].description or ""
                self.assertIn("ключа в ответе нет – привязка чатов на сервере выключена", text)
                self.assertIn("не «чата нет»", text)

    async def test_lookup_description_says_bare_not_found_is_switched_off(self) -> None:
        text = (await self.tools())["get_accompaniment_chat"].description or ""
        self.assertIn("ACCOMPANIMENT_CHAT_NOT_FOUND", text)
        self.assertIn("NOT_FOUND без префикса – привязка чатов выключена", text)

    async def test_new_tools_metadata(self) -> None:
        tools = await self.tools()
        read = tools["get_accompaniment_chat"]
        assert read.annotations is not None
        self.assertTrue(read.annotations.readOnlyHint)
        write = tools["set_accompaniment_chat"]
        assert write.annotations is not None
        self.assertFalse(write.annotations.readOnlyHint)
        schema = write.inputSchema
        self.assertEqual(set(schema["properties"]), {"person_id", "chat_id", "role", "if_match", "title", "idempotency_key"})
        self.assertEqual(set(schema["required"]), {"person_id", "chat_id", "if_match"})
        self.assertIn("accompaniment_chat", write.description or "")
        json.dumps(schema)


OTHER_CHAT_OWNER = "6f1c2a3b-0000-4000-8000-0000000000dd"

if __name__ == "__main__":
    unittest.main()
