"""Text files written by a task, inside that task's own folder in the AIC folder (`data/aic-files`).

Owner decision 28.12.2026: a task may create files only inside its own folder, the path is checked,
and only text files are allowed. Layout: `<root>/tasks/<work item id>/<file name>`.
Files are never executed. Existing files in the same task folder may be replaced.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

TASKS_DIR_NAME = "tasks"
# Plain names only: no folders, no dots except the extension, no Cyrillic.
TASK_FILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,60}\.(txt|md|html|htm|css|js|json|csv)")
TASK_ID_RE = re.compile(r"[0-9a-f][0-9a-f-]{7,63}")
MAX_TASK_FILE_BYTES = 200_000


class TaskFileError(ValueError):
    """A file name, task id, path or content does not pass the checks. The message is fixed and owner-safe."""


def check_file_name(file_name: str) -> str:
    if not isinstance(file_name, str) or not TASK_FILE_RE.fullmatch(file_name):
        raise TaskFileError(
            "Имя файла: строчные латинские буквы, цифры, дефис или подчёркивание; "
            "расширение txt, md, html, htm, css, js, json или csv."
        )
    return file_name


def check_content(content: str) -> str:
    if not isinstance(content, str) or "\x00" in content:
        raise TaskFileError("Содержимое должно быть текстом.")
    if len(content.encode("utf-8")) > MAX_TASK_FILE_BYTES:
        raise TaskFileError("Файл больше 200 КБ.")
    return content


def task_folder(root: Path, work_item_id: str) -> Path:
    """The folder of one task. The id must look like an id; the result must stay inside `root/tasks`."""

    if not isinstance(work_item_id, str) or not TASK_ID_RE.fullmatch(work_item_id):
        raise TaskFileError("Недопустимый номер задачи.")
    base = root / TASKS_DIR_NAME
    folder = base / work_item_id
    if not _inside(folder, root):
        raise TaskFileError("Путь выходит за папку задач.")
    return folder


def write_task_file(root: Path, work_item_id: str, file_name: str, content: str) -> Path:
    """Write one text file into the task's folder. Returns the path of the written file."""

    check_file_name(file_name)
    check_content(content)
    root = Path(root)
    folder = task_folder(root, work_item_id)
    _refuse_links(root, root / TASKS_DIR_NAME, folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / file_name
    if path.parent.resolve() != folder.resolve() or not _inside(path, folder):
        raise TaskFileError("Путь выходит за папку задачи.")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise TaskFileError("Файл занят: это не обычный файл.")
    temp = folder / f".{file_name}.tmp"
    if temp.is_symlink():
        raise TaskFileError("Временный файл занят.")
    # Write the whole file, then move it into place, so a reader never sees half a file.
    temp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(temp, path)
    return path


def relative_label(path: Path, root: Path) -> str:
    """The path as the owner sees it: relative to the AIC folder, with forward slashes."""

    return path.relative_to(root).as_posix()


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _refuse_links(root: Path, *paths: Path) -> None:
    """A symbolic link anywhere on the way means the path may leave the folder: refuse it."""

    for path in (root, *paths):
        if path.exists() and path.is_symlink():
            raise TaskFileError("Папка задач занята ссылкой; запись отменена.")
