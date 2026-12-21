from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import unittest
from unittest.mock import MagicMock, patch

from app.research import (
    ResearchContractError,
    ResearchQueryBlocked,
    WebResearchWorkflow,
)
from app.search_provider import (
    DisabledSearchProvider,
    SearchRequest,
    SearchResponse,
    SearchResult,
    SearchUnavailable,
)
from app.web_fetch import FetchBlocked, FetchFailed, FetchedPage, SafeHTTPSFetcher


RETRIEVED_AT = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


def fetched_page(
    *,
    url: str = "https://docs.example.test/guide",
    title: str = "Fixture source page",
    text: str = "A bounded public source text.",
    fetched_at: str = "2026-10-15T12:34:56+00:00",
) -> FetchedPage:
    body = text.encode("utf-8")
    return FetchedPage(
        url=url,
        title=title,
        text=text,
        content_type="text/html",
        fetched_at=fetched_at,
        content_sha256=hashlib.sha256(body).hexdigest(),
        bytes_received=len(body),
        redirects=0,
    )


class FixtureSearchProvider:
    provider_id = "fixture"

    def __init__(self, response: SearchResponse) -> None:
        self.response = response
        self.requests: list[SearchRequest] = []

    def search(self, request: SearchRequest) -> SearchResponse:
        self.requests.append(request)
        return self.response

    def close(self) -> None:
        return None


class FixtureFetcher:
    def __init__(self, outcomes: dict[str, FetchedPage | BaseException]) -> None:
        self.outcomes = outcomes
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        outcome = self.outcomes[url]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FixtureSourceRightsPolicy:
    def __init__(self, permissions: dict[str, str] | None = None) -> None:
        self.permissions = permissions or {}
        self.calls: list[str] = []

    def permission_for(self, source_url: str) -> str:
        self.calls.append(source_url)
        return self.permissions.get(source_url, "unknown")


def response_with(
    *results: SearchResult,
    storage_permission: str = "unknown",
    billing_units: float | None = None,
) -> SearchResponse:
    return SearchResponse(
        provider_id="fixture",
        retrieved_at=RETRIEVED_AT,
        results=tuple(results),
        storage_permission=storage_permission,  # type: ignore[arg-type]
        billing_units=billing_units,
    )


