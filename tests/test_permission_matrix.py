"""Guards for docs/permission-matrix.md.

The matrix must not drift: every referenced test must exist, the cycle's
handler set must match the documented set, and unknown or self-change
actions must never be allowed by the policy.
"""

from pathlib import Path
import re
import unittest

from app.task_policy import EXECUTABLE_KINDS, Decision, decide

ROOT = Path(__file__).resolve().parent.parent
MATRIX = ROOT / "docs" / "permission-matrix.md"
REFERENCE = re.compile(r"`(tests/[\w]+\.py)::(test_\w+)`")


class PermissionMatrixTests(unittest.TestCase):
    def test_every_referenced_test_exists(self) -> None:
        text = MATRIX.read_text(encoding="utf-8")
        references = REFERENCE.findall(text)
        self.assertGreater(len(references), 10, "matrix must reference its covering tests")
        missing = []
        for relative_path, test_name in references:
            source = (ROOT / relative_path).read_text(encoding="utf-8")
            if f"def {test_name}(" not in source:
                missing.append(f"{relative_path}::{test_name}")
        self.assertEqual(missing, [], "matrix references tests that do not exist")

    def test_cycle_handlers_match_the_documented_set(self) -> None:
        # Adding a handler is a permission change: update the matrix and this set together.
        self.assertEqual(
            set(EXECUTABLE_KINDS),
            {
                "draft.write_internal",
                "journal.write",
                "memory.propose",
                "web.search",
                "web.read",  # one public page, text only (roadmap stage 2)
                "reminder.create",  # a reminder back to the request's channel; the send is a task step
                "reminder.send",
                "source.read_connector",
                "app.run",  # roadmap 18: trusted programs, one owner approval per run
                "connector.call",
                "memory.task_write",
                "external.send_message",
                "file.write_task",
                "app.run",
            },
        )

    def test_policy_never_allows_unknown_or_self_change_actions(self) -> None:
        self.assertIs(decide("shell.exec", 3, True), Decision.DENY)
        self.assertIs(decide("filesystem.write", 3, True), Decision.DENY)
        for kind in ("self.change_model", "self.change_skill", "self.change_connector", "self.change_policy", "self.change_code"):
            with self.subTest(kind=kind):
                self.assertIs(decide(kind, 3, True), Decision.PROPOSE_ONLY)


if __name__ == "__main__":
    unittest.main()
