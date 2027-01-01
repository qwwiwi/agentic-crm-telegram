"""Tests for the content map (crm/content) and the read-only tool suggest_next."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp import content
from crm_mcp.client import Config, CrmError
from crm_mcp.compact import compact_person
from crm_mcp.server import build_server
from test_get_person import KEY, PID, FakeApi, full_card, start_fake

EXAMPLE = Path(__file__).resolve().parents[2] / "content" / "content-map.example.json"


def material(key: str, **fields: Any) -> dict[str, Any]:
    """A valid material; `fields` override."""
    return {"key": key, "title": f"Материал {key}", "type": "guide", "links": [f"https://school.example/{key}"], **fields}


def content_map(*materials: dict[str, Any]) -> content.ContentMap:
    """A checked map of these materials."""
    return content.ContentMap.model_validate_json(json.dumps({"materials": list(materials)}))


def gift(key: str, day: int) -> dict[str, Any]:
    return {"kind": "gift_claim", "source": key, "occurred_at": f"2026-12-{day:02d}T10:00:00+00:00"}


def got(key: str, **fields: Any) -> dict[str, Any]:
    return {"kind": "custom", "tag": f"got_{key}", "origin": "manual", **fields}


def card(*, touches: list[dict[str, Any]] | None = None, tags: list[dict[str, Any]] | None = None,
         **fields: Any) -> dict[str, Any]:
    """A card of a person who wrote and got an answer."""
    return {"person_id": PID, "acq_touches": touches or [], "tags": tags or [], "pay_state": "none",
            "status": {"value": "open"},
            "reply_debt": {"owes_reply": False, "last_inbound_at": "2026-12-20T10:00:00+00:00"}, **fields}


def keys(answer: dict[str, Any]) -> list[str]:
    return [c["key"] for c in answer["candidates"]]


class MapTest(unittest.TestCase):
    def broken(self, *materials: dict[str, Any]) -> str:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "map.json"
            path.write_text(json.dumps({"materials": list(materials)}), encoding="utf-8")
            with self.assertRaises(CrmError) as caught:
                content.load_map(path)
        self.assertEqual(caught.exception.code, "CONTENT_MAP_BROKEN")
        return caught.exception.message

    def test_the_example_is_a_valid_map(self) -> None:
        loaded = content.load_map(EXAMPLE)
        self.assertGreaterEqual(len(loaded.materials), 5)
        for m in loaded.materials:
            for url in m.links:
                self.assertIn(".example/", url, "the example must lead nowhere real")

    def test_a_repeated_key_codeword_or_link_is_refused(self) -> None:
        self.assertIn("ключ «a»", self.broken(material("a"), material("a", links=["https://x.example/2"])))
        self.assertIn("кодовое слово «гид»",
                      self.broken(material("a", codewords=["Гид"]), material("b", codewords=[" гид "])))
        for twin in ("https://school.example/a/", "https://school.example/a?utm_source=reels", "http://SCHOOL.example/a#x"):
            with self.subTest(twin):
                self.assertIn("ссылка", self.broken(material("a"), material("b", links=[twin])))

    def test_links_that_differ_in_what_they_open_are_two_links(self) -> None:
        watch = "https://www.youtube.example/watch?v="
        content_map(material("a", links=[watch + "one"]), material("b", links=[watch + "two"]))
        for twin in ("one&utm_source=reels&si=AbC", "one&fbclid=x", "one&UTM_Medium=bio"):
            with self.subTest(twin):
                self.assertIn("ссылка", self.broken(material("a", links=[watch + "one"]), material("b", links=[watch + twin])))
        pair = "https://school.example/a?lesson=1&part="
        self.assertIn("ссылка", self.broken(material("a", links=[pair + "2"]),
                                            material("b", links=["https://school.example/a?part=2&lesson=1"])))

    def test_next_must_lead_to_a_material_of_the_map(self) -> None:
        self.assertIn("nowhere", self.broken(material("a", next=["nowhere"])))
        self.assertIn("самого себя", self.broken(material("a", next=["a"])))

    def test_a_key_that_cannot_be_a_tag_or_a_source_is_refused(self) -> None:
        for key in ("Гид", "A", "-a", "a b", "a.b", "a" * 45, "guide1234567", ""):
            with self.subTest(key):
                self.assertIn("materials.0.key", self.broken(material(key)))
        content_map(material("a" * 44), material("guide-123456"))

    def test_an_unknown_field_and_a_wrong_type_are_refused(self) -> None:
        self.assertIn("materials.0.price", self.broken(material("a", price=100)))
        self.assertIn("materials.0.active", self.broken(material("a", active="no")))
        self.assertIn("materials.0.links", self.broken(material("a", links=[])))

    def test_the_path_comes_from_the_environment_else_from_your_own_copy(self) -> None:
        with mock.patch.dict(os.environ, {"CRM_CONTENT_MAP": str(EXAMPLE)}):
            self.assertEqual(content.map_path(), EXAMPLE)
        with mock.patch.dict(os.environ):
            os.environ.pop("CRM_CONTENT_MAP", None)
            # Never the invented example: its materials must not reach real people.
            self.assertEqual(content.map_path().name, "content-map.json")


class SuggestTest(unittest.TestCase):
    ABC = (material("a", next=["b", "c"], entry=True), material("b"), material("c"))

    def test_the_next_step_skips_what_the_person_has(self) -> None:
        for touches in ([gift("a", 1), gift("b", 2)], [gift("b", 1), gift("a", 2)]):
            with self.subTest([t["source"] for t in touches]):
                self.assertEqual(keys(content.suggest(content_map(*self.ABC), card(touches=touches))), ["c"])

    def test_steps_follow_the_latest_material(self) -> None:
        loaded = content_map(material("a", next=["x"]), material("b", next=["y"]), material("x"), material("y"))
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("a", 1), gift("b", 2)]))), ["y"])
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("b", 1), gift("a", 2)]))), ["x"])

    def test_a_tag_counts_as_received_by_its_date(self) -> None:
        loaded = content_map(material("a", next=["x"]), material("b", next=["y"]), material("x"), material("y"))
        early, late = "2026-12-01T10:00:00+00:00", "2026-12-09T10:00:00+00:00"
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("b", 5)], tags=[got("a", at=early)]))), ["y"])
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("b", 5)], tags=[got("a", at=late)]))), ["x"])
        # No date on the tag: set by hand after the bot's touches.
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("b", 5)], tags=[got("a")]))), ["x"])

    def test_a_material_given_again_by_hand_counts_by_the_later_date(self) -> None:
        loaded = content_map(material("a", next=["x"]), material("b", next=["y"]), material("x"), material("y"))
        touches = [gift("a", 1), gift("b", 2)]
        for tag, step in ((got("a", at="2026-12-09T10:00:00+00:00"), "x"), (got("a"), "x"),
                          (got("a", at="2026-11-01T10:00:00+00:00"), "y")):
            with self.subTest(tag):
                answer = content.suggest(loaded, card(touches=touches, tags=[tag]))
                self.assertEqual(keys(answer), [step])
                self.assertEqual(sorted(r["key"] for r in answer["received"]), ["a", "b"])

    def test_unread_tags_stop_the_offer(self) -> None:
        """A material marked only by a tag would be offered again."""
        answer = content.suggest(content_map(*self.ABC), card(touches=[gift("b", 1)], tags_unavailable=True))
        self.assertEqual(answer["candidates"], [])
        self.assertIn("метки", answer["reason"])
        self.assertIn("повтори", answer["reason"])
        self.assertNotIn("next_step", answer)

    def test_other_touches_and_tags_are_not_received_materials(self) -> None:
        start = {"kind": "bot_start", "source": "a", "occurred_at": "2026-12-01T10:00:00+00:00"}
        answer = content.suggest(content_map(*self.ABC), card(
            touches=[start], tags=[{"kind": "source", "tag": "a"}, {"kind": "pain", "tag": "got_a"}]))
        self.assertEqual((answer["received"], keys(answer)), ([], ["a"]))

    def test_a_switched_off_material_is_not_offered(self) -> None:
        loaded = content_map(material("a", next=["b", "c"]), material("b", active=False, pains=["боль"], entry=True),
                             material("c"))
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("a", 1)]))), ["c"])
        answer = content.suggest(loaded, card(tags=[{"kind": "pain", "tag": "боль"}]))
        self.assertEqual(answer["candidates"], [])

    def test_a_pain_comes_before_the_entry_material(self) -> None:
        loaded = content_map(material("start", entry=True), material("slow", pains=["Долго  отвечаю"]))
        answer = content.suggest(loaded, card(tags=[{"kind": "pain", "tag": "долго отвечаю"}]))
        self.assertEqual(keys(answer), ["slow"])
        self.assertIn("долго отвечаю", answer["candidates"][0]["why"])
        self.assertEqual(keys(content.suggest(loaded, card())), ["start"])

    def test_everything_received_gives_an_empty_answer_with_a_reason(self) -> None:
        answer = content.suggest(content_map(*self.ABC), card(touches=[gift(k, n) for n, k in enumerate("abc", 1)]))
        self.assertEqual(answer["candidates"], [])
        self.assertIn("нечего", answer["reason"])

    def test_at_most_three_candidates(self) -> None:
        loaded = content_map(*(material(k, entry=True) for k in "abcde"))
        self.assertEqual(keys(content.suggest(loaded, card())), ["a", "b", "c"])

    def test_a_received_key_outside_the_map_is_named_not_hidden(self) -> None:
        answer = content.suggest(content_map(*self.ABC), card(touches=[gift("old-guide", 1)]))
        self.assertEqual((answer["unknown_keys"], keys(answer)), (["old-guide"], ["a"]))

    def test_a_buyer_gets_no_offer(self) -> None:
        loaded = content_map(material("a", next=["sale", "b"]), material("sale", type="offer"), material("b"))
        self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("a", 1)]))), ["sale", "b"])
        for paid in ({"pay_state": "paid"}, {"pay_state": "partial"}, {"status": {"value": "bought"}}):
            with self.subTest(paid):
                self.assertEqual(keys(content.suggest(loaded, card(touches=[gift("a", 1)], **paid))), ["b"])

    def test_warnings_say_what_comes_before_the_material(self) -> None:
        loaded = content_map(*self.ABC)
        self.assertNotIn("warnings", content.suggest(loaded, card()))
        owed = content.suggest(loaded, card(reply_debt={"owes_reply": True, "last_inbound_at": "2026-12-20T10:00:00Z"}))
        self.assertIn("сначала ответь", owed["warnings"][0])
        self.assertIn("первыми не пишем", content.suggest(loaded, card(reply_debt={"owes_reply": False}))["warnings"][0])
        self.assertIn("declined", content.suggest(loaded, card(status={"value": "declined"}))["warnings"][0])


class CompactTouchesTest(unittest.TestCase):
    def test_the_card_shows_what_the_person_took(self) -> None:
        touches = [{"kind": "bot_start", "source": "reels", "occurred_at": "2026-12-01T10:00:00+00:00"}, gift("a", 2)]
        self.assertEqual(compact_person({**full_card(), "acq_touches": touches})["acq_touches"], touches)
        self.assertNotIn("acq_touches", compact_person(full_card()))

    def test_the_card_shows_what_brought_the_person_to_the_dm(self) -> None:
        found = {"source": "site_button", "via": "button", "first_message_at": "2026-12-01T10:00:00+00:00"}
        self.assertEqual(compact_person({**full_card(), "dm_source": found})["dm_source"], found)
        self.assertNotIn("dm_source", compact_person({**full_card(), "dm_source": None}))

    def test_the_card_says_that_the_tags_were_not_read(self) -> None:
        self.assertIs(compact_person({**full_card(), "tags": [], "tags_unavailable": True})["tags_unavailable"], True)
        self.assertNotIn("tags_unavailable", compact_person({**full_card(), "tags_unavailable": False}))

    def test_only_the_latest_touches_and_it_says_so(self) -> None:
        out = compact_person({**full_card(), "acq_touches": [gift(f"m{n}", n) for n in range(1, 26)]})
        self.assertEqual([t["source"] for t in out["acq_touches"]], [f"m{n}" for n in range(6, 26)])
        self.assertIs(out["acq_touches_truncated"], True)


class SuggestNextToolTest(unittest.IsolatedAsyncioTestCase):
    CARD = f"GET /crm/v1/persons/{PID}"

    def setUp(self) -> None:
        self.api = FakeApi()
        self.httpd = start_fake(self.api)
        host, port = self.httpd.server_address[:2]
        self.config = Config(base_url=f"http://{host}:{port}", key=KEY)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    async def call(self, args: dict[str, Any], path: Path = EXAMPLE) -> CallToolResult:
        with mock.patch.dict(os.environ, {"CRM_CONTENT_MAP": str(path)}):
            server = build_server(lambda: self.config)
            async with create_connected_server_and_client_session(server) as session:
                return await session.call_tool("suggest_next", args)

    async def test_it_reads_the_card_once_and_writes_nothing(self) -> None:
        self.api.routes[self.CARD] = (200, {**full_card(), "acq_touches": [gift("replies-guide", 1)]})
        answer = (await self.call({"person_id": PID})).structuredContent
        assert answer is not None
        self.assertEqual(keys(answer), ["replies-video", "trial-lesson"])
        self.assertEqual(answer["candidates"][0]["tag"], "got_replies-video")
        self.assertIn("reserve_contact", answer["next_step"])
        self.assertEqual([(r["method"], r["path"]) for r in self.api.requests], [("GET", f"/crm/v1/persons/{PID}")])

    async def test_no_map_is_an_error_before_http_and_says_what_to_do(self) -> None:
        result = await self.call({"person_id": PID}, Path("/nowhere/content-map.json"))
        assert result.structuredContent is not None
        error = result.structuredContent["error"]
        self.assertEqual((result.isError, error["code"]), (True, "CONTENT_MAP_MISSING"))
        self.assertIn("content-map.example.json", error["hint"])
        self.assertEqual(self.api.requests, [])

    async def test_a_bad_person_id_is_refused(self) -> None:
        result = await self.call({"person_id": "anna"})
        assert result.structuredContent is not None
        self.assertEqual(result.structuredContent["error"]["code"], "VALIDATION_ERROR")

    async def test_the_tool_is_marked_read_only(self) -> None:
        server = build_server(lambda: self.config)
        async with create_connected_server_and_client_session(server) as session:
            tool = next(t for t in (await session.list_tools()).tools if t.name == "suggest_next")
        assert tool.annotations is not None
        self.assertTrue(tool.annotations.readOnlyHint)
        self.assertIn("reserve_contact", tool.description or "")


if __name__ == "__main__":
    unittest.main()
