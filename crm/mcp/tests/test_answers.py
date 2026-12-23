"""Tests for the ready-answer library tools: find_answer, list_answers (files in crm/mcp/answers, no HTTP)."""

import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from crm_mcp.client import Config, CrmError
from crm_mcp.server import build_server

ANSWERS = Path(__file__).resolve().parents[1] / "answers"
HOMEWORK = "example-homework-where"
PNG = b"\x89PNG\r\n\x1a\n"


def _write_entry(folder: Path, **fields: Any) -> Path:
    """A valid entry `<id>.md` (default `x.md`) with its image; `fields` override the frontmatter values."""
    meta = {
        "id": "x",
        "product": "course-a",
        "questions": ["где x"],
        "images": ["shot.png"],
        "date": "2026-12-12",
        "source_msg": [1],
        **fields,
    }
    head = "".join(f"{key}: {json.dumps(value, ensure_ascii=False)}\n" for key, value in meta.items())
    name = fields["id"] if isinstance(fields.get("id"), str) and fields["id"] else "x"
    path = folder / f"{name}.md"
    path.write_text(f"---\n{head}---\nтекст\n", encoding="utf-8")
    (folder / "shot.png").write_bytes(PNG)
    return path


def _no_config() -> Config:
    """The library is local: its tools must work without the CRM url and key."""
    raise CrmError("CONFIG_ERROR", "no config in this test")


