"""Command-line access for trusted programs (roadmap item 18, owner decision 2026-12-31).

Only programs listed by the owner in `AIC_TRUSTED_APPS` can run. Each run is an argument list
without a shell, in this task's own folder, with a time limit and bounded output. The model
chooses the program by its short id and passes plain tokens; it never gives a path or a command line.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass

APP_ID_RE = re.compile(r"[a-z][a-z0-9_]{1,30}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_./:=+,@%-]{1,200}")
MAX_ARGS = 20
RUN_TIMEOUT_SECONDS = 300
OUTPUT_MAX_CHARS = 2000


class AppError(ValueError):
    """Refusal or failure with a fixed code. The code is safe for the journal and the owner."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    stdout: str
    stderr: str


def parse_trusted_apps(raw: str | None) -> dict[str, str]:
    """`id=/abs/path;id2=C:\\path\\app.exe`. Raises ValueError on any malformed entry."""

    apps: dict[str, str] = {}
    for entry in (raw or "").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        app_id, sep, path = entry.partition("=")
        app_id, path = app_id.strip(), path.strip()
        if not sep or not APP_ID_RE.fullmatch(app_id) or not path:
            raise ValueError("AIC_TRUSTED_APPS: each entry must be id=absolute_path.")
        # Absolute on either system: POSIX "/..." or a Windows drive "C:\\...". Path.is_absolute() differs by OS.
        if not (path.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", path)):
            raise ValueError("AIC_TRUSTED_APPS: program paths must be absolute.")
        apps[app_id] = path
    return apps


def check_args(args: str | list[str] | None) -> list[str]:
    """Plain tokens only: no quotes, no `..`, no absolute paths, no shell characters."""

    if args is None or args == "":
        return []
    tokens = args.split() if isinstance(args, str) else list(args)
    if len(tokens) > MAX_ARGS:
        raise AppError("too_many_args")
    checked: list[str] = []
    for token in tokens:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            raise AppError("bad_arg")
        if ".." in token or token.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", token):
            raise AppError("bad_arg")
        checked.append(token)
    return checked


def check_app(app_id: object, trusted: dict[str, str]) -> str:
    if not isinstance(app_id, str) or app_id not in trusted:
        raise AppError("app_not_trusted")
    return app_id


def run_trusted(program: str, args: list[str], folder: Path, timeout: float = RUN_TIMEOUT_SECONDS) -> RunResult:
    """Run one program with an argument list (no shell) inside `folder`. Output is cut to a fixed size."""

    folder.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE")}
    try:
        completed = subprocess.run(
            [program, *args],
            cwd=str(folder),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            stdin=subprocess.DEVNULL,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise AppError("app_timeout") from None
    except OSError:
        raise AppError("app_missing") from None
    return RunResult(completed.returncode, completed.stdout[:OUTPUT_MAX_CHARS], completed.stderr[:OUTPUT_MAX_CHARS])


def describe(app_id: str, args: list[str]) -> str:
    """The exact command line shown to the owner in the approval."""

    return " ".join([app_id, *args])
