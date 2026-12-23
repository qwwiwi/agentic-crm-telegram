"""Agent tools against the backend's own limits (crm/api/app/crm_agents.py, crm_keys.py)."""

import unittest
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session

from crm_mcp.server import build_server
from test_agents import AGENTS, ISSUED_KEY, AgentsBase, err_body

# crm_keys.SCOPES minus crm:founder (backend app/crm_keys.py).
BACKEND_AGENT_SCOPES = (
    "agent:dm-archive:write", "agent:dm-archive:read", "agent:dm-events:write", "agent:notes:write",
)


class ScopesLikeTheBackendTest(AgentsBase):
    ISSUE = f"POST {AGENTS}/sales-agent/keys"

    async def issue(self, scopes: list[str], **extra: Any) -> dict[str, Any]:
        return self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": scopes, **extra}))

    async def test_agent_scope_outside_the_backend_list_is_refused_before_http(self) -> None:
        for scope in ("agent:foo:bar", "agent:run:now", "agent:tags:read", "agent:notes:read", "agent:crm-csv:write"):
            with self.subTest(scope):
                error = await self.issue([scope])
                self.assertEqual(error["code"], "SCOPES_INVALID")
        self.assert_no_http()

    async def test_every_backend_agent_scope_is_accepted(self) -> None:
        self.api.routes[self.ISSUE] = (201, {"agent": "sales-agent", "key": ISSUED_KEY, "scopes": ["crm:read"]})
        for scope in BACKEND_AGENT_SCOPES:
            with self.subTest(scope):
                self.assertFalse((await self.call("issue_agent_key", {"name": "sales-agent", "scopes": [scope]})).isError)

    async def test_founder_scope_is_refused_with_the_server_code(self) -> None:
        for scopes in (["crm:founder"], ["crm:read", "crm:founder"]):
            with self.subTest(scopes):
                error = await self.issue(scopes)
                self.assertEqual((error["code"], error["status"]), ("SCOPE_NOT_ISSUABLE", 422))
        self.assert_no_http()

    async def test_empty_and_unknown_scopes_are_refused_with_the_server_code(self) -> None:
        for scopes in ([], ["crm:admin"], ["read"], [""], ["crm:read", "crm:nope"]):
            with self.subTest(scopes):
                error = await self.issue(scopes)
                self.assertEqual((error["code"], error["status"]), ("SCOPES_INVALID", 422))
        self.assert_no_http()

    async def test_more_than_20_scopes_is_refused_before_http(self) -> None:
        error = await self.issue(["crm:read"] * 21)
        self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_note_longer_than_200_is_refused_before_http(self) -> None:
        error = await self.issue(["crm:read"], note="n" * 201)
        self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assert_no_http()
        self.api.routes[self.ISSUE] = (201, {"agent": "sales-agent", "key": ISSUED_KEY})
        self.assertFalse((await self.call(
            "issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"], "note": "n" * 200})).isError)


class MetricsPeriodCodeTest(AgentsBase):
    async def test_period_over_90_days_uses_the_server_code(self) -> None:
        for tool, args in (
            ("agent_metrics", {"name": "sales-agent", "from": "2026-01-01T00:00:00Z", "to": "2026-11-01T00:00:00Z"}),
            ("all_agents_metrics", {"from": "2026-01-01T00:00:00Z"}),
        ):
            with self.subTest(tool):
                error = self.error(await self.call(tool, args))
                self.assertEqual((error["code"], error["status"]), ("PERIOD_TOO_LONG", 422))
        self.assert_no_http()


