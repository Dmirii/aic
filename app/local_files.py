from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from queue import Queue
from threading import Lock, Thread
from typing import Any


ALLOWED_EXTENSIONS = frozenset({".txt", ".md", ".csv", ".json"})
MAX_FILES_PER_SCAN = 20
MAX_FILE_BYTES = 1_048_576
MAX_DIRECTORY_ENTRIES = 2_000
MAX_DIRECTORY_DEPTH = 16
MAX_KNOWLEDGE_CHARS = 12_000
MAX_SANITIZED_BYTES = 2 * MAX_FILE_BYTES
MAX_JSON_NODES = 100_000
MAX_JSON_DEPTH = 32
_WINDOWS = os.name == "nt"

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key|access[_-]?key)"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?im)(\b[\w-]*(?:api[_-]?key|access[_-]?key|password|passwd|secret|token|"
    r"authorization|cookie|credential|private[_-]?key)[\w-]*\b\s*[:=]\s*)"
    r"(?:\"(?:\\.|[^\"])*\"|'(?:\\.|[^'])*'|[^,\r\n;]+)"
)
_SECRET_TOKEN_RE = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"
    r"|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}"
    r"|ya29\.[A-Za-z0-9._-]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}"
    r"|https?://[^/\s:@]+:[^/\s@]+@)"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )*PRIVATE KEY-----.*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")


