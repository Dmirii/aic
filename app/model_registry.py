from __future__ import annotations

import sqlite3
from typing import Any

from .database import SQLiteStore
from .model_provider import ModelProvider, validate_model_name
from .settings import Settings


class ModelRegistryError(RuntimeError):
    """Safe-to-display model registry or persistence failure."""


class ModelCatalogUnavailable(ModelRegistryError):
    """The installed local Ollama catalog cannot be read."""


class ModelSelectionError(ModelRegistryError):
    """The requested model is not in the installed local Ollama catalog."""


class ModelRegistry:
    """Owner-controlled primary-model selection for the shared model provider.

    The registry deliberately supports only the local Ollama catalog. It does
    not accept provider URLs, credentials, cloud models or arbitrary model
    names. The selected name is persisted by SQLiteStore and read again for
    every provider call, so all channels using this provider switch together.
    """

    def __init__(
        self,
        settings: Settings,
        store: SQLiteStore,
        provider: ModelProvider | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._provider = provider

    def attach(self, provider: ModelProvider) -> None:
        """Attach the shared provider and, when supported, its model selector."""
        self._provider = provider
        setter = getattr(provider, "set_model_selector", None)
        if callable(setter):
            setter(self.current_model)

    def current_model(self) -> str:
        try:
            stored = self._store.get_primary_model()
            return validate_model_name(self._settings.model if stored is None else stored)
        except (ValueError, sqlite3.Error, OSError) as exc:
            raise ModelRegistryError("The primary model setting is invalid or unavailable.") from exc

    def _installed_models(self) -> list[str]:
        provider = self._provider
        if provider is None or getattr(provider, "provider_id", None) != "ollama-local":
            raise ModelCatalogUnavailable("The model catalog is available only for local Ollama.")
        list_models = getattr(provider, "list_models", None)
        if not callable(list_models):
            raise ModelCatalogUnavailable("The local Ollama model catalog is unavailable.")
        try:
            raw_models = list_models()
        except Exception as exc:
            raise ModelCatalogUnavailable("The local Ollama model catalog is unavailable.") from exc
        if not isinstance(raw_models, (list, tuple)) or len(raw_models) > 200:
            raise ModelCatalogUnavailable("The local Ollama model catalog returned an invalid response.")

        names: set[str] = set()
        for item in raw_models:
            value = item if isinstance(item, str) else item.get("name") if isinstance(item, dict) else None
            if value is None or (isinstance(value, str) and value != value.strip()):
                continue
            try:
                names.add(validate_model_name(value))
            except ValueError:
                # A malformed entry is never selectable; valid entries remain
                # available and the response stays bounded.
                continue
        return sorted(names)

    def _snapshot(self, current: str, models: list[str], *, changed: bool | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "provider": "ollama-local",
            "current_model": current,
            "catalog": "installed_local_ollama",
            "catalog_status": "ready",
            "available_models": models,
            "current_available": current in models,
            "owner_controlled": True,
            "persistence": "local_sqlite",
            "applies_to": ["local_chat", "telegram", "mailru", "future_coordinator"],
        }
        if changed is not None:
            result["changed"] = changed
        return result

    def snapshot(self) -> dict[str, Any]:
        current = self.current_model()
        try:
            models = self._installed_models()
        except ModelCatalogUnavailable as exc:
            result = self._snapshot(current, [])
            result.update(
                {
                    "catalog_status": "unavailable",
                    "current_available": False,
                    "error": str(exc),
                }
            )
            return result
        return self._snapshot(current, models)

    def select(self, model: str) -> dict[str, Any]:
        try:
            selected = validate_model_name(model)
        except ValueError as exc:
            raise ModelSelectionError(str(exc)) from exc

        # Validate against a fresh local catalog immediately before writing.
        models = self._installed_models()
        if selected not in models:
            raise ModelSelectionError("The selected model is not installed in local Ollama.")
        try:
            stored_previous = self._store.get_primary_model()
            previous = self._settings.model if stored_previous is None else stored_previous
            if previous == selected:
                return self._snapshot(selected, models, changed=False)
            self._store.set_primary_model(selected)
        except (ValueError, sqlite3.Error, OSError) as exc:
            raise ModelRegistryError("The primary model selection could not be saved.") from exc
        return self._snapshot(selected, models, changed=previous != selected)
