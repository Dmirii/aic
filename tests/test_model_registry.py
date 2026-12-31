from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

from app.api import create_app
from app.channels import Channel
from app.database import SQLiteStore
from app.model_provider import validate_model_name
from app.model_registry import (
    ModelCatalogUnavailable,
    ModelRegistry,
    ModelSelectionError,
)
from app.ollama_client import OllamaClient
from app.settings import Settings


class FakeLocalModel:
    provider_id = "ollama-local"

    def __init__(self) -> None:
        self.models = ["alpha:latest", "beta:latest"]
        self.selector = None
        self.used_models: list[str] = []

    def set_model_selector(self, selector) -> None:
        self.selector = selector

    def current_model(self) -> str:
        return self.selector() if self.selector is not None else "alpha:latest"

    def list_models(self) -> list[str]:
        return list(self.models)

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.used_models.append(self.current_model())
        return "fake reply"

    def model_available(self) -> bool:
        return self.current_model() in self.models

    def close(self) -> None:
        pass


class ModelRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(
                Settings.from_env(),
                model="alpha:latest",
                database_path=root / "assistant.sqlite3",
                local_files_root=root / "data" / "aic-files",
                chat_agent_enabled=False,
            )
        self.store = SQLiteStore(self.settings.database_path)
        self.store.initialize()
        self.model = FakeLocalModel()
        self.registry = ModelRegistry(self.settings, self.store)
        self.registry.attach(self.model)

    def test_selection_is_validated_persistent_and_audited(self) -> None:
        self.assertEqual(self.registry.current_model(), "alpha:latest")
        self.assertEqual(self.registry.snapshot()["available_models"], ["alpha:latest", "beta:latest"])

        no_op = self.registry.select("alpha:latest")
        self.assertFalse(no_op["changed"])
        self.assertIsNone(self.store.get_primary_model())
        self.assertEqual(self.store.list_journal(10), [])

        result = self.registry.select("beta:latest")
        self.assertTrue(result["changed"])
        self.assertEqual(result["current_model"], "beta:latest")
        self.assertEqual(self.registry.current_model(), "beta:latest")
        self.assertEqual(self.model.current_model(), "beta:latest")

        reopened = SQLiteStore(self.settings.database_path)
        self.assertEqual(reopened.get_primary_model(), "beta:latest")
        journal = self.store.list_journal(10)
        self.assertEqual(journal[0]["event_type"], "primary_model_changed")
        self.assertIn("beta:latest", journal[0]["summary"])

        with self.assertRaises(ModelSelectionError):
            self.registry.select("not-installed:latest")
        with self.assertRaises(ModelSelectionError):
            self.registry.select("beta latest")
        self.assertEqual(self.registry.current_model(), "beta:latest")
        self.assertEqual(len(self.store.list_journal(10)), 1)

    def test_catalog_failure_is_safe_and_does_not_change_selection(self) -> None:
        def fail_catalog() -> list[str]:
            raise RuntimeError("private raw catalog error")

        self.model.list_models = fail_catalog  # type: ignore[method-assign]
        snapshot = self.registry.snapshot()
        self.assertEqual(snapshot["catalog_status"], "unavailable")
        self.assertNotIn("private raw catalog error", str(snapshot))
        with self.assertRaises(ModelCatalogUnavailable):
            self.registry.select("beta:latest")
        self.assertEqual(self.registry.current_model(), "alpha:latest")

    def test_model_name_validation_rejects_controls_and_whitespace(self) -> None:
        self.assertEqual(validate_model_name(" beta:latest "), "beta:latest")
        self.assertEqual(
            validate_model_name("registry.ollama.ai/library/beta:latest"),
            "registry.ollama.ai/library/beta:latest",
        )
        for value in ("", "beta latest", "beta\nlatest", "https://example.invalid/model", "/home/user/model", "C:/models/beta", "x" * 201, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_model_name(value)

    def test_shared_provider_uses_selection_for_local_and_telegram(self) -> None:
        app = create_app(self.settings, self.store, self.model)

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    response = await client.put(
                        "/v1/model",
                        json={"model": "beta:latest", "confirm": True},
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["current_model"], "beta:latest")

                    local = await client.post("/v1/chat", json={"message": "local question"})
                    self.assertEqual(local.status_code, 200)
                    app.state.orchestrator.reply(Channel.TELEGRAM, uuid4(), "telegram question")
                    self.assertEqual(self.model.used_models, ["beta:latest", "beta:latest"])

                    status = await client.get("/v1/status")
                    public = await client.get("/v1/status/public")
                    self.assertEqual(status.status_code, 200)
                    self.assertNotIn("name", status.json()["model"])
                    self.assertNotIn("beta:latest", str(status.json()))
                    self.assertNotIn("beta:latest", str(public.json()))

        asyncio.run(scenario())
        self.assertEqual(SQLiteStore(self.settings.database_path).get_primary_model(), "beta:latest")

    def test_model_api_validation_and_loopback_guard(self) -> None:
        app = create_app(self.settings, self.store, self.model)

        async def scenario() -> None:
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    missing_confirmation = await client.put("/v1/model", json={"model": "beta:latest"})
                    unknown_field = await client.put(
                        "/v1/model", json={"model": "beta:latest", "confirm": True, "provider": "cloud"}
                    )
                    not_installed = await client.put(
                        "/v1/model", json={"model": "cloud-model", "confirm": True}
                    )
                    self.assertEqual(missing_confirmation.status_code, 422)
                    self.assertEqual(unknown_field.status_code, 422)
                    self.assertEqual(not_installed.status_code, 422)
                    self.assertEqual(self.store.get_primary_model(), None)

                    page = await client.get("/")
                    self.assertIn('id="primary-model"', page.text)
                    self.assertIn("/v1/model", page.text)

                remote_transport = httpx.ASGITransport(app=app, client=("10.0.0.2", 12345))
                async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1:8000") as remote:
                    denied = await remote.put(
                        "/v1/model",
                        headers={"Host": "127.0.0.1:8000"},
                        json={"model": "beta:latest", "confirm": True},
                    )
                    self.assertEqual(denied.status_code, 403)
                    self.assertIsNone(self.store.get_primary_model())

        asyncio.run(scenario())

    def test_ollama_client_reads_catalog_and_uses_current_selected_name(self) -> None:
        requests: list[tuple[str, str]] = []
        selected = ["alpha:latest"]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": "alpha:latest"}, {"name": "beta:latest"}]})
            if request.url.path == "/api/chat":
                payload = json.loads(request.content)
                requests.append((request.url.path, payload["model"]))
                return httpx.Response(200, json={"message": {"content": "ok"}})
            return httpx.Response(404)

        client = OllamaClient(self.settings)
        client._http.close()
        client._http = httpx.Client(
            transport=httpx.MockTransport(handler),
            base_url=self.settings.ollama_base_url,
        )
        self.addCleanup(client.close)
        client.set_model_selector(lambda: selected[0])
        self.assertEqual(client.list_models(), ["alpha:latest", "beta:latest"])
        self.assertEqual(client.chat([{"role": "user", "content": "one"}]), "ok")
        selected[0] = "beta:latest"
        self.assertEqual(client.chat([{"role": "user", "content": "two"}]), "ok")
        self.assertTrue(client.model_available())
        self.assertEqual(requests, [("/api/chat", "alpha:latest"), ("/api/chat", "beta:latest")])


if __name__ == "__main__":
    unittest.main()
