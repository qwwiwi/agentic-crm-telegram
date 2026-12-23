"""End-to-end check on demo data: the running API, the screen and the MCP server over stdio.

Run by ``crm/check.sh`` with CRM_URL, CRM_KEY (read / write / contact),
CRM_OWNER_KEY and CRM_UI_PASSWORD.
Needs the packages of ``crm/mcp``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

log = logging.getLogger("smoke")
MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
ANNA, ZAHAR = 9000000001, 9000000008  # demo people: owed a reply / pressed /start only
REPLY = "Здравствуйте! Да, есть вечерняя группа. Прислать расписание?"


def check(name: str, ok: bool, got: object = "") -> None:
    """Log one checked fact; stop at the first false one."""
    if not ok:
        log.error("FAIL %s: %s", name, got)
        raise SystemExit(1)
    log.info("ok   %s", name)


def check_api(url: str, key: str, owner: str) -> None:
    """The API answers with demo data and refuses a stranger."""
    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"}) as api:
        check("API: health", api.get("/health").json() == {"status": "ok"})
        check("API: no key is refused",
              httpx.get(f"{url}/crm/v1/persons").status_code == 401)
        people = api.get("/crm/v1/persons").json()
        check("API: demo people", people.get("total") == 10, people)
        kinds = {row["kind"] for row in api.get("/crm/v1/debts").json()["items"]}
        check("API: debts", {"reply", "followup_due", "promise_due"} <= kinds, kinds)
        denied = api.post("/crm/v1/agents", json={"name": "smoke"})
        check("API: an agent key cannot manage agents", denied.status_code == 403, denied.text)
        agents = httpx.get(f"{url}/crm/v1/agents", headers={"Authorization": f"Bearer {owner}"})
        check("API: agents", "demo-agent" in agents.text, agents.text)


def check_screen(url: str, password: str) -> None:
    """The screen opens, asks for the password and then reads people through the bridge."""
    with httpx.Client(base_url=url, follow_redirects=True) as web:
        check("screen: the page", 'src="js/main.js"' in web.get("/").text)
        check("screen: closed without a password",
              web.get("/api/v1/crm/persons").status_code == 401)
        web.post("/api/v1/session", json={"password": password})
        page = web.get("/api/v1/crm/persons").json().get("data", {})
        check("screen: people after the password", page.get("total") == 10, page)
        person = page["items"][0]["person_id"]
        card = web.get(f"/api/v1/crm/persons/{person}").json()
        check("screen: a card", card["data"]["person_id"] == person, card)


async def check_mcp(url: str, key: str) -> None:
    """The agent's working path: debts, the card, a permit, the report, the refusals."""
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "crm_mcp"], cwd=str(MCP_DIR),
        env={"CRM_URL": url, "CRM_KEY": key, "PATH": os.environ.get("PATH", "")})
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as mcp:
        await mcp.initialize()

        async def call(tool: str, **args: Any) -> dict[str, Any]:
            result = await mcp.call_tool(tool, args)
            text = result.content[0].text if result.content else "{}"  # type: ignore[union-attr]
            return result.structuredContent or json.loads(text)

        debts = await call("list_debts")
        check("MCP: list_debts", any(d["kind"] == "reply" for d in debts["items"]), debts)
        anna = await call("get_person", tg_id=ANNA)
        check("MCP: get_person", anna.get("debt", {}).get("owes_reply") is True, anna)
        permit = await call("reserve_contact", person_id=anna["person_id"], purpose="reply",
                            text=REPLY)
        check("MCP: reserve_contact allows a reply", permit.get("send_allowed") is True, permit)
        done = await call("finish_contact", contact_event_id=permit["contact_event_id"],
                          state="sent", chat_tg_id=ANNA, msg_ids=[990001])
        check("MCP: finish_contact", done.get("state") == "sent", done)
        zahar = await call("get_person", tg_id=ZAHAR)
        refusal = await call("reserve_contact", person_id=zahar["person_id"],
                             purpose="first_touch", text="Здравствуйте!")
        check("MCP: reserve_contact refuses a first message to a person who never wrote",
              refusal.get("error", {}).get("send_allowed") is False, refusal)
        log.info("     the refusal: %s", refusal["error"]["code"])
        note = await call("add_note", person_id=anna["person_id"], body="Проверка: спросить про расписание")
        check("MCP: add_note", "note_id" in note, note)
        answer = await call("find_answer", query="где сдать домашку?")
        check("MCP: find_answer", len(answer["answers"]) == 1, answer)


def main() -> None:
    """Run both parts against the API named in the environment."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    url, key = os.environ["CRM_URL"], os.environ["CRM_KEY"]
    check_api(url, key, os.environ["CRM_OWNER_KEY"])
    check_screen(url, os.environ["CRM_UI_PASSWORD"])
    asyncio.run(check_mcp(url, key))


if __name__ == "__main__":
    main()