class AnswersTest(unittest.IsolatedAsyncioTestCase):
    async def call(self, tool: str, args: dict[str, Any], answers_dir: Path = ANSWERS) -> CallToolResult:
        server = build_server(_no_config, answers_dir=answers_dir)
        async with create_connected_server_and_client_session(server) as session:
            return await session.call_tool(tool, args)

    async def data(self, tool: str, args: dict[str, Any], answers_dir: Path = ANSWERS) -> dict[str, Any]:
        result = await self.call(tool, args, answers_dir)
        self.assertFalse(result.isError, result.content)
        assert result.structuredContent is not None
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)  # type: ignore[union-attr]
        return result.structuredContent

    async def found(self, query: str, **args: Any) -> list[str]:
        data = await self.data("find_answer", {"query": query, **args})
        return [a["id"] for a in data["answers"]]

    async def test_homework_answer_with_text_and_images(self) -> None:
        data = await self.data("find_answer", {"query": "Здравствуйте! А где мне сдать домашку?"})
        [answer] = data["answers"]
        self.assertEqual(answer["id"], HOMEWORK)
        self.assertEqual(answer["product"], "course-a")
        self.assertEqual(answer["source_msg"], [1])
        self.assertTrue(answer["text"].startswith("Это выдуманный пример ответа"))
        self.assertIn("нажмите кнопку отправки", answer["text"])
        self.assertEqual([Path(p).name for p in answer["images"]], ["hw-tab.png", "hw-form.png"])
        for image in answer["images"]:
            self.assertTrue(Path(image).is_absolute())
            self.assertEqual(Path(image).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    async def test_ways_people_ask(self) -> None:
        for query in (
            "не вижу ссылку для ДЗ",
            "куда отправить домашнее задание?",
            "Как сдать дз",
            "а где домашка??",
            "подскажите, куда сдавать домашку",
            "не могу сдать домашку",
            "где сдавать дз",
        ):
            with self.subTest(query=query):
                self.assertEqual(await self.found(query), [HOMEWORK])

    async def test_other_questions_find_nothing(self) -> None:
        for query in ("сколько стоит обучение", "пришлите ссылку на оплату", "я сделал домашку", "я отправил домашку, проверьте", "где чек"):
            with self.subTest(query=query):
                data = await self.data("find_answer", {"query": query})
                self.assertEqual(data["answers"], [])
                self.assertIn("list_answers", data["hint"])

    async def test_product_filter_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            _write_entry(folder, id="a", product="course-a")
            _write_entry(folder, id="b", product="course-b")
            for product, ids in (("course-a", ["a"]), ("course-b", ["b"]), (None, ["a", "b"])):
                with self.subTest(product=product):
                    args = {"product": product} if product else {}
                    listed = await self.data("list_answers", args, folder)
                    self.assertEqual([a["id"] for a in listed["answers"]], ids)
                    found = await self.data("find_answer", {"query": "где x", **args}, folder)
                    self.assertEqual([a["id"] for a in found["answers"]], ids)

    async def test_blank_query_is_refused(self) -> None:
        result = await self.call("find_answer", {"query": "  ?! "})
        self.assertTrue(result.isError)
        assert result.structuredContent is not None
        self.assertEqual(result.structuredContent["error"]["code"], "VALIDATION_ERROR")

    async def test_broken_entry_is_an_error_not_an_empty_library(self) -> None:
        head = 'id: "x"\nproduct: "course-a"\nquestions: ["где x"]\ndate: "2026-12-12"\nsource_msg: [1]\n'
        cases = {
            "missing image": f'---\n{head}images: ["nope.png"]\n---\nтекст\n',
            "image outside the folder": f'---\n{head}images: ["../x.md"]\n---\nтекст\n',
            "no frontmatter": "текст\n",
            "missing field": '---\nid: "x"\n---\nтекст\n',
        }
        for name, body in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "x.md").write_text(body, encoding="utf-8")
                result = await self.call("list_answers", {}, Path(tmp))
                self.assertTrue(result.isError)
                assert result.structuredContent is not None
                self.assertEqual(result.structuredContent["error"]["code"], "ANSWERS_BROKEN")
                self.assertIn("x.md", result.structuredContent["error"]["message"])
        result = await self.call("list_answers", {}, Path("/nonexistent-answers"))
        self.assertTrue(result.isError)

    async def assert_broken(self, folder: Path) -> None:
        """Both tools refuse the whole library and name the bad file."""
        for tool, args in (("list_answers", {}), ("find_answer", {"query": "где x"})):
            with self.subTest(tool=tool):
                result = await self.call(tool, args, folder)
                self.assertTrue(result.isError, result.content)
                assert result.structuredContent is not None, result.content
                self.assertEqual(result.structuredContent["error"]["code"], "ANSWERS_BROKEN")
                self.assertIn("x.md", result.structuredContent["error"]["message"])

    async def test_entry_symlinked_from_outside_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library, outside = Path(tmp) / "library", Path(tmp) / "outside"
            library.mkdir()
            outside.mkdir()
            (library / "x.md").symlink_to(_write_entry(outside))
            (library / "shot.png").write_bytes(PNG)
            await self.assert_broken(library)

    async def test_image_symlinked_from_outside_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            library, outside = Path(tmp) / "library", Path(tmp) / "outside.png"
            library.mkdir()
            outside.write_bytes(PNG)
            _write_entry(library)
            (library / "shot.png").unlink()
            (library / "shot.png").symlink_to(outside)
            await self.assert_broken(library)

    async def test_wrong_field_type_is_refused_at_load(self) -> None:
        cases: dict[str, list[Any]] = {
            "id": [1, ["x"], ""],
            "product": ["Два слова", "", 1, ["course-a"]],
            "questions": [[1], ["где x", None], "где x", {"где x": 1}, [], [""], ["  "]],
            "images": [[1], "shot.png", {"shot.png": 1}, []],
            "date": [20261212, ["2026-12-12"], "12.12.2026", "20261212", "2026-02-30"],
            "source_msg": [1, "1", ["1"], [1.5], [True], [None], {"1": 1}, []],
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                    path = _write_entry(Path(tmp), **{field: value})
                    path.rename(Path(tmp) / "x.md")
                    await self.assert_broken(Path(tmp))

    async def test_library_follows_the_owner_voice(self) -> None:
        answers = (await self.data("list_answers", {}))["answers"]
        self.assertEqual(
            {a["id"] for a in answers}, {p.stem for p in ANSWERS.glob("*.md") if p.name != "README.md"}
        )
        for answer in answers:
            with self.subTest(answer=answer["id"]):
                self.assertNotRegex(answer["text"], r"[–—]|\s-\s")
                self.assertNotRegex(answer["text"], re.compile(r"\b(ты|тебе|тебя|твой|твоя)\b", re.I))
                self.assertTrue(answer["questions"])

    async def test_tools_are_read_only(self) -> None:
        server = build_server(_no_config)
        async with create_connected_server_and_client_session(server) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
        for name in ("find_answer", "list_answers"):
            with self.subTest(tool=name):
                annotations = tools[name].annotations
                assert annotations is not None
                self.assertTrue(annotations.readOnlyHint)
                self.assertFalse(annotations.destructiveHint)


if __name__ == "__main__":
    unittest.main()
