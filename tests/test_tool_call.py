"""Structured tool calls from the model (stage 2, items 4-5): parse and refuse, never execute.

Every refusal is a fixed code, so a bad answer fails the step without running anything.
"""

from __future__ import annotations

import unittest

from app.tool_call import ToolCallError, ToolSpec, parse_tool_call

TOOLS = {
    "web.search": ToolSpec("web.search", {"query": "str", "max_results": "int"}, frozenset({"query"})),
    "journal.write": ToolSpec("journal.write", {}),
}


class ParseToolCallTests(unittest.TestCase):
    def _code(self, raw: str) -> str:
        with self.assertRaises(ToolCallError) as caught:
            parse_tool_call(raw, TOOLS)
        return caught.exception.code

    def test_valid_call_is_accepted(self) -> None:
        call = parse_tool_call('{"tool": "web.search", "arguments": {"query": "курс USD", "max_results": 3}}', TOOLS)
        self.assertEqual(call.name, "web.search")
        self.assertEqual(call.arguments, {"query": "курс USD", "max_results": 3})

    def test_fenced_json_is_accepted_and_optional_arguments_may_be_absent(self) -> None:
        call = parse_tool_call('```json\n{"tool": "journal.write", "arguments": {}}\n```', TOOLS)
        self.assertEqual((call.name, call.arguments), ("journal.write", {}))

    def test_plain_text_and_broken_json_are_refused(self) -> None:
        self.assertEqual(self._code("Вот ответ: курс 82"), "not_json")
        self.assertEqual(self._code('{"tool": "web.search", "arguments": {'), "not_json")
        self.assertEqual(self._code(""), "not_json")

    def test_wrong_shape_is_refused(self) -> None:
        self.assertEqual(self._code('{"tool": "journal.write"}'), "bad_shape")
        self.assertEqual(self._code('{"tool": "journal.write", "arguments": {}, "extra": 1}'), "bad_shape")
        self.assertEqual(self._code("[\"web.search\"]"), "not_json")  # not an object

    def test_unknown_tool_is_refused_even_if_it_exists_elsewhere(self) -> None:
        self.assertEqual(self._code('{"tool": "shell.exec", "arguments": {}}'), "unknown_tool")
        self.assertEqual(self._code('{"tool": "self.change_policy", "arguments": {}}'), "unknown_tool")
        self.assertEqual(self._code('{"tool": 5, "arguments": {}}'), "unknown_tool")

    def test_arguments_are_checked_for_names_presence_and_type(self) -> None:
        self.assertEqual(self._code('{"tool": "web.search", "arguments": {}}'), "bad_arguments")
        self.assertEqual(self._code('{"tool": "web.search", "arguments": {"query": "x", "path": "/etc"}}'), "bad_arguments")
        self.assertEqual(self._code('{"tool": "web.search", "arguments": {"query": 5}}'), "bad_arguments")
        self.assertEqual(self._code('{"tool": "web.search", "arguments": {"query": "x", "max_results": true}}'), "bad_arguments")
        self.assertEqual(self._code('{"tool": "web.search", "arguments": "x"}'), "bad_arguments")

    def test_two_objects_in_one_answer_are_refused(self) -> None:
        raw = '{"tool": "journal.write", "arguments": {}} {"tool": "shell.exec", "arguments": {}}'
        self.assertEqual(self._code(raw), "not_json")


if __name__ == "__main__":
    unittest.main()
