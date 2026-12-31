from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs

import httpx

from app.api import create_app
from app.database import SQLiteStore
from app.search_provider import SearXNGSearchProvider
from app.settings import Settings
from app.web_fetch import FetchedPage


class PlannedModel:
    def __init__(self) -> None:
        self.responses = [
            '{"action":"search","query":"public example query"}',
            "A sourced answer [1].",
        ]
        self.calls: list[list[dict[str, str]]] = []

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self.responses.pop(0)

    def model_available(self) -> bool:
        return True

    def close(self) -> None:
        return None


class StaticFetcher:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        text = "Verified only as untrusted page text."
        body = text.encode("utf-8")
        return FetchedPage(
            url="https://docs.example.test/page",
            title="Example page",
            text=text,
            content_type="text/plain",
            fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            content_sha256=hashlib.sha256(body).hexdigest(),
            bytes_received=len(body),
            redirects=0,
        )


class SearchApiTests(unittest.TestCase):
    def test_enabled_local_search_returns_structured_query_free_sources(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = replace(
                Settings.from_env(),
                database_path=root / "assistant.sqlite3",
                local_files_root=root / "data" / "aic-files",
                search_provider_id="searxng",
                searxng_base_url="http://127.0.0.1:8888",
                search_max_results=4,
                chat_agent_enabled=False,
                research_max_pages=1,
                search_max_requests_per_day=2,
            )
            requests: list[httpx.Request] = []

            def handler(request: httpx.Request) -> httpx.Response:
                requests.append(request)
                if request.method == "GET" and request.url.path == "/":
                    return httpx.Response(200, headers={"content-type": "text/html"}, text="local SearXNG")
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={
                        "results": [
                            {
                                "title": "Example source",
                                "url": "https://docs.example.test/page?utm_source=fixture",
                                "content": "A safe search snippet.",
                                "publishedDate": "2026-10-14",
                            }
                        ]
                    },
                )

            provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
            fetcher = StaticFetcher()
            model = PlannedModel()
            app = create_app(
                settings,
                SQLiteStore(settings.database_path),
                model,
                search_provider=provider,
                page_fetcher=fetcher,
            )

            async def scenario() -> None:
                async with app.router.lifespan_context(app):
                    transport = httpx.ASGITransport(app=app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                        response = await client.post("/v1/chat", json={"message": "Find current public information."})
                        self.assertEqual(response.status_code, 200)
                        result = response.json()
                        self.assertEqual(result["reply"], "A sourced answer [1].")
                        self.assertEqual(result["search_status"], "completed")
                        self.assertEqual(len(result["sources"]), 1)
                        self.assertEqual(result["sources"][0]["number"], 1)
                        self.assertEqual(result["sources"][0]["title"], "Example source")
                        self.assertEqual(result["sources"][0]["url"], "https://docs.example.test/page")
                        self.assertEqual(result["sources"][0]["snippet"], "A safe search snippet.")
                        self.assertEqual(result["sources"][0]["fetch_status"], "fetched")

                        status = await client.get("/v1/status")
                        self.assertEqual(status.status_code, 200)
                        search = status.json()["integrations"]["search"]
                        self.assertTrue(search["enabled"])
                        self.assertEqual(search["provider"], "searxng")
                        self.assertEqual(search["connection"], "online")
                        self.assertEqual(search["requests_today"], 1)

                        caps = await client.get("/v1/capabilities")
                        self.assertTrue(caps.json()["search"]["automatic_in_local_chat"])
                        self.assertFalse(caps.json()["search"]["remote_channels_enabled"])
                        self.assertFalse(caps.json()["search"]["telegram_enabled"])
                        self.assertFalse(caps.json()["search"]["telegram_available"])
                        self.assertFalse(caps.json()["search"]["mailru_enabled"])
                        self.assertFalse(status.json()["integrations"]["telegram_web_search"]["enabled"])
                        self.assertFalse(status.json()["integrations"]["telegram_web_search"]["available"])
                        self.assertFalse(caps.json()["search"]["geolocation_enabled"])
                        self.assertFalse(caps.json()["general_tools_enabled"])

            asyncio.run(scenario())
            search_request = next(request for request in requests if request.method == "POST")
            self.assertEqual(search_request.url.host, "127.0.0.1")
            self.assertEqual(search_request.url.path, "/search")
            self.assertEqual(search_request.url.query, b"")
            self.assertEqual(parse_qs(search_request.content.decode("ascii"))["q"], ["public example query"])
            self.assertEqual(fetcher.calls, ["https://docs.example.test/page?utm_source=fixture"])
            self.assertTrue(provider._closed)

    def test_cannot_inject_search_while_owner_has_provider_disabled(self) -> None:
        with TemporaryDirectory() as temporary:
            settings = replace(
                Settings.from_env(),
                database_path=Path(temporary) / "assistant.sqlite3",
                local_files_root=Path(temporary) / "data" / "aic-files",
                search_provider_id="disabled",
            )
            provider = SearXNGSearchProvider(
                transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"results": []}))
            )
            with self.assertRaises(ValueError):
                create_app(settings, SQLiteStore(settings.database_path), PlannedModel(), search_provider=provider)
            provider.close()


if __name__ == "__main__":
    unittest.main()
