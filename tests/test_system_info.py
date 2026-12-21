from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.system_info import system_context_text, system_snapshot


class SystemInfoTests(unittest.TestCase):
    def test_snapshot_contains_local_utc_and_msk_plus_basic_machine_facts(self) -> None:
        with (
            patch("app.system_info._memory_bytes", return_value=(16 * 1024**3, 6 * 1024**3)),
            patch("app.system_info.platform.processor", return_value="Example CPU"),
            patch("app.system_info.platform.python_version", return_value="3.13.1"),
            patch("app.system_info.os.cpu_count", return_value=8),
        ):
            snapshot = system_snapshot("qwen-local")
        self.assertIn("T", snapshot["local_time"])
        self.assertTrue(snapshot["utc_time"].endswith("Z"))
        self.assertIn("+03:00", snapshot["msk_time"])
        self.assertEqual(snapshot["configured_model"], "qwen-local")
        self.assertEqual(snapshot["physical_memory_total"], "16.0 GiB")
        self.assertEqual(snapshot["physical_memory_available"], "6.0 GiB")
        self.assertEqual(snapshot["processor"], "Example CPU")
        self.assertEqual(snapshot["logical_cpu_count"], 8)
        self.assertEqual(snapshot["python_version"], "3.13.1")
        self.assertIn("not verified", snapshot["time_source"])
        self.assertFalse({"hostname", "username", "ip_address", "serial_number", "path"}.intersection(snapshot))

    def test_windows_snapshot_reports_product_name_and_build(self) -> None:
        with (
            patch("app.system_info.platform.system", return_value="Windows"),
            patch("app.system_info.platform.release", return_value="10"),
            patch("app.system_info.platform.win32_ver", return_value=("10", "10.0.22631", "", "")),
            patch("app.system_info.sys.getwindowsversion", return_value=SimpleNamespace(major=10, minor=0, build=22631), create=True),
        ):
            snapshot = system_snapshot("local-model")
            context = system_context_text("local-model")
        self.assertIn("Windows 11", snapshot["operating_system"])
        self.assertEqual(snapshot["windows_version"], "10.0.22631 (build 22631)")
        self.assertIn("Версия Windows: 10.0.22631", context)

    def test_local_context_is_explicit_about_clock_source_and_timezone(self) -> None:
        text = system_context_text("local-model")
        self.assertIn("Системное время ПК", text)
        self.assertIn("UTC/GMT", text)
        self.assertIn("MSK (UTC+3)", text)
        self.assertIn("синхронизация с сетью отдельно не проверялась", text)
        self.assertIn("CPU:", text)
        self.assertIn("Python:", text)
        self.assertIn("local-model", text)


if __name__ == "__main__":
    unittest.main()
