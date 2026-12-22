from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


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


if __name__ == "__main__":
    unittest.main()
