"""Skills: owner-managed folders under skills/<name>/SKILL.md (2026-12-28).

The store is tested in a temporary folder. The API is tested with the same temporary folder,
so the real skills/ folder is never changed by tests.
"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.api import create_app
from app.database import SQLiteStore
from app.settings import PROJECT_ROOT, Settings
from app.skills import SKILLS_ROOT, SkillError, SkillStore


class SkillStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "skills"
        self.store = SkillStore(self.root)

    def test_save_then_read_round_trip(self) -> None:
        self.store.save("web-developer", "Сделать простой сайт.", "1. Уточни цель.\n2. Пиши статические файлы.")
        skill = self.store.get("web-developer")
        self.assertEqual(skill.description, "Сделать простой сайт.")
        self.assertIn("Пиши статические файлы.", skill.body)
        self.assertEqual([row["name"] for row in self.store.list()], ["web-developer"])

    def test_bad_names_are_refused_before_any_path_is_built(self) -> None:
        for name in ("../escape", "Web", "a/b", "", "a" * 65, ".hidden", "name with space"):
            with self.subTest(name=name), self.assertRaises(SkillError):
                self.store.save(name, "Описание.", "Текст.")
        self.assertFalse((Path(self.root).parent / "escape").exists())

    def test_description_must_be_one_short_line(self) -> None:
        with self.assertRaises(SkillError):
            self.store.save("ok-name", "первая строка\nвторая", "Текст.")
        with self.assertRaises(SkillError):
            self.store.save("ok-name", "x" * 301, "Текст.")

    def test_body_limits(self) -> None:
        with self.assertRaises(SkillError):
            self.store.save("ok-name", "Описание.", "   ")
        with self.assertRaises(SkillError):
            self.store.save("ok-name", "Описание.", "x" * 20001)

    def test_file_whose_header_name_differs_from_folder_is_not_a_skill(self) -> None:
        folder = self.root / "real-name"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: other\ndescription: Чужой.\n---\n\nТекст.\n", encoding="utf-8")
        self.assertIsNone(self.store.get("real-name"))
        self.assertEqual(self.store.list(), [])

    def test_delete_removes_the_skill_folder(self) -> None:
        self.store.save("temp-skill", "Временный.", "Текст.")
        self.assertTrue(self.store.delete("temp-skill"))
        self.assertIsNone(self.store.get("temp-skill"))
        self.assertFalse((self.root / "temp-skill").exists())
        self.assertFalse(self.store.delete("temp-skill"))

    def test_shipped_web_developer_skill_is_valid(self) -> None:
        skill = SkillStore(SKILLS_ROOT).get("web-developer")
        self.assertIsNotNone(skill)
        self.assertIn("Это инструкция, а не разрешение", skill.body)


class _Model:
    def model_available(self) -> bool:
        return False

    def chat(self, messages):
        return ""

    def close(self) -> None:
        pass


class SkillApiTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.skills_root = root / "skills"
        settings = replace(
            Settings.from_env(),
            database_path=root / "assistant.sqlite3",
            local_files_root=root / "data" / "aic-files",
            telegram_bot_token=None,
            telegram_allowed_user_ids=frozenset(),
        )
        store = SQLiteStore(settings.database_path)
        store.initialize()
        patcher = mock.patch("app.api.SkillStore", lambda: SkillStore(self.skills_root))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = create_app(settings, store, _Model())

    def _client(self) -> TestClient:
        return TestClient(self.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    def test_create_read_update_delete(self) -> None:
        with self._client() as client:
            created = client.put("/v1/skills/web-developer", json={"description": "Сайт.", "body": "Шаг 1."})
            self.assertEqual(created.status_code, 200)
            self.assertEqual(client.get("/v1/skills").json()[0]["name"], "web-developer")
            self.assertEqual(client.get("/v1/skills/web-developer").json()["body"], "Шаг 1.")
            updated = client.put("/v1/skills/web-developer", json={"description": "Сайт 2.", "body": "Шаг 2."})
            self.assertEqual(updated.json()["description"], "Сайт 2.")
            self.assertEqual(client.delete("/v1/skills/web-developer").status_code, 204)
            self.assertEqual(client.get("/v1/skills/web-developer").status_code, 404)

    def test_bad_input_is_rejected_with_422(self) -> None:
        with self._client() as client:
            self.assertEqual(client.put("/v1/skills/Bad_Name", json={"description": "x", "body": "y"}).status_code, 422)
            self.assertEqual(client.put("/v1/skills/ok-name", json={"description": "a\nb", "body": "y"}).status_code, 422)
            self.assertEqual(client.get("/v1/skills/Bad_Name").status_code, 422)
            # A traversal attempt never reaches the store: the router normalises the path first.
            self.assertEqual(client.get("/v1/skills/..%2Fescape").status_code, 404)

    def test_real_skills_folder_is_untouched_by_api_tests(self) -> None:
        self.assertTrue((PROJECT_ROOT / "skills" / "web-developer" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