class RefusalHintsTest(AgentsBase):
    CASES = (
        ("AGENT_NOT_FOUND", 404, "list_agents"),
        ("AGENT_RETIRED", 409, "НЕ"),
        ("FOUNDER_KEY_NAME", 409, "имя"),
        ("FOUNDER_KEY_REQUIRED", 403, "владел"),
        ("SCOPE_NOT_ISSUABLE", 422, "crm:founder"),
        ("KEY_NOT_FOUND", 404, "get_agent"),
        ("KEY_EXISTS", 409, "get_agent"),
    )

    async def test_every_backend_refusal_has_a_hint(self) -> None:
        for code, status, needle in self.CASES:
            with self.subTest(code):
                self.api.routes[f"POST {AGENTS}/sales-agent/keys"] = (status, err_body(code))
                error = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))
                self.assertEqual(error["code"], code)
                self.assertIn(needle, error.get("hint", ""))

    async def test_a_bare_404_means_feature_off_and_agent_not_found_means_no_such_agent(self) -> None:
        bare = self.error(await self.call("get_agent", {"name": "ghost"}))
        self.assertIn("выключен", bare["hint"])
        self.assertNotIn("агента с таким именем нет", bare["hint"])
        self.api.routes[f"GET {AGENTS}/ghost"] = (404, err_body("AGENT_NOT_FOUND"))
        named = self.error(await self.call("get_agent", {"name": "ghost"}))
        self.assertEqual(named["code"], "AGENT_NOT_FOUND")
        self.assertNotIn("выключен", named["hint"])

    async def test_scopes_invalid_hint_lists_the_agent_scopes_of_the_backend(self) -> None:
        self.api.routes[f"POST {AGENTS}/sales-agent/keys"] = (422, err_body("SCOPES_INVALID"))
        hint = self.error(await self.call("issue_agent_key", {"name": "sales-agent", "scopes": ["crm:read"]}))["hint"]
        for scope in BACKEND_AGENT_SCOPES:
            self.assertIn(scope, hint)


