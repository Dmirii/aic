"""Startup status notice sent to the owner's Telegram allowlist.

The notice contains counters and states only: no chat text, file contents,
tokens or personal data. Sending is best-effort and never blocks or breaks startup.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Iterable
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"


@dataclass(frozen=True)
class StartupSnapshot:
    started_at: str
    work_cycle_enabled: bool
    runner_running: bool
    interval_seconds: float
    model_name: str
    model_ready: bool
    active_items: int
    paused_items: int
    awaiting_items: int


def build_startup_notice(snapshot: StartupSnapshot) -> str:
    cycle = "включён" if snapshot.work_cycle_enabled else "выключен (аварийная остановка)"
    runner = "работает" if snapshot.runner_running else "не работает"
    model = (
        f"{snapshot.model_name} — доступна"
        if snapshot.model_ready
        else f"{snapshot.model_name} — НЕ доступна (запустите Ollama)"
    )
    blocks = [
        "AIC запущен",
        "\n".join(
            [
                "Сервер",
                f"  Время запуска: {snapshot.started_at}",
                f"  Фоновый цикл: {cycle}, {runner}",
                f"  Проверка очереди: каждые {int(snapshot.interval_seconds)} с",
            ]
        ),
        "\n".join(["Модель", f"  {model}"]),
        "\n".join(
            [
                "Задачи",
                f"  активных: {snapshot.active_items}",
                f"  на паузе: {snapshot.paused_items}",
                f"  ждут согласования: {snapshot.awaiting_items}",
            ]
        ),
    ]
    if snapshot.paused_items:
        blocks.append("Внимание\n  Паузы после перезапуска: задачи не возобновляются сами, проверьте в дашборде.")
    return "\n\n".join(blocks)


async def send_startup_notice(
    token: str,
    user_ids: Iterable[int],
    text: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> int:
    """Send the notice to each allowed user. Returns the number of accepted messages."""
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=False, trust_env=False)
    sent = 0
    try:
        for user_id in sorted(set(user_ids)):
            try:
                response = await http.post(
                    f"{TELEGRAM_API}/bot{token}/sendMessage",
                    json={"chat_id": user_id, "text": text[:4000]},
                )
                payload: Any = response.json() if response.status_code == 200 else {}
                if isinstance(payload, dict) and payload.get("ok") is True:
                    sent += 1
                else:
                    logger.warning("Startup notice was not accepted by Telegram (HTTP %s).", response.status_code)
            except Exception:  # noqa: BLE001 - best effort; startup must not fail
                logger.warning("Startup notice could not be sent; the server keeps running.")
    finally:
        if owns_client:
            await http.aclose()
    return sent
