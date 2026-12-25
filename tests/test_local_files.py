from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.database import SQLiteStore
from app.local_files import (
    ALLOWED_EXTENSIONS,
    MAX_FILE_BYTES,
    MAX_FILES_PER_SCAN,
    MAX_KNOWLEDGE_CHARS,
    LocalFileError,
    LocalFileReader,
    LocalFilesUnavailable,
)


class LocalFileReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "data" / "aic-files"
        self.reader = LocalFileReader(self.root, root_label="data/aic-files")

    @staticmethod
    def _create_directory_link(link: Path, target: Path) -> bool:
        try:
            link.symlink_to(target, target_is_directory=True)
            return True
        except (OSError, NotImplementedError):
            if os.name != "nt":
                return False
            command = f'mklink /J "{link}" "{target}"'
            result = subprocess.run(
                ["cmd.exe", "/c", command],
                capture_output=True,
                text=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return result.returncode == 0

    def test_ensure_root_creates_only_the_dedicated_directory(self) -> None:
        self.assertFalse(self.root.exists())
        self.reader.ensure_root()
        self.assertTrue(self.root.is_dir())
        self.assertEqual(self.reader.scan()["root_label"], "data/aic-files")
        self.assertEqual(self.reader.scan()["files"], [])

    def test_recursive_scan_lists_only_allowed_regular_files_and_metadata(self) -> None:
        nested = self.root / "notes"
        nested.mkdir(parents=True)
        (nested / "guide.MD").write_text("local test content", encoding="utf-8")
        (self.root / "table.csv").write_text("name,value\na,1\n", encoding="utf-8")
        (self.root / "data.json").write_text('{"ok":true}', encoding="utf-8")
        (self.root / "readme.txt").write_text("plain text", encoding="utf-8")
        (self.root / "program.py").write_text("print('not read')", encoding="utf-8")

        result = self.reader.scan()

        paths = {item["relative_path"] for item in result["files"]}
        self.assertEqual(paths, {"notes/guide.MD", "table.csv", "data.json", "readme.txt"})
        self.assertTrue(all(item["size_bytes"] > 0 for item in result["files"]))
        self.assertEqual(set(result["allowed_extensions"]), set(ALLOWED_EXTENSIONS))
        self.assertEqual(result["skipped"]["unsupported_type"], 1)
        self.assertNotIn("local test content", str(result))
        self.assertNotIn(str(self.root), str(result))

    def test_preview_redacts_credentials_in_text_json_and_csv(self) -> None:
        self.root.mkdir(parents=True)
        fixtures = {
            "note.txt": "public note\napi_key=fixture-secret-value\nBearer abcdefghijklmnop123456\n",
            "keys.json": '{"safe":"visible","client_secret":"json-secret","nested":{"access_token":"nested-secret"}}',
            "keys.csv": "name,api_key,note\nalice,csv-secret,hello\n",
        }
        for name, content in fixtures.items():
            (self.root / name).write_text(content, encoding="utf-8")

        for name, secret_markers in {
            "note.txt": ("fixture-secret-value", "abcdefghijklmnop123456"),
            "keys.json": ("json-secret", "nested-secret"),
            "keys.csv": ("csv-secret",),
        }.items():
            with self.subTest(file=name):
                preview = self.reader.preview(name)
                self.assertEqual(preview["relative_path"], name)
                self.assertEqual(len(preview["content_sha256"]), 64)
                self.assertGreater(preview["redactions"], 0)
                self.assertIn("[REDACTED]", preview["preview_text"])
                for marker in secret_markers:
                    self.assertNotIn(marker, preview["preview_text"])

    def test_preview_supports_utf8_bom_and_utf16_bom(self) -> None:
        self.root.mkdir(parents=True)
        (self.root / "utf8.txt").write_bytes(b"\xef\xbb\xbfhello")
        (self.root / "utf16.txt").write_bytes("привет".encode("utf-16"))
        self.assertEqual(self.reader.preview("utf8.txt")["preview_text"], "hello")
        self.assertEqual(self.reader.preview("utf16.txt")["preview_text"], "привет")

    def test_windows_path_and_descriptor_ctime_difference_is_tolerated(self) -> None:
        self.root.mkdir(parents=True)
        (self.root / "stable.txt").write_text("stable file content", encoding="utf-8")
        real_fstat = os.fstat

        def descriptor_stat(fd: int) -> SimpleNamespace:
            info = real_fstat(fd)
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_size=info.st_size,
                st_nlink=info.st_nlink,
                st_ino=info.st_ino,
                st_dev=info.st_dev,
                st_mtime_ns=info.st_mtime_ns,
                st_ctime_ns=info.st_ctime_ns + 1_000_000,
            )

        with patch("app.local_files._WINDOWS", True), patch(
            "app.local_files.os.fstat", side_effect=descriptor_stat
        ):
            preview = self.reader.preview("stable.txt")
        self.assertEqual(preview["preview_text"], "stable file content")

    def test_chunks_preserve_full_sanitized_text_and_respect_knowledge_limit(self) -> None:
        self.root.mkdir(parents=True)
        content = ("строка для локального индекса\n" * 900).strip()
        (self.root / "long.md").write_text(content, encoding="utf-8")

        preview = self.reader.preview("long.md")

        chunks = preview["chunks"]
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), preview["preview_text"])
        self.assertEqual(preview["character_count"], len(content))
        self.assertTrue(all(0 < len(chunk) <= MAX_KNOWLEDGE_CHARS for chunk in chunks))
        self.assertEqual(preview["chunk_count"], len(chunks))

    def test_traversal_absolute_paths_and_unsupported_files_are_rejected(self) -> None:
        self.root.mkdir(parents=True)
        (self.root / "safe.txt").write_text("safe", encoding="utf-8")
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        rejected_paths = (
            "../outside.txt",
            r"..\outside.txt",
            r"C:\outside.txt",
            r"\\server\share\secret.txt",
            "/etc/passwd",
            "nested/../../outside.txt",
        )
        for value in rejected_paths:
            with self.subTest(path=value), self.assertRaises(LocalFileError):
                self.reader.preview(value)
        (self.root / "script.exe").write_text("not allowed", encoding="utf-8")
        with self.assertRaises(LocalFileError):
            self.reader.preview("script.exe")

    def test_symlinks_are_not_listed_or_followed(self) -> None:
        self.root.mkdir(parents=True)
        outside = Path(self.temp.name) / "outside.txt"
        outside.write_text("outside secret", encoding="utf-8")
        outside_directory = Path(self.temp.name) / "outside-directory"
        outside_directory.mkdir()
        (outside_directory / "nested.txt").write_text("outside nested secret", encoding="utf-8")
        link = self.root / "linked.txt"
        directory_link = self.root / "linked-directory"
        file_symlink_created = False
        try:
            link.symlink_to(outside)
            file_symlink_created = True
        except (OSError, NotImplementedError):
            # Windows may require Developer Mode or elevation for file symlinks;
            # the directory junction below still exercises reparse-point blocking.
            pass
        if not self._create_directory_link(directory_link, outside_directory):
            self.skipTest("Could not create a symlink or junction in this environment.")

        result = self.reader.scan()
        paths = {item["relative_path"] for item in result["files"]}
        if file_symlink_created:
            self.assertNotIn("linked.txt", paths)
            with self.assertRaises(LocalFileError):
                self.reader.preview("linked.txt")
        self.assertNotIn("linked-directory/nested.txt", paths)
        expected_link_count = 1 + int(file_symlink_created)
        self.assertEqual(result["skipped"]["links_or_reparse_points"], expected_link_count)
        with self.assertRaises(LocalFileError):
            self.reader.preview("linked-directory/nested.txt")

    def test_oversized_files_are_skipped_and_preview_is_blocked(self) -> None:
        self.root.mkdir(parents=True)
        (self.root / "large.txt").write_bytes(b"x" * (MAX_FILE_BYTES + 1))

        result = self.reader.scan()

        self.assertEqual(result["files"], [])
        self.assertEqual(result["skipped"]["oversized"], 1)
        with self.assertRaises(LocalFileError) as error:
            self.reader.preview("large.txt")
        self.assertEqual(error.exception.code, "file_too_large")

    def test_scan_is_capped_at_twenty_files(self) -> None:
        self.root.mkdir(parents=True)
        for index in range(MAX_FILES_PER_SCAN + 5):
            (self.root / f"{index:03}.txt").write_text("x", encoding="utf-8")
        result = self.reader.scan()
        self.assertEqual(len(result["files"]), MAX_FILES_PER_SCAN)
        self.assertTrue(result["traversal_limited"])

    def test_directory_entry_walk_has_its_own_hard_limit(self) -> None:
        self.root.mkdir(parents=True)
        for index in range(2_100):
            (self.root / f"{index:04}.bin").write_text("x", encoding="utf-8")
        result = self.reader.scan()
        self.assertEqual(result["files"], [])
        self.assertEqual(result["entries_examined"], 2_000)
        self.assertTrue(result["traversal_limited"])
        self.assertEqual(result["skipped"]["unsupported_type"], 2_000)

    def test_invalid_encoding_and_malformed_json_fail_closed(self) -> None:
        self.root.mkdir(parents=True)
        (self.root / "broken.txt").write_bytes(b"\xff\xfe\x80")
        (self.root / "broken.json").write_text('{"password":', encoding="utf-8")
        with self.assertRaises(LocalFileError) as encoding_error:
            self.reader.preview("broken.txt")
        self.assertEqual(encoding_error.exception.code, "unsupported_text_encoding")
        with self.assertRaises(LocalFileError) as json_error:
            self.reader.preview("broken.json")
        self.assertEqual(json_error.exception.code, "invalid_json")

    def test_selected_root_must_be_absolute_existing_and_plain(self) -> None:
        selected = Path(self.temp.name) / "selected"
        selected.mkdir()
        self.assertEqual(LocalFileReader.validate_selected_root(selected), selected.resolve())
        with self.assertRaises(LocalFilesUnavailable):
            LocalFileReader.validate_selected_root("relative-folder")
        with self.assertRaises(LocalFilesUnavailable):
            LocalFileReader.validate_selected_root(Path(selected.anchor))

    def test_reparse_root_fails_closed(self) -> None:
        base = Path(self.temp.name)
        actual = base / "actual"
        actual.mkdir()
        alias = base / "alias"
        if not self._create_directory_link(alias, actual):
            self.skipTest("Could not create a directory symlink or junction in this environment.")
        with self.assertRaises(LocalFilesUnavailable):
            LocalFileReader(alias).ensure_root()
        with self.assertRaises(LocalFilesUnavailable):
            LocalFileReader.validate_selected_root(alias)


