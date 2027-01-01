"""The sales skill against the server it describes: real tool names, texts that keep the skill's own rules."""

import asyncio
import re
import unittest
from pathlib import Path

from crm_mcp.server import build_server

SALES = Path(__file__).resolve().parents[3] / "skills" / "sales-dm"
SKILL = (SALES / "SKILL.md").read_text(encoding="utf-8")
SCRIPTS = (SALES / "references" / "scripts.md").read_text(encoding="utf-8")
# Tools of the owner and of the payment provider: the skill does not hand them to a sales agent.
NOT_IN_THE_LIST = {
    "create_agent", "update_agent", "issue_agent_key", "revoke_agent_key", "set_agent_assignment", "list_agents",
    "get_agent", "agent_metrics", "all_agents_metrics", "issue_payment_link", "find_answer", "list_answers",
}


def lead_texts() -> list[str]:
    """Every text of scripts.md meant for a person: the quoted blocks and the «…» answers of the objections table."""
    quoted = re.findall(r"^> ?(.*)$", SCRIPTS, re.M)
    table = SCRIPTS.split("## 5. Objections", 1)[1].split("## 6.", 1)[0]
    answers = [cell for row in table.splitlines() if row.startswith("| «")
               for cell in re.findall(r"«([^»]+)»", row.split("|")[2])]
    return [t for t in quoted + answers if t.strip()]


class SkillTest(unittest.TestCase):
    def test_the_list_of_tools_is_the_list_of_the_server(self) -> None:
        tools = {t.name for t in asyncio.run(build_server().list_tools())}
        line = next(row for row in SKILL.splitlines() if row.startswith("**The CRM is the MCP server"))
        named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", line))
        self.assertEqual(named, tools - NOT_IN_THE_LIST)

    def test_parts_are_what_the_server_gives_an_agent(self) -> None:
        reserve = next(t for t in asyncio.run(build_server().list_tools()) if t.name == "reserve_contact")
        limit = reserve.inputSchema["properties"]["parts"]["maximum"]
        rule = next(row for row in SKILL.splitlines() if row.startswith("13. "))
        self.assertIn(f"Up to {limit} messages in one turn", rule)
        named = [int(n) for n in re.findall(r"`parts`?:? (?:\d(?:–| or ))?(\d)", SKILL + SCRIPTS)]
        self.assertGreater(len(named), 3)
        self.assertLessEqual(max(named), limit)

    def test_texts_to_people_keep_the_punctuation_rule(self) -> None:
        texts = lead_texts()
        self.assertGreater(len(texts), 25)
        for text in texts:
            with self.subTest(text):
                self.assertNotRegex(text, r"[–—!]|\s-\s|[\U0001F000-\U0001FAFF\u2600-\u27BF]")


if __name__ == "__main__":
    unittest.main()
