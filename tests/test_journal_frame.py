"""The journal's amber frame is around the list of entries (owner, 28.12.2026)."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class JournalFrameTests(unittest.TestCase):
    def test_entries_list_has_the_amber_frame(self) -> None:
        page = (ROOT / "web" / "local-dashboard.html").read_text(encoding="utf-8")
        rules = re.findall(r"#journal-list\{([^}]*)\}", page)
        self.assertEqual(len(rules), 1, "exactly one rule for #journal-list")
        self.assertIn("border:2px solid var(--amber)", rules[0])


if __name__ == "__main__":
    unittest.main()