class LocalFileKnowledgeStoreTests(unittest.TestCase):
    def test_confirmed_batch_is_atomic_candidate_only_and_not_exported(self) -> None:
        with TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "assistant.sqlite3")
            store.initialize()
            chunks = [
                ("plan.md (часть 1/2)", "Untrusted first chunk", "plan.md"),
                ("plan.md (часть 2/2)", "Untrusted second chunk", "plan.md"),
            ]

            saved = store.add_local_file_candidates(chunks)

            self.assertEqual(len(saved), 2)
            self.assertTrue(all(item["source_type"] == "local_file" for item in saved))
            self.assertTrue(all(item["status"] == "candidate" for item in saved))
            self.assertTrue(all(item["storage_permission"] == "unknown" for item in saved))
            self.assertEqual(store.search_knowledge("Untrusted", status="candidate")[0]["content"], "Untrusted first chunk")
            self.assertEqual(store.get_prompt_context(10_000, query="Untrusted"), [])
            bundle = store.export_portable_bundle()
            self.assertEqual(bundle["knowledge"], [])
            journal = store.list_journal(10)
            self.assertIn("2", journal[0]["summary"])
            self.assertNotIn("Untrusted", journal[0]["summary"])

    def test_invalid_batch_is_rejected_before_any_write(self) -> None:
        with TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "assistant.sqlite3")
            store.initialize()
            invalid_batches = (
                [("valid.md", "valid", "valid.md"), ("invalid.md", "x" * 12_001, "invalid.md")],
                [("outside.md", "no", r"C:\\outside.md")],
                [("traversal.md", "no", "../outside.md")],
            )
            for chunks in invalid_batches:
                with self.subTest(chunks=chunks[-1][0]), self.assertRaises(ValueError):
                    store.add_local_file_candidates(chunks)
            self.assertEqual(store.list_knowledge(None, 100), [])
            self.assertEqual(store.list_journal(100), [])

    def test_database_failure_rolls_back_every_chunk_and_journal_event(self) -> None:
        with TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "assistant.sqlite3")
            store.initialize()
            with store._connection() as connection:
                connection.execute(
                    """CREATE TRIGGER fail_local_file_candidate
                       BEFORE INSERT ON knowledge_entries
                       WHEN NEW.source_type = 'local_file' AND NEW.title = 'fail.md'
                       BEGIN SELECT RAISE(ABORT, 'test transaction failure'); END"""
                )
            with self.assertRaises(sqlite3.IntegrityError):
                store.add_local_file_candidates(
                    [("ok.md", "first", "ok.md"), ("fail.md", "second", "fail.md")]
                )
            self.assertEqual(store.list_knowledge(None, 100), [])
            self.assertEqual(store.list_journal(100), [])

    def test_allowed_roots_persist_until_owner_removes_them_and_are_not_exported(self) -> None:
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "assistant.sqlite3"
            selected_path = str(Path(directory) / "owner-selected")
            store = SQLiteStore(database_path)
            store.initialize()

            added = store.add_allowed_local_file_root(selected_path)
            duplicate = store.add_allowed_local_file_root(selected_path)
            self.assertEqual(duplicate["id"], added["id"])
            self.assertEqual(len(store.list_allowed_local_file_roots()), 1)
            self.assertEqual(store.status_summary()["schema_version"], 11)

            reopened = SQLiteStore(database_path)
            reopened.initialize()
            self.assertEqual(reopened.list_allowed_local_file_roots(), [added])
            bundle = reopened.export_portable_bundle()
            self.assertNotIn("allowed_local_file_roots", bundle)
            self.assertNotIn(selected_path, str(bundle))
            self.assertNotIn(selected_path, str(reopened.list_journal(10)))

            self.assertTrue(reopened.delete_allowed_local_file_root(added["id"]))
            self.assertFalse(reopened.delete_allowed_local_file_root(added["id"]))
            self.assertEqual(reopened.list_allowed_local_file_roots(), [])
            self.assertNotIn(selected_path, str(reopened.list_journal(10)))

    def test_schema_v2_database_migrates_the_allowed_root_table(self) -> None:
        with TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "assistant.sqlite3")
            store.initialize()
            with store._connection() as connection:
                with connection:
                    connection.execute("DROP TABLE allowed_local_file_roots")
                    connection.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")

            store.initialize()

            with store._connection() as connection:
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'allowed_local_file_roots'"
                ).fetchone()
                version = connection.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()[0]
            self.assertIsNotNone(table)
            self.assertEqual(version, "11")


if __name__ == "__main__":
    unittest.main()
