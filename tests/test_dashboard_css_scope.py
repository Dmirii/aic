"""Channel selection rules must sit outside @media blocks, or they never apply on wide screens."""

import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _top_level_blocks(css: str) -> list[tuple[str, str]]:
    """Return (prelude, body) for top-level blocks of a CSS string (simple brace scan)."""
    blocks, depth, start = [], 0, 0
    for index, char in enumerate(css):
        if char == "{":
            if depth == 0:
                prelude = css[start:index].strip()
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                blocks.append((prelude, css[start + 1:index]))
                start = index + 1
    return blocks


class DashboardCssScopeTests(unittest.TestCase):
    def test_channel_selection_rules_are_not_inside_media_queries(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        for style in page.split("<style")[1:]:
            css = style[style.index(">") + 1: style.index("</style>")]
            for prelude, body in _top_level_blocks(css):
                if prelude.startswith("@media"):
                    self.assertNotIn(".connector-card.selected", body, prelude)
                    self.assertNotIn(".connector-detail-body", body, prelude)


if __name__ == "__main__":
    unittest.main()
