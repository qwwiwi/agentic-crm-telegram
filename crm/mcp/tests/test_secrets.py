"""No secret leaves through an error, the unknown outcome of a lost write, validators."""

import json
import logging
from typing import Any
from unittest import mock

import httpx
from mcp.types import CallToolResult

from test_agents import AGENTS, ISSUED_KEY, AgentsBase, err_body
from test_get_person import KEY

ISSUE = f"POST {AGENTS}/sales-agent/keys"
# Shaped like a real key (backend: "crmkey_" + token_urlsafe(32)), with the url-safe "-" and "_" in the tail.
OTHER_KEY = "crmkey_" + "Ab3-_x9" * 6 + "Zq"
GOOD_ISSUE = {"name": "sales-agent", "scopes": ["crm:read"]}
TIMEOUT = httpx.ReadTimeout("slow")


class ErrorSecretsTest(AgentsBase):
    """Whatever the server echoes back, neither the serialized error nor the logs carry a key."""

    async def failing_call(self, tool: str, args: dict[str, Any]) -> tuple[CallToolResult, str]:
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")  # assertLogs needs one record to exist
            result = await self.call(tool, args)
        self.assertTrue(result.isError)
        return result, "\n".join(logs.output)

    def assert_clean(self, result: CallToolResult, logs: str, *secrets: str) -> None:
        dumped = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
        for secret in (KEY, *secrets):
            self.assertNotIn(secret, dumped)
            self.assertNotIn(secret, logs)
            self.assertNotIn(secret[len("crmkey_"):], dumped)  # not even the tail

    async def test_issued_key_in_the_message_is_redacted_from_the_whole_error(self) -> None:
        self.api.routes[ISSUE] = (409, {"error": {"code": "KEY_NAME_TAKEN", "message": f"taken {ISSUED_KEY}"}})
        result, logs = await self.failing_call("issue_agent_key", GOOD_ISSUE)
        self.assert_clean(result, logs, ISSUED_KEY)
        error = self.error(result)
        self.assertEqual(error["code"], "KEY_NAME_TAKEN")
        self.assertIn("taken", error["message"])

    async def test_keys_nested_in_details_are_redacted(self) -> None:
        details = {
            "hint": f"see {OTHER_KEY}.",
            "rows": [{"deep": [{"k": f"key={ISSUED_KEY};"}], "n": 3, "ok": True, "none": None}],
            "own": f"Bearer {KEY}",
            ISSUED_KEY: "as a dict key",
        }
        self.api.routes[ISSUE] = (422, err_body("SCOPES_INVALID", details))
        result, logs = await self.failing_call("issue_agent_key", GOOD_ISSUE)
        self.assert_clean(result, logs, ISSUED_KEY, OTHER_KEY)
        error = self.error(result)
        # Only the secrets go: the structure and the plain values stay for the agent.
        self.assertEqual(error["details"]["rows"][0]["n"], 3)
        self.assertIs(error["details"]["rows"][0]["ok"], True)
        self.assertIsNone(error["details"]["rows"][0]["none"])
        self.assertIn("see ", error["details"]["hint"])

    async def test_every_tool_family_passes_the_same_choke_point(self) -> None:
        body = err_body("VALIDATION_ERROR", {"echo": [ISSUED_KEY, {"k": KEY}]})
        body["error"]["message"] = f"bad {ISSUED_KEY} / {KEY}"
        self.api.routes[f"GET {AGENTS}/sales-agent"] = (422, body)
        self.api.routes["GET /crm/v1/persons"] = (422, body)
        self.api.routes["POST /crm/v1/persons/6f1c2a3b-0000-4000-8000-000000000001/notes"] = (422, body)
        cases = {
            "agents": ("get_agent", {"name": "sales-agent"}),
            "reads": ("list_persons", {}),
            "writes": ("add_note", {"person_id": "6f1c2a3b-0000-4000-8000-000000000001", "body": "x"}),
        }
        for label, (tool, args) in cases.items():
            with self.subTest(label):
                result, logs = await self.failing_call(tool, args)
                self.assert_clean(result, logs, ISSUED_KEY)

    async def test_success_path_shows_the_issued_key_exactly_once_and_nowhere_else(self) -> None:
        issued = {
            "agent": "sales-agent", "key_name": "sales-agent-2", "key": ISSUED_KEY, "sha256_prefix": "0a1b2c3d",
            "scopes": ["crm:read"], "issued_at": "2026-11-09T12:00:00Z", "expires_at": None, "note": None,
        }
        self.api.routes[ISSUE] = (201, issued)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")
            data = self.data(await self.call("issue_agent_key", GOOD_ISSUE))
        self.assertEqual(data["key"], ISSUED_KEY)
        self.assertNotIn(ISSUED_KEY, json.dumps({k: v for k, v in data.items() if k != "key"}))
        self.assertNotIn(ISSUED_KEY, "\n".join(logs.output))
        # The error path never carries it: a later failure of the same tool is clean.
        self.api.routes[ISSUE] = (409, err_body("KEY_NAME_TAKEN"))
        result, error_logs = await self.failing_call("issue_agent_key", GOOD_ISSUE)
        self.assert_clean(result, error_logs, ISSUED_KEY)


