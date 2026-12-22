from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DashboardStructureParser(HTMLParser):
    void_tags = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.status_links: list[str | None] = []
        self.filter_in_toolbar = False
        self.filter_attributes: dict[str, str | None] = {}
        self._stack: list[tuple[str, set[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        element_id = attributes.get("id")
        if element_id:
            self.ids.append(element_id)
        if tag == "a" and "status-card-link" in classes:
            self.status_links.append(attributes.get("href"))
        if element_id == "connector-filter-toggle":
            self.filter_in_toolbar = any(
                "connector-toolbar" in parent_classes for _, parent_classes in self._stack
            )
            self.filter_attributes = attributes
        if tag not in self.void_tags:
            self._stack.append((tag, classes))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return


class DashboardDomTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the dashboard DOM harness")
    def test_connector_cards_sort_and_filter_without_hiding_functional_blocks(self) -> None:
        result = subprocess.run(
            ["node", "tests/dashboard_dom_harness.js"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("Connector DOM scenarios: 6 OK", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the dashboard DOM harness")
    def test_task_workspace_loads_and_uses_existing_task_actions(self) -> None:
        result = subprocess.run(
            ["node", "tests/dashboard_workspace_harness.js"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("Task workspace DOM scenarios: 8 OK", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the dashboard DOM harness")
    def test_architecture_panel_separates_live_connections_from_planned_items(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        parser = DashboardStructureParser()
        parser.feed(page)
        ids = set(parser.ids)
        self.assertIn("architecture-panel", ids)
        self.assertIn("architecture-map", ids)
        self.assertIn('href="#architecture-panel"', page)
        for marker in (
            '<svg xmlns="http://www.w3.org/2000/svg"',
            'class="architecture-svg"',
            'data-architecture-lamp="browser"',
            'data-architecture-state="ollama"',
            'data-architecture-source="api"',
            'DATA SOURCES: /v1/status + /v1/model',
            'class="node-icon" transform=',
            "CURRENT LEVEL: LOCAL MODULAR MONOLITH · CONTROLLED PILOT",
            "NO AUTONOMOUS LOOP",
            "Short-term memory",
            "Long-term memory / files",
            "ТЕКУЩИЕ ПОДКЛЮЧЕНИЯ",
            "ЛОКАЛЬНЫЕ МОДЕЛИ",
            "PLANNED · НЕ ПОДКЛЮЧЕНО",
            "Agent Skills",
            "MCP client / server",
            "Global coordinator",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, page)
        self.assertNotIn("DEMO / VISUAL PROTOTYPE", page)
        self.assertEqual(page.count('class="node-icon" transform='), 14)
        result = subprocess.run(
            ["node", "tests/dashboard_architecture_harness.js"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("Architecture DOM scenarios: 5 OK", result.stdout)

    def test_status_navigation_targets_real_sections_and_filter_placement(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        parser = DashboardStructureParser()
        parser.feed(page)
        ids = set(parser.ids)
        self.assertEqual(len(parser.ids), len(ids), "dashboard IDs must be unique")
        expected_links = {
            "#model-panel",
            "#activity-details",
            "#tasks-panel",
            "#model-request-details",
            "#storage-details",
            "/status-preview",
        }
        self.assertEqual(set(parser.status_links), expected_links)
        self.assertEqual(len(parser.status_links), len(expected_links))
        for href in expected_links:
            if href.startswith("#"):
                with self.subTest(target=href):
                    self.assertIn(href[1:], ids)
        self.assertTrue(parser.filter_in_toolbar)
        self.assertEqual(parser.filter_attributes.get("aria-controls"), "connector-grid")
        self.assertEqual(parser.filter_attributes.get("aria-pressed"), "false")
        self.assertIn("@media(max-width:620px){.connector-heading", page)
        self.assertIn(".connector-toolbar{width:100%;margin-left:0}", page)


if __name__ == "__main__":
    unittest.main()
