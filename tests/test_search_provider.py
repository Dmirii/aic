from __future__ import annotations

import json
from urllib.parse import parse_qs
import unittest

import httpx

from app.search_provider import SearchRequest, SearchUnavailable, SearXNGSearchProvider


class SearXNGSearchProviderTests(unittest.TestCase):
    def test_posts_query_to_loopback_and_returns_bounded_standard_results(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/json; charset=utf-8"},
                json={
                    "results": [
                        {
                            "title": "First result",
                            "url": "https://example.test/first?tracking=remove",
                            "content": "First snippet",
                            "publishedDate": "2026-10-14",
                        },
                        {"title": "Second result", "url": "https://example.test/second", "content": "Second snippet"},
                        {"title": "Not requested", "url": "https://example.test/third", "content": "Extra"},
                    ]
                },
            )

        provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
        self.addCleanup(provider.close)
        response = provider.search(SearchRequest("public query", max_results=2, language="ru-RU"))

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "POST")
        self.assertEqual(seen[0].url.host, "127.0.0.1")
        self.assertEqual(seen[0].url.port, 8888)
        self.assertEqual(seen[0].url.path, "/search")
        self.assertEqual(seen[0].url.query, b"")
        form = parse_qs(seen[0].content.decode("ascii"))
        self.assertEqual(form["q"], ["public query"])
        self.assertEqual(form["format"], ["json"])
        self.assertEqual(form["pageno"], ["1"])
        self.assertEqual(form["safesearch"], ["0"])
        self.assertEqual(form["language"], ["ru-RU"])
        self.assertEqual(seen[0].headers["accept"], "application/json")

        self.assertEqual(response.provider_id, "searxng")
        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].title, "First result")
        self.assertEqual(response.results[0].url, "https://example.test/first?tracking=remove")
        self.assertEqual(response.results[0].snippet, "First snippet")
        self.assertEqual(response.results[0].published_at, "2026-10-14")
        self.assertEqual(response.results[1].title, "Second result")
        self.assertEqual(response.storage_permission, "unknown")
        self.assertIsNone(response.billing_units)

    def test_refuses_non_loopback_or_non_http_endpoint(self) -> None:
        for url in (
            "http://192.168.1.20:8888",
            "https://127.0.0.1:8888",
            "http://localhost:8888",
            "http://user:password@127.0.0.1:8888",
            "http://127.0.0.1:8888/search",
            "http://127.0.0.1:65536",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                SearXNGSearchProvider(url)

    def test_rejects_redirect_html_invalid_json_and_oversized_response(self) -> None:
        responses = (
            httpx.Response(302, headers={"location": "https://example.test/search"}),
            httpx.Response(200, headers={"content-type": "text/html"}, text="page"),
            httpx.Response(200, headers={"content-type": "application/json"}, content=b"not-json"),
            httpx.Response(200, headers={"content-type": "application/json"}, content=b" " * 1_000_001),
        )
        for response in responses:
            with self.subTest(status=response.status_code, content_type=response.headers.get("content-type")):
                provider = SearXNGSearchProvider(transport=httpx.MockTransport(lambda request, r=response: r))
                with self.assertRaises(SearchUnavailable):
                    provider.search(SearchRequest("public query"))
                provider.close()

    def test_health_probe_checks_only_local_root_and_is_cached(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, headers={"content-type": "text/html"}, text="local search home")

        provider = SearXNGSearchProvider(transport=httpx.MockTransport(handler))
        self.addCleanup(provider.close)
        self.assertTrue(provider.is_available())
        self.assertTrue(provider.is_available())
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(seen[0].url.host, "127.0.0.1")
        self.assertEqual(seen[0].url.path, "/")

    def test_closed_provider_fails_without_network(self) -> None:
        requests: list[httpx.Request] = []
        provider = SearXNGSearchProvider(transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(200)))
        provider.close()
        with self.assertRaises(SearchUnavailable):
            provider.search(SearchRequest("public query"))
        self.assertEqual(requests, [])
        self.assertFalse(provider.is_available())


if __name__ == "__main__":
    unittest.main()