class LostWriteTest(AgentsBase):
    """After a timeout or a network failure the outcome of a write is unknown; nothing says «repeat the call»."""

    async def lost(self, tool: str, args: dict[str, Any], exc: Exception = TIMEOUT) -> dict[str, Any]:
        with mock.patch("httpx.AsyncClient.request", side_effect=exc):
            return self.error(await self.call(tool, args))

    async def test_issue_says_the_outcome_is_unknown_in_message_and_hint(self) -> None:
        for exc in (TIMEOUT, httpx.ConnectError("down")):
            with self.subTest(type(exc).__name__):
                error = await self.lost("issue_agent_key", GOOD_ISSUE, exc)
                for field in ("message", "hint"):
                    text = error[field]
                    self.assertIn("неизвестен", text, field)
                    self.assertIn("ещё один ключ", text, field)
                    self.assertIn("get_agent", text, field)
                    self.assertNotIn("repeat the call", text.lower(), field)
                    self.assertNotIn("повтори вызов", text.lower(), field)

    async def test_registry_writes_say_check_first_never_repeat_the_call(self) -> None:
        cases = {
            "create_agent": {"name": "sales-agent", "owner": "owner", "host": "server", "purpose": "dm"},
            "update_agent": {"name": "sales-agent", "fields": {"status": "paused"}},
            "revoke_agent_key": {"name": "sales-agent", "key_name": "sales-agent"},
            "set_agent_assignment": {"name": "sales-agent", "skills": [], "rules": [], "overrides": {}},
        }
        for tool, args in cases.items():
            with self.subTest(tool):
                error = await self.lost(tool, args)
                for field in ("message", "hint"):
                    text = error[field].lower()
                    self.assertIn("неизвестен", text, field)
                    self.assertIn("get_agent", text, field)
                    self.assertNotIn("repeat the call", text, field)
                    self.assertNotIn("повтори весь вызов", text, field)

    async def test_f3_write_message_does_not_say_repeat_the_call(self) -> None:
        error = await self.lost("add_note", {"person_id": "6f1c2a3b-0000-4000-8000-000000000001", "body": "x"})
        self.assertNotIn("repeat the call", error["message"].lower())
        self.assertIn("idempotency_key", error["hint"])  # the writes are safe to repeat with the same key


class ValidatorsTest(AgentsBase):
    """The names and the metric timestamps are checked the way the backend does."""

    async def test_agent_and_key_names_are_full_matched(self) -> None:
        for tool, args in (
            ("get_agent", {"name": "sales-agent\n"}),
            ("agent_metrics", {"name": "sales-agent\n"}),
            ("issue_agent_key", {**GOOD_ISSUE, "name": "sales-agent\n"}),
            ("issue_agent_key", {**GOOD_ISSUE, "key_name": "sales-agent-2\n"}),
            ("revoke_agent_key", {"name": "sales-agent", "key_name": "sales-agent\n"}),
        ):
            with self.subTest(tool, args=args):
                self.assertEqual(self.error(await self.call(tool, args))["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_metric_timestamps_are_parsed_like_the_backend(self) -> None:
        # pydantic's AwareDatetime reads "1" as a unix time; the backend (datetime.fromisoformat) refuses it.
        for label, extra in (
            ("from 1", {"from": "1"}),
            ("to 2", {"to": "2"}),
            ("unix time", {"from": "1700000000"}),
            ("date only", {"from": "2026-11-09"}),
        ):
            with self.subTest(label):
                error = self.error(await self.call("agent_metrics", {"name": "sales-agent", **extra}))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_metric_timestamps_accept_what_the_backend_accepts(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent/metrics"] = (200, {"rows": []})
        self.data(await self.call("agent_metrics", {
            "name": "sales-agent", "from": "2026-11-02T00:00:00Z", "to": "2026-11-09T00:00:00+00:00",
        }))
        self.assertEqual(len(self.api.requests), 1)

