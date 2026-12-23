"""Offline tests for the agent tools: registry, metrics, keys, assignment (a fake CRM API over real HTTP)."""

import json
import logging
import unittest
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import httpx
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import Config
from crm_mcp.server import build_server
from test_get_person import KEY, FakeApi, start_fake

ISSUED_KEY = "crmkey_issuedk_" + "q" * 43
NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
AGENTS = "/crm/v1/agents"
CARD = {
    "name": "sales-agent", "owner": "owner", "host": "home-server", "purpose": "sales DMs", "status": "active",
    "created_at": "2026-11-01T10:00:00Z",
    "keys": [{"name": "sales-agent", "source": "table", "sha256_prefix": "ab12cd34", "scopes": ["crm:read"],
              "flags": {"read": True, "write": False, "contact": False, "founder": False},
              "issued_at": "2026-11-01T10:00:00Z", "expires_at": None, "revoked_at": None, "note": None,
              "state": "active"}],
    "assignment": {"skills": [{"name": "sales-dm", "version": "1.2.0"}], "rules": [], "overrides": {}},
}
# GET /agents/{name}: {agent, assignments (newest first), log (newest first)} (crm_agents_read).
AGENT_ANSWER = {"agent": CARD, "assignments": [], "log": []}
# GET /agents/{name}/metrics, as crm_agent_metrics builds it: {rows, unassigned, period, ...} with
# `excluded` and `auto_reopen` at the top level, `answered` a plain number, the shares as {n, of, share, low_data}.
ROW = {
    "agent": "sales-agent", "actor_kind": "agent", "baseline": False, "registered": True, "writes": 5,
    "response": {"answered": 3, "median_s": 120, "p90_s": 600, "unanswered": 1,
                 "within_sla": {"n": 3, "of": 4, "share": 0.75, "low_data": True}},
    "statuses": {"total": 2, "forward": 1, "back": 0, "close": 1, "auto_reopen": 0},
    "funnel": {"touched": 4, "form": {"n": 1, "of": 4, "share": 0.25, "low_data": True}},
    "debts": {"promises_open": 0, "promises_overdue": 0, "unanswered_over_10m": 0},
    "sends": {"sent": 4, "failed": 0},
    "replies_after_send": {"n": 1, "of": 4, "share": 0.25, "low_data": True, "people": 4},
    "antispam": {"total": 0, "by_rule": {}, "by_code": {}},
}
METRICS = {
    "rows": [ROW], "unassigned": {"unanswered": 0, "unanswered_over_10m": 0},
    "period": {"from": "2026-11-02T00:00:00Z", "to": "2026-11-09T00:00:00Z", "days": 7.0},
    "as_of": "2026-11-09T12:00:00Z", "agent": "sales-agent", "group_by": None, "sla_minutes": 10,
    "auto_reopen": 0, "excluded": {"backfilled": 0, "system": 2, "ai": 0},
}


def err_body(code: str, details: Any = None) -> dict[str, Any]:
    body: dict[str, Any] = {"error": {"code": code, "message": f"m {code}"}}
    if details is not None:
        body["error"]["details"] = details
    return body


class AgentsBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.httpd = start_fake(self.api)
        host, port = self.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)
        patcher = mock.patch("crm_mcp.agents._now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    async def call(self, tool: str, args: dict[str, Any], config: Config | None = None) -> CallToolResult:
        cfg = config or self.config
        server = build_server(lambda: cfg)
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool(tool, args)

    def data(self, result: CallToolResult) -> dict[str, Any]:
        self.assertFalse(result.isError, result.content)
        assert result.structuredContent is not None
        text = result.content[0].text  # type: ignore[union-attr]
        self.assertEqual(json.loads(text), result.structuredContent)
        return result.structuredContent

    def error(self, result: CallToolResult) -> dict[str, Any]:
        self.assertTrue(result.isError)
        dumped = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
        self.assertNotIn(KEY, dumped)
        assert result.structuredContent is not None
        return result.structuredContent["error"]

    def assert_no_http(self) -> None:
        self.assertEqual(self.api.requests, [], "a bad call must not reach HTTP")


class AgentReadsTest(AgentsBase):
    async def test_list_agents_happy_path(self) -> None:
        body = {"agents": [CARD], "unregistered_keys": [{"name": "old-env", "source": "env", "issued_at": None}]}
        self.api.routes[f"GET {AGENTS}"] = (200, body)
        data = self.data(await self.call("list_agents", {}))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("GET", AGENTS))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertIsNone(req["idempotency_key"])
        # Nulls are meaningful here (issued_at: null = env key): the answer is the server's JSON as is.
        self.assertEqual(data, body)

    async def test_list_agents_flag_off_reads_as_feature_off(self) -> None:
        # The fake answers an unknown route with the generic 404 envelope, like the CRM with its flags off.
        error = self.error(await self.call("list_agents", {}))
        self.assertEqual((error["code"], error["status"]), ("NOT_FOUND", 404))
        self.assertIn("выключен", error["hint"])

    async def test_get_agent_happy_path(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent"] = (200, AGENT_ANSWER)
        data = self.data(await self.call("get_agent", {"name": "sales-agent"}))
        self.assertEqual(self.api.requests[0]["path"], f"{AGENTS}/sales-agent")
        self.assertEqual(data["agent"]["keys"][0]["sha256_prefix"], "ab12cd34")
        self.assertEqual((data["assignments"], data["log"]), ([], []))

    async def test_get_agent_403_keeps_the_server_code(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent"] = (403, err_body("FORBIDDEN_SCOPE"))
        error = self.error(await self.call("get_agent", {"name": "sales-agent"}))
        self.assertEqual((error["code"], error["status"]), ("FORBIDDEN_SCOPE", 403))
        self.assertIn("crm:read", error["hint"])

    async def test_get_agent_bare_404_reads_as_feature_off(self) -> None:
        error = self.error(await self.call("get_agent", {"name": "ghost"}))
        self.assertEqual(error["status"], 404)
        self.assertIn("выключен", error["hint"])
        self.assertIn("list_agents", error["hint"])

    async def test_get_agent_bad_name_is_refused_before_http(self) -> None:
        for name in ("../model", "Sales-agent", "", "-x", "a" * 41, "a b", "a/b"):
            with self.subTest(name=name):
                error = self.error(await self.call("get_agent", {"name": name}))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_agent_metrics_happy_path_sends_period_and_group_by(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent/metrics"] = (200, METRICS)
        data = self.data(await self.call("agent_metrics", {
            "name": "sales-agent", "from": "2026-11-02T00:00:00Z", "to": "2026-11-09T00:00:00+03:00",
            "group_by": "skill_version",
        }))
        req = self.api.requests[0]
        self.assertEqual(req["path"], f"{AGENTS}/sales-agent/metrics")
        self.assertEqual(req["query"], {
            "from": "2026-11-02T00:00:00Z", "to": "2026-11-09T00:00:00+03:00", "group_by": "skill_version",
        })
        row = data["rows"][0]
        self.assertEqual(row["response"]["answered"], 3)
        self.assertIs(row["response"]["within_sla"]["low_data"], True)
        self.assertEqual((data["excluded"]["system"], data["auto_reopen"]), (2, 0))

    async def test_agent_metrics_without_period_sends_no_query(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent/metrics"] = (200, METRICS)
        self.data(await self.call("agent_metrics", {"name": "sales-agent"}))
        self.assertEqual(self.api.requests[0]["raw_query"], "")

    async def test_agent_metrics_local_validation_before_http(self) -> None:
        cases = {
            "name": {"name": "Bad Name"},
            "naive from": {"name": "sales-agent", "from": "2026-11-02T00:00:00"},
            "not a date": {"name": "sales-agent", "from": "yesterday"},
            "to before from": {"name": "sales-agent", "from": "2026-11-05T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
        }
        for label, args in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("agent_metrics", args))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_agent_metrics_period_over_90_days_is_refused_before_http_with_the_server_code(self) -> None:
        cases = {
            "91 days": {"name": "sales-agent", "from": "2026-08-01T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
            "from only, older than 90 days before now": {"name": "sales-agent", "from": "2026-08-01T00:00:00Z"},
        }
        for label, args in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("agent_metrics", args))
                self.assertEqual((error["code"], error["status"]), ("PERIOD_TOO_LONG", 422))
        self.assert_no_http()

    async def test_agent_metrics_exactly_90_days_is_allowed(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent/metrics"] = (200, METRICS)
        self.data(await self.call("agent_metrics", {
            "name": "sales-agent", "from": "2026-08-01T00:00:00Z", "to": "2026-10-30T00:00:00Z",
        }))
        self.assertEqual(len(self.api.requests), 1)

    async def test_agent_metrics_server_period_error_is_surfaced(self) -> None:
        self.api.routes[f"GET {AGENTS}/sales-agent/metrics"] = (422, err_body("PERIOD_TOO_LONG"))
        error = self.error(await self.call("agent_metrics", {"name": "sales-agent"}))
        self.assertEqual((error["code"], error["status"]), ("PERIOD_TOO_LONG", 422))
        self.assertIn("90", error["hint"])

    async def test_all_agents_metrics_happy_path(self) -> None:
        body = {**METRICS, "agent": None}
        self.api.routes[f"GET {AGENTS}:metrics"] = (200, body)
        data = self.data(await self.call("all_agents_metrics", {"from": "2026-11-02T00:00:00Z"}))
        req = self.api.requests[0]
        self.assertEqual(req["path"], f"{AGENTS}:metrics")
        self.assertEqual(req["query"], {"from": "2026-11-02T00:00:00Z"})
        self.assertEqual(data, body)

    async def test_all_agents_metrics_group_by_skill_version_is_forwarded(self) -> None:
        body = {**METRICS, "agent": None}
        self.api.routes[f"GET {AGENTS}:metrics"] = (200, body)
        data = self.data(await self.call("all_agents_metrics", {
            "from": "2026-11-02T00:00:00Z", "group_by": "skill_version",
        }))
        req = self.api.requests[0]
        self.assertEqual(req["path"], f"{AGENTS}:metrics")
        self.assertEqual(req["query"], {"from": "2026-11-02T00:00:00Z", "group_by": "skill_version"})
        self.assertEqual(data, body)

    async def test_all_agents_metrics_group_by_alone_and_default_unchanged(self) -> None:
        self.api.routes[f"GET {AGENTS}:metrics"] = (200, {"rows": []})
        self.data(await self.call("all_agents_metrics", {"group_by": "skill_version"}))
        self.data(await self.call("all_agents_metrics", {}))
        self.assertEqual(self.api.requests[0]["query"], {"group_by": "skill_version"})
        self.assertEqual(self.api.requests[1]["raw_query"], "")

    async def test_all_agents_metrics_unknown_group_by_is_refused_before_http(self) -> None:
        result = await self.call("all_agents_metrics", {"group_by": "agent"})
        self.assertTrue(result.isError)
        self.assert_no_http()

    async def test_all_agents_metrics_401_is_surfaced(self) -> None:
        self.api.routes[f"GET {AGENTS}:metrics"] = (401, err_body("KEY_REVOKED"))
        error = self.error(await self.call("all_agents_metrics", {}))
        self.assertEqual((error["code"], error["status"]), ("KEY_REVOKED", 401))

    async def test_metrics_schema_names_the_parameter_from(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        for tool in ("agent_metrics", "all_agents_metrics"):
            props = tools[tool].inputSchema["properties"]
            self.assertIn("from", props, tool)
            self.assertNotIn("from_", props, tool)
            self.assertIn("to", props, tool)

    async def test_all_agents_metrics_period_over_90_days_before_http(self) -> None:
        error = self.error(await self.call("all_agents_metrics", {
            "from": "2026-01-01T00:00:00Z", "to": "2026-11-01T00:00:00Z",
        }))
        self.assertEqual(error["code"], "PERIOD_TOO_LONG")
        self.assert_no_http()


class AgentRegistryWritesTest(AgentsBase):
    async def test_create_agent_happy_path(self) -> None:
        created = {**CARD, "name": "marketing-agent", "keys": [], "assignment": None}
        self.api.routes[f"POST {AGENTS}"] = (201, created)
        data = self.data(await self.call("create_agent", {
            "name": "marketing-agent", "owner": "owner", "host": "home-server", "purpose": "marketing",
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", AGENTS))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertEqual(req["body"], {"name": "marketing-agent", "owner": "owner", "host": "home-server", "purpose": "marketing"})
        # These routes take no Idempotency-Key: a stored answer must never replay.
        self.assertIsNone(req["idempotency_key"])
        self.assertEqual(data["name"], "marketing-agent")
        self.assertNotIn("replayed", data)

    async def test_create_agent_409_agent_exists_is_surfaced(self) -> None:
        self.api.routes[f"POST {AGENTS}"] = (409, err_body("AGENT_EXISTS"))
        error = self.error(await self.call("create_agent", {
            "name": "sales-agent", "owner": "owner", "host": "home-server", "purpose": "sales",
        }))
        self.assertEqual((error["code"], error["status"]), ("AGENT_EXISTS", 409))
        self.assertIn("get_agent", error["hint"])

    async def test_create_agent_403_without_founder_scope(self) -> None:
        self.api.routes[f"POST {AGENTS}"] = (403, err_body("FORBIDDEN_SCOPE"))
        error = self.error(await self.call("create_agent", {
            "name": "x1", "owner": "owner", "host": "h", "purpose": "p",
        }))
        self.assertEqual((error["code"], error["status"]), ("FORBIDDEN_SCOPE", 403))
        self.assertIn("crm:founder", error["hint"])

    async def test_create_agent_write_flag_off_reads_as_feature_off(self) -> None:
        error = self.error(await self.call("create_agent", {
            "name": "x1", "owner": "owner", "host": "h", "purpose": "p",
        }))
        self.assertEqual(error["status"], 404)
        self.assertIn("выключен", error["hint"])

    async def test_create_agent_local_validation_before_http(self) -> None:
        good = {"name": "x1", "owner": "owner", "host": "h", "purpose": "p"}
        cases = {
            "uppercase name": {**good, "name": "Sales-agent"},
            "name too long": {**good, "name": "a" * 41},
            "path name": {**good, "name": "../keys"},
            "founder is the baseline row": {**good, "name": "founder"},
            "purpose 201 chars": {**good, "purpose": "x" * 201},
            "blank purpose": {**good, "purpose": "   "},
            "blank owner": {**good, "owner": ""},
            "blank host": {**good, "host": " "},
        }
        for label, args in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("create_agent", args))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_create_agent_purpose_of_200_chars_is_allowed(self) -> None:
        self.api.routes[f"POST {AGENTS}"] = (201, CARD)
        self.data(await self.call("create_agent", {
            "name": "a" * 40, "owner": "owner", "host": "h", "purpose": "x" * 200,
        }))
        self.assertEqual(len(self.api.requests), 1)

    async def test_update_agent_happy_path(self) -> None:
        self.api.routes[f"PATCH {AGENTS}/sales-agent"] = (200, {**CARD, "status": "paused"})
        data = self.data(await self.call("update_agent", {
            "name": "sales-agent", "fields": {"status": "paused", "purpose": "sales, paused for the holidays"},
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("PATCH", f"{AGENTS}/sales-agent"))
        self.assertEqual(req["body"], {"status": "paused", "purpose": "sales, paused for the holidays"})
        self.assertIsNone(req["idempotency_key"])
        self.assertEqual(data["status"], "paused")

    async def test_update_agent_404_unknown_agent(self) -> None:
        self.api.routes[f"PATCH {AGENTS}/ghost"] = (404, err_body("AGENT_NOT_FOUND"))
        error = self.error(await self.call("update_agent", {"name": "ghost", "fields": {"owner": "owner"}}))
        # A server code other than the bare NOT_FOUND keeps its own meaning: it is not «feature off».
        self.assertEqual((error["code"], error["status"]), ("AGENT_NOT_FOUND", 404))
        self.assertNotIn("выключен", error.get("hint", ""))

    async def test_update_agent_local_validation_before_http(self) -> None:
        cases = {
            "bad name": {"name": "Bad", "fields": {"owner": "x"}},
            "empty fields": {"name": "sales-agent", "fields": {}},
            "status outside the enum": {"name": "sales-agent", "fields": {"status": "deleted"}},
            "unknown field": {"name": "sales-agent", "fields": {"name": "other"}},
            "purpose over 200": {"name": "sales-agent", "fields": {"purpose": "x" * 201}},
            "blank owner": {"name": "sales-agent", "fields": {"owner": " "}},
            "status not a string": {"name": "sales-agent", "fields": {"status": 1}},
        }
        for label, args in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("update_agent", args))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_update_agent_retired_status_is_allowed(self) -> None:
        self.api.routes[f"PATCH {AGENTS}/sales-agent"] = (200, {**CARD, "status": "retired"})
        self.data(await self.call("update_agent", {"name": "sales-agent", "fields": {"status": "retired"}}))
        self.assertEqual(self.api.requests[0]["body"], {"status": "retired"})

    async def test_update_agent_can_clear_owner_host_and_purpose(self) -> None:
        # The backend's AgentUpdateRequest takes null for owner / host / purpose and "" for purpose; PATCH keeps
        # every field that was sent explicitly, so null clears it.
        self.api.routes[f"PATCH {AGENTS}/sales-agent"] = (200, CARD)
        cases = {
            "owner null": {"owner": None},
            "host null": {"host": None},
            "purpose null": {"purpose": None},
            "purpose empty": {"purpose": ""},
            "all three": {"owner": None, "host": None, "purpose": None},
            "clear and set": {"owner": None, "status": "paused"},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                self.api.requests.clear()
                self.data(await self.call("update_agent", {"name": "sales-agent", "fields": fields}))
                self.assertEqual(self.api.requests[0]["body"], fields)

    async def test_update_agent_field_limits_mirror_the_backend(self) -> None:
        self.api.routes[f"PATCH {AGENTS}/sales-agent"] = (200, CARD)
        for fields in ({"owner": "o" * 80}, {"host": "h" * 120}, {"purpose": "p" * 200}):
            with self.subTest(allowed=list(fields)):
                self.data(await self.call("update_agent", {"name": "sales-agent", "fields": fields}))
        self.assertEqual(len(self.api.requests), 3)
        self.api.requests.clear()
        cases = {
            "owner over 80": {"owner": "o" * 81},
            "host over 120": {"host": "h" * 121},
            "purpose over 200": {"purpose": "p" * 201},
            "owner empty": {"owner": ""},
            "host empty": {"host": ""},
            "owner blank": {"owner": "  "},
            "owner not a string": {"owner": 5},
            "purpose not a string": {"purpose": 5},
            "status null": {"status": None},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("update_agent", {"name": "sales-agent", "fields": fields}))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_retirement_texts_say_it_revokes_table_keys_only(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            init = await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
        for text in (tools["update_agent"].description, tools["revoke_agent_key"].description, init.instructions):
            with self.subTest(text[:40]):
                self.assertIn("CRM_KEYS", text)
        self.assertIn("только ключи из таблицы", tools["update_agent"].description)
        self.assertIn("source env", tools["update_agent"].description)
        # The backend reads the revoked row (the tombstone) at every CRM_WRITE value: a revoked env key stays revoked.
        for text in (tools["update_agent"].description, tools["revoke_agent_key"].description):
            with self.subTest("tombstone " + text[:30]):
                self.assertIn("при любом CRM_WRITE", text)
                self.assertNotIn("снова работает", text)

    async def test_update_agent_description_says_null_clears(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        self.assertIn("null", tools["update_agent"].description)
        self.assertIn("retired", tools["update_agent"].description)


class AgentKeysTest(AgentsBase):
    ISSUE = f"POST {AGENTS}/sales-agent/keys"
    ISSUED = {
        "agent": "sales-agent", "key_name": "sales-agent-2", "key": ISSUED_KEY, "sha256_prefix": "0a1b2c3d",
        "scopes": ["crm:read", "crm:write"], "issued_at": "2026-11-09T12:00:00Z", "expires_at": None,
        "note": None, "state": "active",
    }

    async def test_issue_agent_key_happy_path_returns_the_key_once(self) -> None:
        self.api.routes[self.ISSUE] = (201, self.ISSUED)
        data = self.data(await self.call("issue_agent_key", {
            "name": "sales-agent", "scopes": ["crm:read", "crm:write", "crm:read"], "key_name": "sales-agent-2",
            "expires_at": "2026-12-31T00:00:00Z", "note": "second host",
        }))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", f"{AGENTS}/sales-agent/keys"))
        self.assertEqual(req["body"], {
            "scopes": ["crm:read", "crm:write"], "key_name": "sales-agent-2",
            "expires_at": "2026-12-31T00:00:00Z", "note": "second host",
        })
        self.assertIsNone(req["idempotency_key"])
        self.assertEqual(data["key"], ISSUED_KEY)
        self.assertEqual(data["sha256_prefix"], "0a1b2c3d")

    async def test_issue_agent_key_minimal_body(self) -> None:
        self.api.routes[self.ISSUE] = (201, self.ISSUED)
        self.data(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:contact"]}))
        self.assertEqual(self.api.requests[0]["body"], {"scopes": ["crm:contact"]})

    async def test_issued_key_never_reaches_the_logs(self) -> None:
        self.api.routes[self.ISSUE] = (201, self.ISSUED)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")  # assertLogs needs one record to exist
            data = self.data(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        self.assertEqual(data["key"], ISSUED_KEY)
        self.assertNotIn(ISSUED_KEY, "\n".join(logs.output))
        self.assertNotIn(KEY, "\n".join(logs.output))

    async def test_issued_key_never_reaches_the_logs_on_an_error(self) -> None:
        self.api.routes[self.ISSUE] = (409, {"error": {"code": "KEY_NAME_TAKEN", "message": f"taken {ISSUED_KEY}"}})
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("probe").debug("start")
            error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        self.assertEqual(error["code"], "KEY_NAME_TAKEN")
        self.assertNotIn(ISSUED_KEY, "\n".join(logs.output))

    async def test_issue_is_not_retried_on_a_5xx(self) -> None:
        self.api.routes[self.ISSUE] = (503, err_body("CRM_UNAVAILABLE"))
        error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        self.assertEqual(len(self.api.requests), 1)
        self.assertEqual(error["code"], "CRM_UNAVAILABLE")
        # The generic hint says «repeat the call»; for an issue it must say the opposite.
        self.assertIn("НЕ повторяй", error["hint"])
        self.assertIn("get_agent", error["hint"])

    async def test_issue_is_not_retried_on_a_timeout(self) -> None:
        with mock.patch("httpx.AsyncClient.request", side_effect=httpx.ReadTimeout("slow")) as request:
            error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        self.assertEqual(request.call_count, 1)
        self.assertEqual(error["code"], "CRM_UNAVAILABLE")
        self.assertIn("НЕ повторяй", error["hint"])

    async def test_issue_answer_without_a_key_is_a_bad_response(self) -> None:
        self.api.routes[self.ISSUE] = (201, {k: v for k, v in self.ISSUED.items() if k != "key"})
        error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        self.assertEqual(error["code"], "BAD_RESPONSE")
        self.assertIn("НЕ повторяй", error["hint"])
        self.assertEqual(len(self.api.requests), 1)

    async def test_issue_server_errors_are_surfaced_with_their_codes(self) -> None:
        cases = (
            (401, "KEY_EXPIRED"), (403, "FORBIDDEN_SCOPE"), (404, "AGENT_NOT_FOUND"), (409, "KEY_NAME_TAKEN"),
            (422, "SCOPES_INVALID"),
        )
        for status, code in cases:
            with self.subTest(code):
                self.api.routes[self.ISSUE] = (status, err_body(code))
                error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
                self.assertEqual((error["code"], error["status"]), (code, status))
        self.assertEqual(len(self.api.requests), len(cases))

    async def test_scopes_invalid_hint_names_lookup_agent_scopes_and_server_authority(self) -> None:
        self.api.routes[self.ISSUE] = (422, err_body("SCOPES_INVALID"))
        error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
        hint = error["hint"]
        for scope in ("crm:read", "crm:write", "crm:contact", "crm:lookup", "agent:notes:write"):
            with self.subTest(scope):
                self.assertIn(scope, hint)
        self.assertIn("crm:founder", hint)
        self.assertIn("сервер", hint)

    async def test_issue_local_validation_before_http(self) -> None:
        good = {"name": "sales-agent", "scopes": ["crm:read"]}
        cases = {
            "bad agent name": {**good, "name": "Sales-agent"},
            "path agent name": {**good, "name": "../x"},
            "bad key name": {**good, "key_name": "Bad Name"},
            "key name too long": {**good, "key_name": "k" * 41},
            "naive expires_at": {**good, "expires_at": "2026-12-31T00:00:00"},
            "expires_at in the past": {**good, "expires_at": "2026-01-01T00:00:00Z"},
            "blank note": {**good, "note": "  "},
        }
        for label, args in cases.items():
            with self.subTest(label):
                error = self.error(await self.call("issue_agent_key", args))
                self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_issue_scope_refusals_carry_the_server_codes_before_http(self) -> None:
        good = {"name": "sales-agent", "scopes": ["crm:read"]}
        cases = {
            "crm:founder": ({**good, "scopes": ["crm:read", "crm:founder"]}, "SCOPE_NOT_ISSUABLE"),
            "only crm:founder": ({**good, "scopes": ["crm:founder"]}, "SCOPE_NOT_ISSUABLE"),
            "no scopes": ({**good, "scopes": []}, "SCOPES_INVALID"),
            "unknown scope": ({**good, "scopes": ["crm:admin"]}, "SCOPES_INVALID"),
            "agent scope": ({**good, "scopes": ["agent:run"]}, "SCOPES_INVALID"),
        }
        for label, (args, code) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.error(await self.call("issue_agent_key", args))["code"], code)
        self.assert_no_http()

    async def test_issue_accepts_every_known_non_founder_scope(self) -> None:
        # The founder delegates any known non-founder scope: crm:*, crm:lookup and the agent:<name>:<verb> scopes
        # of the background agents (backend crm_keys.SCOPES minus crm:founder).
        self.api.routes[self.ISSUE] = (201, self.ISSUED)
        accepted = (
            ["crm:read"], ["crm:write"], ["crm:contact"], ["crm:lookup"],
            ["agent:dm-archive:write"], ["agent:dm-archive:read"], ["agent:dm-events:write"],
            ["agent:notes:write"], ["crm:lookup", "agent:notes:write"],
            ["crm:read", "crm:write", "crm:contact", "crm:lookup", "agent:notes:write"],
        )
        for scopes in accepted:
            with self.subTest(scopes=scopes):
                self.api.requests.clear()
                self.data(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": scopes}))
                self.assertEqual(self.api.requests[0]["body"], {"scopes": scopes})

    async def test_issue_refuses_founder_and_unknown_scopes_before_http(self) -> None:
        refused = (
            ["crm:founder"], ["crm:lookup", "crm:founder"], ["crm:admin"], ["crm:"], ["CRM:READ"], ["crm:read "],
            ["crm:lookup", "crm:nope"], ["agent:run"], ["agent:"], ["agent::write"], ["agent:tags:"],
            ["agent:Notes:write"], ["agent:notes:write:x"], ["agent:tags:write"], ["agent:../x:read"], ["read"], [""],
        )
        for scopes in refused:
            with self.subTest(scopes=scopes):
                error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": scopes}))
                # The server checks unknown scopes first, then crm:founder.
                only_founder = "crm:founder" in scopes and set(scopes) <= {"crm:founder", "crm:lookup"}
                self.assertEqual(error["code"], "SCOPE_NOT_ISSUABLE" if only_founder else "SCOPES_INVALID")
        self.assert_no_http()

    async def test_issue_description_names_the_scope_ceiling(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        text = tools["issue_agent_key"].description
        for needle in ("crm:lookup", "agent:", "crm:founder"):
            self.assertIn(needle, text)

    async def test_issue_scope_of_the_wrong_type_is_a_schema_error_before_http(self) -> None:
        result = await self.call("issue_agent_key", {"name": "sales-agent", "scopes": [1]})
        self.assertTrue(result.isError)
        self.assert_no_http()

    async def test_issue_founder_refusal_names_the_scope(self) -> None:
        error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:founder"]}))
        self.assertIn("crm:founder", error["message"])

    async def test_revoke_agent_key_happy_path(self) -> None:
        route = f"POST {AGENTS}/sales-agent/keys/sales-agent-2/revoke"
        revoked = {"agent": "sales-agent", "key_name": "sales-agent-2", "changed": True, "revoked_at": "2026-11-09T12:01:00Z"}
        self.api.routes[route] = (200, revoked)
        data = self.data(await self.call("revoke_agent_key", {"name": "sales-agent", "key_name": "sales-agent-2"}))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("POST", f"{AGENTS}/sales-agent/keys/sales-agent-2/revoke"))
        self.assertIsNone(req["idempotency_key"])
        self.assertIsNone(req["body"])
        self.assertIs(data["changed"], True)
        # A repeat answers changed: false and is not an error.
        self.api.routes[route] = (200, {**revoked, "changed": False})
        self.assertIs(self.data(await self.call("revoke_agent_key", {"name": "sales-agent", "key_name": "sales-agent-2"}))["changed"], False)

    async def test_revoke_agent_key_404_and_403_are_surfaced(self) -> None:
        route = f"POST {AGENTS}/sales-agent/keys/gone/revoke"
        for status, code in ((404, "KEY_NOT_FOUND"), (403, "FORBIDDEN_SCOPE")):
            with self.subTest(code):
                self.api.routes[route] = (status, err_body(code))
                error = self.error(await self.call("revoke_agent_key", {"name": "sales-agent", "key_name": "gone"}))
                self.assertEqual((error["code"], error["status"]), (code, status))

    async def test_revoke_agent_key_local_validation_before_http(self) -> None:
        cases = (
            {"name": "Sales-agent", "key_name": "k"},
            {"name": "sales-agent", "key_name": "../revoke"},
            {"name": "sales-agent", "key_name": ""},
            {"name": "sales-agent", "key_name": "k" * 41},
        )
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(self.error(await self.call("revoke_agent_key", args))["code"], "VALIDATION_ERROR")
        self.assert_no_http()


class AgentAssignmentTest(AgentsBase):
    ROUTE = f"PUT {AGENTS}/sales-agent/assignment"
    GOOD = {
        "name": "sales-agent",
        "skills": [{"name": "sales-dm", "version": "1.2.0"}, {"name": "demo-skill", "version": "a1b2c3d"}],
        "rules": [{"ref": "rules/sales.md"}, {"ref": "rules/offers/extra.yaml", "version": "9f8e7d6"}],
        "overrides": {"window_start": "11:00", "reply_within_minutes": 5},
    }

    async def test_set_agent_assignment_happy_path(self) -> None:
        stored = {"agent": "sales-agent", "skill_version": "demo-skill@a1b2c3d,sales-dm@1.2.0", **self.GOOD}
        self.api.routes[self.ROUTE] = (200, stored)
        data = self.data(await self.call("set_agent_assignment", self.GOOD))
        req = self.api.requests[0]
        self.assertEqual((req["method"], req["path"]), ("PUT", f"{AGENTS}/sales-agent/assignment"))
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertIsNone(req["idempotency_key"])
        self.assertEqual(req["body"], {k: v for k, v in self.GOOD.items() if k != "name"})
        self.assertEqual(data["skill_version"], "demo-skill@a1b2c3d,sales-dm@1.2.0")

    async def test_set_agent_assignment_can_clear_everything(self) -> None:
        self.api.routes[self.ROUTE] = (200, {"agent": "sales-agent"})
        self.data(await self.call("set_agent_assignment", {"name": "sales-agent", "skills": [], "rules": [], "overrides": {}}))
        self.assertEqual(self.api.requests[0]["body"], {"skills": [], "rules": [], "overrides": {}})

    async def test_set_agent_assignment_server_errors_are_surfaced(self) -> None:
        cases = (
            (403, "FORBIDDEN_SCOPE", None), (404, "AGENT_NOT_FOUND", None),
            (422, "OVERRIDE_WIDENS", {"field": "window_start"}),
        )
        for status, code, details in cases:
            with self.subTest(code):
                self.api.routes[self.ROUTE] = (status, err_body(code, details))
                error = self.error(await self.call("set_agent_assignment", self.GOOD))
                self.assertEqual((error["code"], error["status"]), (code, status))
                self.assertEqual(error.get("details"), details)
        self.assertIn("ужесточать", error["hint"])

    async def test_set_agent_assignment_flag_off_reads_as_feature_off(self) -> None:
        self.assertIn("выключен", self.error(await self.call("set_agent_assignment", self.GOOD))["hint"])

    async def test_set_agent_assignment_local_validation_before_http(self) -> None:
        def with_(**kw: Any) -> dict[str, Any]:
            return {**self.GOOD, **kw}

        cases = {
            "bad agent name": with_(name="Sales-agent"),
            "skill without version": with_(skills=[{"name": "sales-dm"}]),
            "skill without name": with_(skills=[{"version": "1"}]),
            "skill version over 40 chars": with_(skills=[{"name": "s", "version": "v" * 41}]),
            "skill version with a space": with_(skills=[{"name": "s", "version": "1 2"}]),
            "skill version starts with a dot": with_(skills=[{"name": "s", "version": ".1"}]),
            "skill with an extra field": with_(skills=[{"name": "s", "version": "1", "path": "/x"}]),
            "duplicate skill": with_(skills=[{"name": "s", "version": "1"}, {"name": "s", "version": "2"}]),
            "rule without ref": with_(rules=[{"version": "1"}]),
            "blank rule ref": with_(rules=[{"ref": " "}]),
            "rule with a bad version": with_(rules=[{"ref": "r", "version": "a b"}]),
        }
        for label, args in cases.items():
            with self.subTest(label):
                self.assertEqual(self.error(await self.call("set_agent_assignment", args))["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_set_agent_assignment_wrong_shapes_are_schema_errors_before_http(self) -> None:
        for patch in ({"skills": ["sales-dm"]}, {"overrides": ["window_start"]}, {"rules": "r"}):
            with self.subTest(patch=patch):
                self.assertTrue((await self.call("set_agent_assignment", {**self.GOOD, **patch})).isError)
        self.assert_no_http()

    async def test_set_agent_assignment_requires_all_three_parts(self) -> None:
        # PUT replaces the whole state: a forgotten `rules` must not silently wipe them.
        for missing in ("skills", "rules", "overrides"):
            with self.subTest(missing):
                args = {k: v for k, v in self.GOOD.items() if k != missing}
                self.assertTrue((await self.call("set_agent_assignment", args)).isError)
        self.assert_no_http()


class AgentOnboardingTest(AgentsBase):
    async def test_onboarding_create_issue_assign_read_metrics(self) -> None:
        """The recipe of the docs, every step through the MCP tools: create → key → assignment → card → metrics."""
        self.api.routes[f"POST {AGENTS}"] = (201, {**CARD, "name": "newbie", "keys": [], "assignment": None})
        self.api.routes[f"POST {AGENTS}/newbie/keys"] = (201, {"agent": "newbie", "key_name": "newbie", "key": ISSUED_KEY})
        self.api.routes[f"PUT {AGENTS}/newbie/assignment"] = (200, {"agent": "newbie", "skill_version": "sales-dm@1.2.0"})
        self.api.routes[f"GET {AGENTS}/newbie"] = (200, {**AGENT_ANSWER, "agent": {**CARD, "name": "newbie"}})
        self.api.routes[f"GET {AGENTS}/newbie/metrics"] = (200, {**METRICS, "agent": "newbie"})
        self.data(await self.call("create_agent", {"name": "newbie", "owner": "owner", "host": "h", "purpose": "p"}))
        issued = self.data(await self.call("issue_agent_key", {"name": "newbie", "scopes": ["crm:read", "crm:write"]}))
        self.assertEqual(issued["key"], ISSUED_KEY)
        self.data(await self.call("set_agent_assignment", {
            "name": "newbie", "skills": [{"name": "sales-dm", "version": "1.2.0"}], "rules": [], "overrides": {},
        }))
        self.data(await self.call("get_agent", {"name": "newbie"}))
        self.assertEqual(self.data(await self.call("agent_metrics", {"name": "newbie"}))["agent"], "newbie")
        self.assertEqual(
            [(r["method"], r["path"]) for r in self.api.requests],
            [("POST", AGENTS), ("POST", f"{AGENTS}/newbie/keys"), ("PUT", f"{AGENTS}/newbie/assignment"),
             ("GET", f"{AGENTS}/newbie"), ("GET", f"{AGENTS}/newbie/metrics")],
        )


class AgentToolListTest(AgentsBase):
    async def test_every_f8_tool_is_registered_and_the_writes_are_not_read_only(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        reads = {"list_agents", "get_agent", "agent_metrics", "all_agents_metrics"}
        writes = {"create_agent", "update_agent", "issue_agent_key", "revoke_agent_key", "set_agent_assignment"}
        self.assertTrue((reads | writes) <= set(tools))
        for name in reads:
            self.assertIs(tools[name].annotations.readOnlyHint, True, name)  # type: ignore[union-attr]
        for name in writes:
            self.assertIs(tools[name].annotations.readOnlyHint, False, name)  # type: ignore[union-attr]
        self.assertIs(tools["issue_agent_key"].annotations.idempotentHint, False)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
