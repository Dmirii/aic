"""Local artifacts for raw connector results, kept for a bounded time.

Raw results are written as owner-only JSON files under
`<database folder>/connector-artifacts`. That folder is deliberately outside
`data/aic-files`, so manual local-file import never reads them. The database
keeps metadata only (hash, size, step, expiry). Expired files are deleted at
the start of each work-cycle tick and their rows are marked as deleted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .database import SQLiteStore

logger = logging.getLogger(__name__)

ARTIFACT_RETENTION_DAYS = 30
MAX_ARTIFACT_BYTES = 256_000
ARTIFACT_DIR_NAME = "connector-artifacts"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ArtifactStore:
    def __init__(
        self,
        store: SQLiteStore,
        root: Path | None = None,
        *,
        retention_days: int = ARTIFACT_RETENTION_DAYS,
    ) -> None:
        if not 1 <= retention_days <= 365:
            raise ValueError("Artifact retention must be between 1 and 365 days.")
        self.store = store
        self.root = Path(root) if root is not None else store.path.parent / ARTIFACT_DIR_NAME
        self.retention_days = retention_days

    def save(self, step_id: str, connector_id: str, action: str, payload: Any) -> str:
        """Write one raw result and return its artifact id. Raises ValueError if too large."""

        data = json.dumps(
            {"connector_id": connector_id, "action": action, "result": payload},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ValueError("Connector result is too large to keep as an artifact.")
        artifact_id = str(uuid4())
        file_name = f"{artifact_id}.json"
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / file_name
        with open(path, "wb") as handle:
            handle.write(data)
        with suppress(OSError):
            os.chmod(path, 0o600)
        created = _utc_now()
        self.store.add_work_artifact(
            artifact_id=artifact_id,
            step_id=step_id,
            connector_id=connector_id,
            action=action,
            content_sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
            file_name=file_name,
            created_at=created.isoformat(timespec="seconds"),
            expires_at=(created + timedelta(days=self.retention_days)).isoformat(timespec="seconds"),
        )
        return artifact_id

    def remove_files(self, file_names: list[str]) -> None:
        """Delete stored result files, keeping every path inside the artifact folder."""
        for name in file_names:
            with suppress(FileNotFoundError):
                (self.root / Path(name).name).unlink()

    def purge_expired(self, now: datetime | None = None) -> int:
        """Delete expired files and mark their rows. Returns the number removed."""

        current = (now or _utc_now()).isoformat(timespec="seconds")
        removed = 0
        for row in self.store.list_expired_work_artifacts(current):
            # File names come from the database, but keep the path inside the artifact folder.
            name = Path(row["file_name"]).name
            with suppress(FileNotFoundError):
                (self.root / name).unlink()
            self.store.mark_work_artifact_deleted(row["id"], current)
            removed += 1
        if removed:
            logger.info("Removed %d expired connector artifacts.", removed)
        return removed
