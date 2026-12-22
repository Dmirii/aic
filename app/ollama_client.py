from __future__ import annotations

from collections.abc import Callable, Sequence

import httpx

from .model_provider import ChatMessage, validate_model_name
from .settings import Settings


class OllamaUnavailable(RuntimeError):
    """Safe-to-display error for a missing model or unavailable local Ollama API."""


class OllamaClient:
    provider_id = "ollama-local"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model_selector: Callable[[], str] | None = None
        self._http = httpx.Client(
            base_url=settings.ollama_base_url,
            timeout=settings.request_timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )

    def set_model_selector(self, selector: Callable[[], str]) -> None:
        """Use the registry's persistent selection for every subsequent call."""
        if not callable(selector):
            raise TypeError("Model selector must be callable.")
        self._model_selector = selector

    def current_model(self) -> str:
        if self._model_selector is None:
            try:
                return validate_model_name(self.settings.model)
            except ValueError as exc:
                raise OllamaUnavailable("The configured local model name is invalid.") from exc
        try:
            return self._model_selector()
        except Exception as exc:
            raise OllamaUnavailable("The selected local model setting is unavailable.") from exc

    def close(self) -> None:
        self._http.close()

    def list_models(self) -> list[str]:
        """Return only names reported by the loopback Ollama tags endpoint."""
        try:
            response = self._http.get("/api/tags", timeout=3.0)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OllamaUnavailable("The local Ollama API could not be checked.") from exc

        models = payload.get("models", []) if isinstance(payload, dict) else None
        if not isinstance(models, list):
            raise OllamaUnavailable("The local Ollama API returned an invalid model catalog.")
        names: list[str] = []
        for item in models:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
        return names

    def model_available(self) -> bool:
        return self.current_model() in self.list_models()

    def chat(self, messages: Sequence[ChatMessage]) -> str:
        try:
            payload = {
                "model": self.current_model(),
                "messages": list(messages),
                "stream": False,
                "think": False,
                "keep_alive": self.settings.keep_alive,
                "options": {
                    "num_ctx": self.settings.num_ctx,
                    "num_predict": self.settings.num_predict,
                },
            }
            response = self._http.post("/api/chat", json=payload)
            response.raise_for_status()
            result = response.json()
        except OllamaUnavailable:
            raise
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