class LocalFileError(ValueError):
    """A local file operation was blocked or its input could not be safely read."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class LocalFilesUnavailable(RuntimeError):
    """An approved local folder could not be prepared or read safely."""


_FOLDER_PICKER_LOCK = Lock()


def pick_windows_folder() -> str | None:
    """Open a native Windows folder chooser and return the owner's selection.

    Tk is created and destroyed on a dedicated thread so this synchronous route
    does not touch Uvicorn's event-loop thread. The selected path is still
    validated and reparse-checked before it can enter the local allowlist.
    """
    if not _WINDOWS:
        raise LocalFilesUnavailable("The native folder chooser is available only on Windows.")
    if not _FOLDER_PICKER_LOCK.acquire(blocking=False):
        raise LocalFilesUnavailable("A folder chooser is already open.")

    result: Queue[tuple[str, str | None]] = Queue(maxsize=1)

    def show_dialog() -> None:
        root = None
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except tk.TclError:
                pass
            selected = filedialog.askdirectory(
                parent=root,
                title="Выберите папку для локального анализа AIC",
                mustexist=True,
            )
            result.put(("selected", selected or None))
        except Exception:
            result.put(("error", None))
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass

    try:
        thread = Thread(target=show_dialog, name="aic-folder-picker", daemon=True)
        thread.start()
        thread.join()
        status, selected = result.get_nowait()
        if status != "selected":
            raise LocalFilesUnavailable("The Windows folder chooser could not be opened.")
        return selected
    finally:
        _FOLDER_PICKER_LOCK.release()


class LocalFileReader:
    """Read-only reader constrained to one explicitly approved directory.

    It rejects absolute file paths, never follows symlinks/junctions, never
    writes to source files, and bounds directory traversal and file reads.
    Each root is scanned only when the owner explicitly requests a scan.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        create_root: bool = True,
        root_label: str | None = None,
    ) -> None:
        self.root = Path(root).expanduser().absolute()
        self.create_root = create_root
        self.root_label = root_label or self.root.name or "approved folder"
        self._resolved_root: Path | None = None

    @classmethod
    def validate_selected_root(cls, root: Path | str) -> Path:
        """Canonicalize an existing user-selected local directory safely."""
        try:
            candidate = Path(root).expanduser()
            if not candidate.is_absolute():
                raise LocalFilesUnavailable("The selected folder path must be absolute.")
            candidate = candidate.absolute()
            if _WINDOWS:
                windows_path = PureWindowsPath(str(candidate))
                if windows_path.drive.startswith("\\\\"):
                    raise LocalFilesUnavailable("Network paths are not allowed as local-file roots.")
                if re.fullmatch(r"[A-Za-z]:", windows_path.drive):
                    try:
                        import ctypes

                        drive_type = ctypes.windll.kernel32.GetDriveTypeW(
                            ctypes.c_wchar_p(f"{windows_path.drive}\\")
                        )
                    except Exception:
                        raise LocalFilesUnavailable("The selected drive could not be verified safely.") from None
                    # DRIVE_UNKNOWN, DRIVE_NO_ROOT_DIR and DRIVE_REMOTE fail closed.
                    if drive_type in {0, 1, 4}:
                        raise LocalFilesUnavailable("Network or unavailable drives are not allowed as local-file roots.")
            if cls._has_reparse_component(candidate) or not candidate.is_dir():
                raise LocalFilesUnavailable("The selected folder is not a plain local directory.")
            resolved = candidate.resolve(strict=True)
            if not resolved.is_dir() or resolved == Path(resolved.anchor):
                raise LocalFilesUnavailable("The selected folder cannot be used as a local-file root.")
            return resolved
        except LocalFilesUnavailable:
            raise
        except (OSError, RuntimeError, TypeError, ValueError):
            raise LocalFilesUnavailable("The selected folder is unavailable.") from None

    def ensure_root(self) -> None:
        """Create the default root if configured, then reject reparse ancestors."""
        try:
            if self.create_root:
                if self._has_reparse_component(self.root.parent):
                    raise LocalFilesUnavailable("The approved local-file root has a reparse-point ancestor.")
                self.root.mkdir(parents=True, exist_ok=True)
            if self._has_reparse_component(self.root) or not self.root.is_dir():
                raise LocalFilesUnavailable("The approved local-file root is not a plain directory.")
            resolved_root = self.root.resolve(strict=True)
            if not resolved_root.is_dir():
                raise LocalFilesUnavailable("The approved local-file root is unavailable.")
            self._resolved_root = resolved_root
        except LocalFilesUnavailable:
            raise
        except (OSError, RuntimeError, ValueError):
            raise LocalFilesUnavailable("The approved local-file root is unavailable.") from None

    def scan(self) -> dict[str, Any]:
        """Return bounded metadata for eligible files; never reads file contents."""
        root = self._require_root()
        pending: list[tuple[Path, int]] = [(root, 0)]
        files: list[dict[str, Any]] = []
        skipped = {
            "unsupported_type": 0,
            "oversized": 0,
            "links_or_reparse_points": 0,
            "unreadable_or_non_regular": 0,
            "depth_limit": 0,
        }
        entries_seen = 0
        traversal_limited = False

        while pending and len(files) < MAX_FILES_PER_SCAN:
            directory, depth = pending.pop()
            try:
                if self._is_reparse_point(directory) or not stat.S_ISDIR(directory.lstat().st_mode):
                    skipped["links_or_reparse_points"] += 1
                    continue
                remaining = MAX_DIRECTORY_ENTRIES - entries_seen
                names: list[str] = []
                with os.scandir(directory) as iterator:
                    for directory_entry in iterator:
                        if len(names) >= remaining:
                            traversal_limited = True
                            break
                        names.append(directory_entry.name)
                names.sort(key=str.casefold)
            except OSError:
                skipped["unreadable_or_non_regular"] += 1
                continue

            entries_seen += len(names)
            subdirectories: list[Path] = []
            for entry_index, entry_name in enumerate(names):
                entry = directory / entry_name
                if self._is_reparse_point(entry):
                    skipped["links_or_reparse_points"] += 1
                    continue
                try:
                    info = entry.lstat()
                except OSError:
                    skipped["unreadable_or_non_regular"] += 1
                    continue

                if stat.S_ISDIR(info.st_mode):
                    if depth >= MAX_DIRECTORY_DEPTH:
                        skipped["depth_limit"] += 1
                    else:
                        subdirectories.append(entry)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    skipped["unreadable_or_non_regular"] += 1
                    continue
                if entry.suffix.lower() not in ALLOWED_EXTENSIONS:
                    skipped["unsupported_type"] += 1
                    continue
                if info.st_size < 0 or info.st_size > MAX_FILE_BYTES:
                    skipped["oversized"] += 1
                    continue
                if info.st_nlink > 1:
                    skipped["links_or_reparse_points"] += 1
                    continue
                try:
                    relative_path = entry.relative_to(root).as_posix()
                except ValueError:
                    skipped["unreadable_or_non_regular"] += 1
                    continue
                if len(relative_path) > 512:
                    skipped["unreadable_or_non_regular"] += 1
                    continue
                files.append({"relative_path": relative_path, "size_bytes": int(info.st_size)})
                if len(files) >= MAX_FILES_PER_SCAN:
                    # We have to report if items remain without examining them.
                    traversal_limited = traversal_limited or bool(subdirectories) or entry_index + 1 < len(names)
                    break

            pending.extend((subdirectory, depth + 1) for subdirectory in reversed(subdirectories))
            if traversal_limited:
                break

        return {
            "root_label": self.root_label,
            "allowed_extensions": sorted(ALLOWED_EXTENSIONS),
            "max_files_per_scan": MAX_FILES_PER_SCAN,
            "max_file_bytes": MAX_FILE_BYTES,
            "files": files,
            "entries_examined": min(entries_seen, MAX_DIRECTORY_ENTRIES),
            "traversal_limited": traversal_limited or bool(pending),
            "skipped": skipped,
        }

    def preview(self, relative_path: str) -> dict[str, Any]:
        """Read, normalize and redact a listed file; return the exact text to store."""
        candidate, before = self._resolve_file(relative_path)
        data = self._read_bounded(candidate, before)
        content_sha256 = hashlib.sha256(data).hexdigest()
        text = self._decode_text(data)
        sanitized, redactions = self._sanitize_by_extension(candidate.suffix.lower(), text)
        if not sanitized.strip():
            raise LocalFileError("empty_file")
        if len(sanitized.encode("utf-8")) > MAX_SANITIZED_BYTES:
            raise LocalFileError("sanitized_content_too_large")
        chunks = self._chunk_text(sanitized)
        if not chunks:
            raise LocalFileError("empty_file")
        return {
            "relative_path": candidate.relative_to(self._require_root()).as_posix(),
            "size_bytes": len(data),
            "content_sha256": content_sha256,
            "character_count": len(sanitized),
            "redactions": redactions,
            "chunk_count": len(chunks),
            "preview_text": sanitized,
            "chunks": chunks,
        }

    @staticmethod
    def _chunk_text(text: str) -> tuple[str, ...]:
        chunks: list[str] = []
        start = 0
        while start < len(text):
            end = min(start + MAX_KNOWLEDGE_CHARS, len(text))
            if end < len(text):
                newline = text.rfind("\n", start + MAX_KNOWLEDGE_CHARS // 2, end)
                if newline > start:
                    end = newline + 1
            chunks.append(text[start:end])
            start = end
        return tuple(chunks)

    def _require_root(self) -> Path:
        if self._resolved_root is None:
            self.ensure_root()
        assert self._resolved_root is not None
        return self._resolved_root

    def _resolve_file(self, relative_path: str) -> tuple[Path, os.stat_result]:
        root = self._require_root()
        if not isinstance(relative_path, str) or not relative_path or len(relative_path) > 512:
            raise LocalFileError("invalid_path")
        if any(ord(character) < 32 or ord(character) == 127 for character in relative_path):
            raise LocalFileError("invalid_path")

        normalized = relative_path.replace("\\", "/")
        windows_path = PureWindowsPath(relative_path)
        if (
            normalized.startswith("/")
            or normalized.startswith("//")
            or _DRIVE_PATH_RE.match(normalized)
            or windows_path.is_absolute()
            or windows_path.drive
            or ":" in normalized
        ):
            raise LocalFileError("invalid_path")
        parts = normalized.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise LocalFileError("invalid_path")

        candidate = root
        for part in parts:
            candidate = candidate / part
            if self._is_reparse_point(candidate):
                raise LocalFileError("path_not_allowed")

        try:
            link_info = candidate.lstat()
            if not stat.S_ISREG(link_info.st_mode) or link_info.st_nlink > 1:
                raise LocalFileError("not_a_regular_file")
            if candidate.suffix.lower() not in ALLOWED_EXTENSIONS:
                raise LocalFileError("unsupported_type")
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(root)
            if resolved != candidate:
                # The directory tree is not permitted to resolve through links.
                raise LocalFileError("path_not_allowed")
        except LocalFileError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise LocalFileError("not_found") from None
        if link_info.st_size < 0 or link_info.st_size > MAX_FILE_BYTES:
            raise LocalFileError("file_too_large")
        return candidate, link_info

    def _read_bounded(self, candidate: Path, before: os.stat_result) -> bytes:
        self._resolve_file(candidate.relative_to(self._require_root()).as_posix())
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(candidate, flags)
            try:
                opened = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_size < 0
                    or opened.st_size > MAX_FILE_BYTES
                    or opened.st_nlink > 1
                    or (before.st_ino and opened.st_ino != before.st_ino)
                    or (before.st_dev and opened.st_dev != before.st_dev)
                    or opened.st_size != before.st_size
                    or opened.st_mtime_ns != before.st_mtime_ns
                    # Windows reports path and descriptor ctime differently (creation
                    # time vs metadata-change time); identity, size and mtime remain
                    # the portable cross-checks there.
                    or (not _WINDOWS and opened.st_ctime_ns != before.st_ctime_ns)
                ):
                    raise LocalFileError("file_changed_or_not_regular")
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    data = stream.read(MAX_FILE_BYTES + 1)
                after = os.fstat(descriptor)
                if (
                    len(data) > MAX_FILE_BYTES
                    or after.st_size != opened.st_size
                    or after.st_mtime_ns != opened.st_mtime_ns
                    or (not _WINDOWS and after.st_ctime_ns != opened.st_ctime_ns)
                ):
                    raise LocalFileError("file_changed_or_too_large")
                return data
            finally:
                os.close(descriptor)
        except LocalFileError:
            raise
        except OSError:
            raise LocalFileError("read_failed") from None

    @classmethod
    def _has_reparse_component(cls, path: Path) -> bool:
        components: list[Path] = []
        current = path
        while True:
            components.append(current)
            parent = current.parent
            if parent == current:
                break
            current = parent
        return any(cls._is_reparse_point(component) for component in reversed(components))

    @staticmethod
    def _is_reparse_point(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
            is_junction = getattr(path, "is_junction", None)
            if callable(is_junction) and is_junction():
                return True
            info = path.lstat()
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            return bool(getattr(info, "st_file_attributes", 0) & reparse_flag)
        except FileNotFoundError:
            return False
        except OSError:
            return True

    @staticmethod
    def _decode_text(data: bytes) -> str:
        try:
            if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
                text = data.decode("utf-32")
            elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = data.decode("utf-16")
            else:
                text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise LocalFileError("unsupported_text_encoding") from None
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        return _CONTROL_RE.sub(" ", normalized)

    def _sanitize_by_extension(self, extension: str, text: str) -> tuple[str, int]:
        if extension == ".json":
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, RecursionError, ValueError):
                raise LocalFileError("invalid_json") from None
            sanitized_value, redactions = _redact_json(parsed)
            try:
                sanitized = json.dumps(
                    sanitized_value,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            except (TypeError, ValueError, RecursionError):
                raise LocalFileError("invalid_json") from None
            return sanitized, redactions
        if extension == ".csv":
            return _sanitize_csv(text)
        return _redact_inline(text)


def _redact_inline(value: str) -> tuple[str, int]:
    redactions = 0
    value, count = _PRIVATE_KEY_RE.subn("[REDACTED PRIVATE KEY]", value)
    redactions += count
    value, count = _SECRET_ASSIGNMENT_RE.subn(r"\1[REDACTED]", value)
    redactions += count
    value, count = _SECRET_TOKEN_RE.subn("[REDACTED]", value)
    redactions += count
    return value, redactions


def _redact_json(value: Any) -> tuple[Any, int]:
    budget = [MAX_JSON_NODES]

    def visit(item: Any, depth: int) -> tuple[Any, int]:
        budget[0] -= 1
        if budget[0] < 0 or depth > MAX_JSON_DEPTH:
            raise LocalFileError("json_structure_too_complex")
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            count = 0
            for key, child in item.items():
                safe_key, key_redactions = _redact_inline(str(key))
                if _SECRET_KEY_RE.search(str(key)):
                    result[safe_key] = "[REDACTED]"
                    count += 1 + key_redactions
                else:
                    safe_child, child_count = visit(child, depth + 1)
                    result[safe_key] = safe_child
                    count += key_redactions + child_count
            return result, count
        if isinstance(item, list):
            result_list: list[Any] = []
            count = 0
            for child in item:
                safe_child, child_count = visit(child, depth + 1)
                result_list.append(safe_child)
                count += child_count
            return result_list, count
        if isinstance(item, str):
            return _redact_inline(item)
        if item is None or isinstance(item, (bool, int, float)):
            return item, 0
        raise LocalFileError("invalid_json")

    return visit(value, 0)


def _sanitize_csv(text: str) -> tuple[str, int]:
    try:
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        rows: list[list[str]] = []
        for row_number, row in enumerate(reader, start=1):
            if row_number > 10_000 or len(row) > 200 or any(len(cell) > 100_000 for cell in row):
                raise LocalFileError("csv_structure_too_large")
            rows.append(row)
    except LocalFileError:
        raise
    except (csv.Error, UnicodeError, ValueError):
        raise LocalFileError("invalid_csv") from None

    if not rows:
        return "", 0
    headers = rows[0]
    redactions = 0
    sanitized_rows: list[list[str]] = []
    for row_index, row in enumerate(rows):
        sanitized_row: list[str] = []
        for column, cell in enumerate(row):
            if row_index > 0 and column < len(headers) and _SECRET_KEY_RE.search(headers[column]):
                sanitized_row.append("[REDACTED]")
                redactions += int(bool(cell))
            else:
                sanitized_cell, count = _redact_inline(cell)
                sanitized_row.append(sanitized_cell)
                redactions += count
        sanitized_rows.append(sanitized_row)

    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerows(sanitized_rows)
    return output.getvalue(), redactions