class WebResearchWorkflowTests(unittest.TestCase):
    def test_fixture_workflow_is_bounded_and_keeps_search_and_source_rights_separate(self) -> None:
        first_url = "https://docs.example.test/guide?ref=public"
        second_url = "https://private.example.test/account"
        provider = FixtureSearchProvider(
            response_with(
                SearchResult(
                    "Primary public page",
                    first_url,
                    "Useful snippet with Bearer abcdefghijklmnop123456",
                    "2026-10-14",
                ),
                SearchResult("Second source", second_url, "A second fixture snippet"),
                SearchResult("Not fetched", "https://third.example.test/page", "Exceeds fetch limit"),
                storage_permission="temporary",
                billing_units=0.0,
            )
        )
        fetcher = FixtureFetcher(
            {
                first_url: fetched_page(),
                second_url: FetchBlocked("private destination rejected"),
            }
        )
        rights = FixtureSourceRightsPolicy({"https://docs.example.test/guide": "allowed"})
        workflow = WebResearchWorkflow(
            provider,
            fetcher,
            source_storage_policy=rights,
            max_sources=2,
        )

        report = workflow.run(SearchRequest("public energy market research", max_results=5, language="en"))

        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(provider.requests[0].max_results, 5)
        self.assertEqual(provider.requests[0].language, "en")
        self.assertEqual(provider.requests[0].query, "public energy market research")
        self.assertEqual(fetcher.calls, [first_url, second_url])
        self.assertEqual(rights.calls, ["https://docs.example.test/guide"])

        self.assertEqual(report.provider_id, "fixture")
        self.assertEqual(report.search_retrieved_at, "2026-10-15T12:00:00+00:00")
        self.assertEqual(report.search_storage_permission, "temporary")
        self.assertEqual(report.billing_units, 0.0)
        self.assertEqual(report.requested_results, 5)
        self.assertEqual(report.results_received, 3)
        self.assertFalse(report.results_truncated)
        self.assertFalse(report.persistent_write_performed)
        self.assertEqual(len(report.sources), 3)

        fetched, blocked, not_fetched = report.sources
        self.assertEqual(fetched.result_number, 1)
        self.assertEqual(fetched.search_title, "Primary public page")
        self.assertEqual(fetched.search_snippet, "Useful snippet with [REDACTED]")
        self.assertEqual(fetched.search_reported_published_at, "2026-10-14")
        self.assertEqual(fetched.source_url, "https://docs.example.test/guide")
        self.assertEqual(fetched.source_host, "docs.example.test")
        self.assertTrue(fetched.source_url_redacted)
        self.assertEqual(fetched.page_title, "Fixture source page")
        self.assertEqual(fetched.page_text, "A bounded public source text.")
        self.assertEqual(fetched.fetched_at, "2026-10-15T12:34:56+00:00")
        self.assertEqual(fetched.fetch_status, "fetched")
        self.assertEqual(fetched.fetch_error_code, None)
        self.assertEqual(fetched.search_storage_permission, "temporary")
        self.assertEqual(fetched.source_storage_permission, "allowed")
        self.assertFalse(fetched.search_metadata_may_be_stored)
        self.assertTrue(fetched.fetched_projection_may_be_stored)
        self.assertFalse(fetched.complete_evidence_may_be_stored)
        self.assertEqual(fetched.trust, "untrusted_external")

        self.assertEqual(blocked.fetch_status, "blocked")
        self.assertEqual(blocked.fetch_error_code, "fetch_blocked")
        self.assertEqual(blocked.source_url, "https://private.example.test/account")
        self.assertIsNone(blocked.page_text)
        self.assertEqual(blocked.source_storage_permission, "unknown")
        self.assertNotIn("private destination rejected", str(blocked))
        self.assertEqual(not_fetched.fetch_status, "not_fetched")
        self.assertEqual(not_fetched.source_url, "https://third.example.test/page")

    def test_search_result_secret_query_is_blocked_before_dns_or_transport(self) -> None:
        private_url = "https://docs.example.test/page?access_token=fixture-secret"
        provider = FixtureSearchProvider(
            response_with(SearchResult("Fixture", private_url, "snippet"), storage_permission="allowed")
        )
        resolver = MagicMock()
        fetcher = SafeHTTPSFetcher(resolver=resolver)
        workflow = WebResearchWorkflow(provider, fetcher)
        with patch("app.web_fetch._PinnedHTTPSConnection") as connection:
            report = workflow.run(SearchRequest("public source documentation"))
        resolver.assert_not_called()
        connection.assert_not_called()
        self.assertEqual(len(report.sources), 1)
        self.assertEqual(report.sources[0].fetch_status, "blocked")
        self.assertEqual(report.sources[0].fetch_error_code, "fetch_blocked")
        self.assertEqual(report.sources[0].source_url, "https://docs.example.test/page")
        self.assertTrue(report.sources[0].source_url_redacted)
        self.assertNotIn("fixture-secret", str(report))

    def test_query_privacy_guard_rejects_secrets_paths_emails_and_phone_numbers_pre_search(self) -> None:
        provider = FixtureSearchProvider(response_with())
        fetcher = FixtureFetcher({})
        workflow = WebResearchWorkflow(provider, fetcher)
        unsafe_queries = (
            "Explain Bearer abcdefghijklmnop123456",
            "Find information about person@example.com",
            r"Summarize C:\Users\owner\private.txt",
            "Find +1 (202) 555-0199 on the web",
            "Search for api_key=fixture-secret",
            "query with\nembedded line break",
        )
        for query in unsafe_queries:
            with self.subTest(query=query), self.assertRaises(ResearchQueryBlocked):
                workflow.run(SearchRequest(query))
        self.assertEqual(provider.requests, [])
        self.assertEqual(fetcher.calls, [])

    def test_constructor_rejects_invalid_dependencies(self) -> None:
        class InvalidProvider:
            provider_id = "bad id"

            def search(self, request: SearchRequest) -> SearchResponse:
                del request
                return response_with()

            def close(self) -> None:
                return None

        with self.assertRaises(ValueError):
            WebResearchWorkflow(InvalidProvider(), FixtureFetcher({}))
        with self.assertRaises(TypeError):
            WebResearchWorkflow(DisabledSearchProvider(), object())  # type: ignore[arg-type]

    def test_disabled_provider_fails_closed_without_fetching(self) -> None:
        fetcher = FixtureFetcher({})
        workflow = WebResearchWorkflow(DisabledSearchProvider(), fetcher)
        with self.assertRaises(SearchUnavailable):
            workflow.run(SearchRequest("public information about Tirana"))
        self.assertEqual(fetcher.calls, [])

    def test_unknown_source_rights_are_default_and_invalid_policy_is_unknown(self) -> None:
        source_url = "https://docs.example.test/guide"
        result = SearchResult("Fixture", "https://docs.example.test/guide", "snippet")
        provider = FixtureSearchProvider(response_with(result, storage_permission="allowed"))
        fetcher = FixtureFetcher({result.url: fetched_page()})

        default_report = WebResearchWorkflow(provider, fetcher).run(SearchRequest("public source"))
        self.assertEqual(default_report.sources[0].source_storage_permission, "unknown")
        self.assertTrue(default_report.sources[0].search_metadata_may_be_stored)
        self.assertFalse(default_report.sources[0].fetched_projection_may_be_stored)

        invalid_policy = FixtureSourceRightsPolicy({source_url: "owner_said_yes_without_review"})
        invalid_report = WebResearchWorkflow(
            provider,
            fetcher,
            source_storage_policy=invalid_policy,  # type: ignore[arg-type]
        ).run(SearchRequest("public source"))
        self.assertEqual(invalid_report.sources[0].source_storage_permission, "unknown")
        self.assertFalse(invalid_report.sources[0].fetched_projection_may_be_stored)

    def test_fetcher_cannot_return_query_bearing_or_non_https_citation(self) -> None:
        result = SearchResult("Fixture", "https://docs.example.test/page", "snippet")
        provider = FixtureSearchProvider(response_with(result))
        for url in (
            "https://docs.example.test/page?token=fixture-secret",
            "http://docs.example.test/page",
            "https://127.0.0.1/private",
        ):
            with self.subTest(url=url):
                fetcher = FixtureFetcher({result.url: fetched_page(url=url)})
                rights = FixtureSourceRightsPolicy({"https://docs.example.test/page": "allowed"})
                report = WebResearchWorkflow(
                    provider,
                    fetcher,
                    source_storage_policy=rights,
                ).run(SearchRequest("public source"))
                evidence = report.sources[0]
                self.assertEqual(evidence.fetch_status, "failed")
                self.assertEqual(evidence.fetch_error_code, "invalid_fetcher_response")
                self.assertEqual(evidence.source_url, "https://docs.example.test/page")
                self.assertIsNone(evidence.page_text)
                self.assertEqual(rights.calls, [])
                self.assertTrue(evidence.source_url_redacted)
                self.assertNotIn("fixture-secret", str(report))

    def test_invalid_fetch_timestamp_is_rejected(self) -> None:
        result = SearchResult("Fixture", "https://docs.example.test/page", "snippet")
        provider = FixtureSearchProvider(response_with(result))
        fetcher = FixtureFetcher({result.url: fetched_page(fetched_at="not-a-timestamp")})

        report = WebResearchWorkflow(provider, fetcher).run(SearchRequest("public source"))

        evidence = report.sources[0]
        self.assertEqual(evidence.fetch_status, "failed")
        self.assertEqual(evidence.fetch_error_code, "invalid_fetcher_response")
        self.assertEqual(evidence.source_url, "https://docs.example.test/page")
        self.assertIsNone(evidence.fetched_at)
        self.assertIsNone(evidence.page_text)

    def test_provider_contract_errors_do_not_echo_response_content(self) -> None:
        invalid_provider = FixtureSearchProvider(
            SearchResponse(
                provider_id="bad provider id",
                retrieved_at=RETRIEVED_AT,
                results=(),
            )
        )
        with self.assertRaises(ResearchContractError):
            WebResearchWorkflow(invalid_provider, FixtureFetcher({})).run(SearchRequest("public query"))

        naive_time_provider = FixtureSearchProvider(
            SearchResponse(
                provider_id="fixture",
                retrieved_at=datetime(2026, 10, 15, 12, 0),
                results=(),
            )
        )
        with self.assertRaises(ResearchContractError):
            WebResearchWorkflow(naive_time_provider, FixtureFetcher({})).run(SearchRequest("public query"))

        mismatched_provider = FixtureSearchProvider(response_with())
        mismatched_provider.provider_id = "another-fixture"
        with self.assertRaises(ResearchContractError):
            WebResearchWorkflow(mismatched_provider, FixtureFetcher({})).run(SearchRequest("public query"))

        for invalid_units in (-0.1, float("nan"), float("inf"), True):
            with self.subTest(billing_units=invalid_units):
                invalid_billing = FixtureSearchProvider(
                    SearchResponse(
                        provider_id="fixture",
                        retrieved_at=RETRIEVED_AT,
                        results=(),
                        billing_units=invalid_units,  # type: ignore[arg-type]
                    )
                )
                with self.assertRaises(ResearchContractError):
                    WebResearchWorkflow(invalid_billing, FixtureFetcher({})).run(
                        SearchRequest("public query")
                    )

    def test_public_query_without_personal_identifiers_is_passed_to_fixture_provider(self) -> None:
        provider = FixtureSearchProvider(response_with())
        request = SearchRequest("Albania electricity prices and policy outlook in 2026", max_results=3)
        report = WebResearchWorkflow(provider, FixtureFetcher({})).run(request)
        self.assertEqual(provider.requests[0].query, request.query)
        self.assertEqual(provider.requests[0].max_results, 3)
        self.assertEqual(report.sources, ())
        self.assertFalse(report.results_truncated)


if __name__ == "__main__":
    unittest.main()