class AssignmentLikeTheBackendTest(AgentsBase):
    GOOD: dict[str, Any] = {"name": "sales-agent", "skills": [{"name": "sales-dm", "version": "1"}], "rules": [],
                            "overrides": {}}

    async def refused(self, **patch: Any) -> dict[str, Any]:
        return self.error(await self.call("set_agent_assignment", {**self.GOOD, **patch}))

    async def test_skill_name_pattern(self) -> None:
        for name in ("Sales", "-x", "a/b", "a b", "s" * 65, "ü"):
            with self.subTest(name):
                self.assertEqual((await self.refused(skills=[{"name": name, "version": "1"}]))["code"],
                                 "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_skill_name_of_64_chars_is_allowed(self) -> None:
        self.api.routes[f"PUT {AGENTS}/sales-agent/assignment"] = (200, {"agent": "sales-agent"})
        result = await self.call("set_agent_assignment", {**self.GOOD, "skills": [{"name": "s" * 64, "version": "1"}]})
        self.assertFalse(result.isError)

    async def test_rule_ref_pattern(self) -> None:
        for ref in ("../x", "a..b", "/etc/passwd", "a b", "r" * 121, "-x", "a:b"):
            with self.subTest(ref):
                self.assertEqual((await self.refused(rules=[{"ref": ref}]))["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_rule_refs_of_the_repository_are_allowed(self) -> None:
        self.api.routes[f"PUT {AGENTS}/sales-agent/assignment"] = (200, {"agent": "sales-agent"})
        rules = [{"ref": "rules/sales.md"}, {"ref": "rules/offers/*.yaml"}, {"ref": "windows"}]
        self.assertFalse((await self.call("set_agent_assignment", {**self.GOOD, "rules": rules})).isError)

    async def test_list_sizes(self) -> None:
        skills = [{"name": f"s{i}", "version": "1"} for i in range(11)]
        rules = [{"ref": f"r{i}"} for i in range(21)]
        self.assertEqual((await self.refused(skills=skills))["code"], "VALIDATION_ERROR")
        self.assertEqual((await self.refused(rules=rules))["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_skill_stamp_longer_than_200_is_refused_before_http(self) -> None:
        # name@version,... of three skills: 3 * (60 + 1 + 10) + 2 commas = 215 > 200.
        skills = [{"name": c * 60, "version": "1" * 10} for c in "abc"]
        error = await self.refused(skills=skills)
        self.assertEqual(error["code"], "VALIDATION_ERROR")
        self.assertEqual(error["details"], {"field": "skills", "max_length": 200})
        self.assert_no_http()

    async def test_overrides_keys_types_and_ranges(self) -> None:
        bad = (
            {"nope": 1}, {"window_start": "9:00"}, {"window_start": "24:00"}, {"window_end": 1800},
            {"max_turns_per_silence": 0}, {"max_turns_per_silence": 6}, {"max_turns_per_silence": True},
            {"max_turns_per_silence": 1.5}, {"key_followups_per_day": 1001}, {"followup_after_hours": 721},
            {"followup_cooldown_days": 91}, {"reply_within_minutes": 0}, {"reply_within_minutes": 61},
            {"window_start": "18:00", "window_end": "10:00"},
        )
        for overrides in bad:
            with self.subTest(overrides):
                self.assertEqual((await self.refused(overrides=overrides))["code"], "VALIDATION_ERROR")
        self.assert_no_http()

    async def test_overrides_inside_the_ranges_are_sent(self) -> None:
        self.api.routes[f"PUT {AGENTS}/sales-agent/assignment"] = (200, {"agent": "sales-agent"})
        overrides = {"window_start": "11:00", "window_end": "17:30", "max_turns_per_silence": 2,
                     "key_followups_per_day": 20, "followup_after_hours": 48, "followup_cooldown_days": 7,
                     "reply_within_minutes": 10}
        self.assertFalse((await self.call("set_agent_assignment", {**self.GOOD, "overrides": overrides})).isError)
        self.assertEqual(self.api.requests[0]["body"]["overrides"], overrides)

    async def test_reply_within_minutes_over_10_is_a_widening_like_on_the_server(self) -> None:
        error = await self.refused(overrides={"reply_within_minutes": 11})
        self.assertEqual((error["code"], error["status"]), ("OVERRIDE_WIDENS", 422))
        self.assertEqual(error["details"], {"field": "reply_within_minutes"})
        self.assert_no_http()


class DescriptionsTest(AgentsBase):
    NEEDLES = {
        "list_agents": ("unregistered_keys", "overridden", "flags", "crm:read"),
        "get_agent": ("AGENT_NOT_FOUND", "assignment", "log", "crm:read"),
        "agent_metrics": ("AGENT_NOT_FOUND", "PERIOD_TOO_LONG", "rows", "unknown", "baseline", "auto_reopen"),
        "all_agents_metrics": ("PERIOD_TOO_LONG", "rows", "unknown", "baseline", "registered"),
        "create_agent": ("AGENT_EXISTS", "FOUNDER_KEY_NAME", "FORBIDDEN_SCOPE", "keys_revoked"),
        "update_agent": ("AGENT_NOT_FOUND", "keys_revoked", "changed", "FORBIDDEN_SCOPE"),
        "issue_agent_key": ("SCOPE_NOT_ISSUABLE", "SCOPES_INVALID", "KEY_NAME_TAKEN", "AGENT_RETIRED",
                            "FOUNDER_KEY_REQUIRED", "sha256_prefix", *BACKEND_AGENT_SCOPES),
        "revoke_agent_key": ("KEY_NOT_FOUND", "AGENT_NOT_FOUND", "changed", "revoked_at", "source",
                             "того же имени", "FORBIDDEN_SCOPE"),
        "set_agent_assignment": ("OVERRIDE_WIDENS", "VALIDATION_ERROR", "skill_version", "AGENT_NOT_FOUND",
                                 "window_start", "followup_cooldown_days", "200"),
    }

    async def test_descriptions_name_what_the_backend_returns_and_refuses(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        for tool, needles in self.NEEDLES.items():
            for needle in needles:
                with self.subTest(tool=tool, needle=needle):
                    self.assertIn(needle, tools[tool].description or "")


if __name__ == "__main__":
    unittest.main()
