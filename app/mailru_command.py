"""Owner's read-only `/mailru <фраза>` search. The reply goes to the owner only; no model sees it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

MAX_PHRASE_CHARS = 120
MAX_RESULTS = 5


def mail_search_reply(query: str, search: Callable[[str], Any]) -> str:
    """Reply text for `/mailru`. `search` is RemoteChannelService.search_mailru; errors never reach the owner."""

    query = (query or "").strip()
    if not 1 <= len(query) <= MAX_PHRASE_CHARS:
        return f"Укажите фразу для поиска от 1 до {MAX_PHRASE_CHARS} символов, например: /mailru оплата"
    try:
        results = search(query)
    except Exception:  # noqa: BLE001 - no IMAP details, addresses or credentials in the reply
        return "Mail.ru временно недоступен или не настроен. Письма не изменялись."
    if not isinstance(results, list) or not results:
        return "В недавних письмах разрешённых отправителей ничего не найдено. Письма не изменялись."
    lines = []
    for item in results[:MAX_RESULTS]:
        if not isinstance(item, dict):
            continue
        number = len(lines) + 1
        subject = str(item.get("subject") or "(без темы)")[:180]
        date = str(item.get("date") or "")[:80]
        excerpt = " ".join(str(item.get("text") or "").split())[:300]
        lines.append(f"{number}. {date} · {subject}\n   {excerpt}")
    if not lines:
        return "В недавних письмах разрешённых отправителей ничего не найдено. Письма не изменялись."
    return "Найдено в почте (только чтение):\n" + "\n".join(lines)
