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
                "work-controls-frame" in parent_classes for _, parent_classes in self._stack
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
    def test_schedule_edit_keeps_day_rule_and_shows_it(self) -> None:
        # Owner report 2026-12-31: "Изменить время" sent only the time, so a Tuesday task became daily.
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        self.assertIn("item.schedule_label", page)
        self.assertIn("schedule_weekdays.split(',').map(Number)", page)
        self.assertIn("weekdays:days,dates:dates", page)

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
            'ИСТОЧНИКИ ДАННЫХ: /v1/status + /v1/model',
            'class="node-icon" transform=',
            "ТЕКУЩИЙ УРОВЕНЬ: ЛОКАЛЬНЫЙ МОДУЛЬНЫЙ МОНОЛИТ · ОГРАНИЧЕННЫЙ ПИЛОТ",
            "ЦИКЛ ЗАДАЧ УРОВНЕЙ 1–2 · ВЫКЛЮЧЕН ПО УМОЛЧАНИЮ",
            "Краткосрочная память",
            "Долгосрочная память / файлы",
            "ТЕКУЩИЕ ПОДКЛЮЧЕНИЯ",
            "ЛОКАЛЬНЫЕ МОДЕЛИ",
            "ПЛАНЫ И ЧАСТИЧНО ГОТОВО",
            "Навыки агента",
            "ГОТОВО · БЕЗ ЗАПУСКА",
            "Клиент и сервер MCP",
            "Глобальный координатор",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, page)
        self.assertNotIn("DEMO / VISUAL PROTOTYPE", page)
        self.assertEqual(page.count('class="node-icon" transform='), 14)
        self.assertEqual(page.count('data-architecture-status="PLANNED"'), 6)  # skills node is built, not planned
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

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the Mail.ru workspace harness")
    def test_mailru_workspace_search_and_collapse_keep_status_visible(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        parser = DashboardStructureParser()
        parser.feed(page)
        self.assertIn("mailru-panel", parser.ids)
        self.assertIn("mailru-query", parser.ids)
        self.assertIn("mailru-results", parser.ids)
        self.assertIn('data-connector-block="mailru" data-panel-ref="mailru"', page)
        terminal_nav = page.split('<nav class="terminal-nav"', 1)[1].split('</nav>', 1)[0]
        self.assertIn('href="#connectors-panel"', terminal_nav)
        self.assertNotIn('href="#yandex-panel"', terminal_nav)
        self.assertNotIn('href="#mailru-panel"', terminal_nav)
        connectors_fragment = page[
            page.index('<section id="connectors-panel"') : page.index('<section id="chat-panel"')
        ]
        self.assertIn('<div id="yandex-panel" class="connector-subpanel"', connectors_fragment)
        self.assertIn('<div id="mailru-panel" class="connector-subpanel"', connectors_fragment)
        self.assertIn("document.querySelectorAll('main section, #details-panel')", page)
        self.assertIn('sections.forEach((section, index)', page)
        result = subprocess.run(
            ["node", "tests/dashboard_mailru_workspace_harness.js"],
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
        self.assertIn("Mail.ru workspace and collapsible sections: 7 OK", result.stdout)

    def test_visible_interface_wording_uses_russian_labels(self) -> None:
        local = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        status = (PROJECT_ROOT / "web/status-dashboard.html").read_text(encoding="utf-8")
        for marker in (
            "AIC · ЛОКАЛЬНЫЙ ПЕРСОНАЛЬНЫЙ ТЕРМИНАЛ",
            "СОСТОЯНИЕ ЯДРА",
            "02 / ЗАДАЧИ",
            "03 / ЧАТ",
            "06 / ПРОФИЛЬ",
            "05 / ЗНАНИЯ",
            "ТЕРМИНАЛ ГОТОВ // ОЖИДАЮ ВВОД",
            "Фоновая проверка IMAP только для чтения",
            "interfaceLabel('memoryKind',item.kind)",
            "interfaceLabel('service',s.service.status)",
        ):
            with self.subTest(local_marker=marker):
                self.assertIn(marker, local)
        for marker in (
            "AIC · ТЕРМИНАЛ МОНИТОРИНГА",
            "ТОЛЬКО ЧТЕНИЕ // БЕЗ УДАЛЁННОГО УПРАВЛЕНИЯ",
            "00 / ЯДРО",
            "ДАННЫЕ · ЛОКАЛЬНО",
            "ОЖИДАНИЕ СНИМКА",
        ):
            with self.subTest(status_marker=marker):
                self.assertIn(marker, status)
        for old in (
            "AIC · PERSONAL COMPUTING TERMINAL",
            "06 / CORE STATUS",
            "09 / TASK QUEUE",
            "01 / LOCAL CHAT",
            "Agent Skills",
            "явный read-only",
        ):
            with self.subTest(old_local_marker=old):
                self.assertNotIn(old, local)
        for old in (
            "AIC · STATUS TERMINAL",
            "READ-ONLY // NO REMOTE CONTROLS",
            "00 / CORE",
            "LIVE · ЛОКАЛЬНО",
            "WAITING FOR SNAPSHOT",
        ):
            with self.subTest(old_status_marker=old):
                self.assertNotIn(old, status)

    def test_status_navigation_targets_real_sections_and_filter_placement(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        parser = DashboardStructureParser()
        parser.feed(page)
        ids = set(parser.ids)
        self.assertEqual(len(parser.ids), len(ids), "dashboard IDs must be unique")
        # The separate status-card block (07) was merged into the menu and the details section.
        expected_links: set[str] = set()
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
        self.assertIn(".work-controls-frame{display:flex", page)



class WorkRegistryDashboardTests(unittest.TestCase):
    def test_work_registry_block_is_present_and_renders_safely(self) -> None:
        page = (PROJECT_ROOT / "web/local-dashboard.html").read_text(encoding="utf-8")
        parser = DashboardStructureParser()
        parser.feed(page)
        ids = set(parser.ids)
        for expected in (
            "work-registry",
            "work-cycle-toggle",
            "work-cycle-tick",
            "work-cycle-kill",
            "work-items-list",
            "work-item-form",
            "work-mode-card",
            "work-expand-all",
            "work-wizard",
            "service-block",
            "work-list-frame",
            "work-list-count",
        ):
            with self.subTest(id=expected):
                self.assertIn(expected, ids)
        self.assertEqual(len(parser.ids), len(set(parser.ids)), "dashboard IDs must stay unique")
        self.assertNotIn('id="work-current"', page, "separate queue block must stay removed")
        self.assertNotIn(".nav-tasks{background", page, "menu item must not be permanently orange")
        head = page[page.index('id="tasks-panel"'):page.index('id="work-registry"')]
        for expected in ("work-cycle-toggle", "work-cycle-tick", "work-cycle-kill", "work-controls-frame"):
            self.assertIn(expected, head, "cycle controls must sit in the framed section header")
        self.assertIn('id="work-running-count"', page)
        self.assertIn(".nav-tasks.needs-attention", page)
        self.assertIn("Остановить всё", page)
        self.assertIn("/v1/work-cycle/kill-switch", page)
        self.assertNotIn("innerHTML", page[page.index("const workStatusLabels="):page.index("$('work-items-refresh')")])

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the dashboard DOM harness")
    def test_work_registry_dom_harness(self) -> None:
        result = subprocess.run(
            ["node", "tests/dashboard_work_harness.js"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("Work registry DOM scenarios: 8 OK", result.stdout)


if __name__ == "__main__":
    unittest.main()


class DashboardScriptOrderTests(unittest.TestCase):
    """Top-level startup calls must only use functions declared in the same <script> block.

    Function declarations in a later classic <script> do not exist yet when an
    earlier block runs; a startup call to them throws before any loader starts.
    """

    def test_startup_promise_all_only_calls_functions_from_its_own_script(self) -> None:
        import re

        page = (PROJECT_ROOT / "web" / "local-dashboard.html").read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", page, flags=re.S)
        startup = [script for script in scripts if "Promise.all([loadStatus(),loadTasks()" in script]
        self.assertEqual(len(startup), 1, "exactly one script must start the dashboard loaders")
        body = startup[0]
        start = body.index("Promise.all([loadStatus(),loadTasks()")
        call = body[start : body.index("])", start) + 1]
        call = call.replace("Promise.all(", "")
        called = set(re.findall(r"\b([A-Za-z_]\w*)\(", call))
        declared = set(re.findall(r"function\s+([A-Za-z_]\w*)\s*\(", body))
        missing = sorted(name for name in called if name not in declared)
        self.assertEqual(missing, [], "startup loaders must be declared in the same script block")
