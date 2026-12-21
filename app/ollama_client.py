from __future__ import annotations

from collections.abc import Sequence

import httpx

from .model_provider import ChatMessage
from .settings import Settings


class OllamaUnavailable(RuntimeError):
    """Safe-to-display error for a missing model or unavailable local Ollama API."""


class OllamaClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http = httpx.Client(
            base_url=settings.ollama_base_url,
            timeout=settings.request_timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def model_available(self) -> bool:
        try:
            response = self._http.get("/api/tags", timeout=3.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OllamaUnavailable("The local Ollama API could not be checked.") from exc

        models = payload.get("models", []) if isinstance(payload, dict) else []
        return any(isinstance(item, dict) and item.get("name") == self.settings.model for item in models)

    def chat(self, messages: Sequence[ChatMessage]) -> str:
        payload = {
            "model": self.settings.model,
            "messages": list(messages),
            "stream": False,
            "think": False,
            "keep_alive": self.settings.keep_alive,
            "options": {
                "num_ctx": self.settings.num_ctx,
                "num_predict": self.settings.num_predict,
            },
        }
        try:
            response = self._http.post("/api/chat", json=payload)
            response.raise_for_status()
            result = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise OllamaUnavailable(f"Ollama returned HTTP {status}.") from exc
        except (httpx.RequestError, ValueError) as exc:
            raise OllamaUnavailable("The local Ollama API did not return a valid response.") from exc

        message = result.get("message") if isinstance(result, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise OllamaUnavailable("Ollama returned an empty or unexpected chat response.")
        return content.strip()
