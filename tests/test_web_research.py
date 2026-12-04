"""Bounded, private public-research behavior without AWS credentials or network."""

from datetime import datetime, timezone
import io
import json
import unittest
from unittest.mock import Mock, patch

from ai_chatbot_lambda import web_research as research


def planner(need_search=True, query="corporate bond market news", days=14):
    client = Mock()
    payload = {"content": [{"type": "text", "text": json.dumps({
        "need_search": need_search, "query": query, "days": days,
    })}]}
    client.invoke_model.side_effect = lambda **kwargs: {
        "body": io.BytesIO(json.dumps(payload).encode())
    }
    return client


def source(url="https://old.97caijing.com/article/123", **fields):
    return dict(title="Public bond news", url=url, text="Reported public information.", **fields)


class WebResearchTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict("os.environ", {
            "WEB_SEARCH_ENABLED": "true", "BOND_PUBLIC_METADATA_JSON": "{}",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def collect(self, plan=None, client=None, **kwargs):
        return research.collect_web_research(
            "Recent bond news?", "test-model",
            planner_client=plan or planner(), search_client=client or Mock(), **kwargs,
        )

    def test_disabled_by_default_without_calls(self):
        with patch.dict("os.environ", {"WEB_SEARCH_ENABLED": "false"}), patch.object(research, "_new_client") as factory:
            result = research.collect_web_research("Latest news", "model")
        self.assertEqual(result["webSearch"]["status"], "disabled")
        self.assertEqual(result["sources"], [])
        factory.assert_not_called()

    def test_portfolio_question_does_not_search(self):
        plan, client = planner(False), Mock()
        result = self.collect(plan, client)
        self.assertEqual(result["webSearch"]["status"], "not_needed")
        plan.invoke_model.assert_called_once()
        client.invoke_web_search.assert_not_called()

    def test_searches_jiuqi_first_then_public_web_with_publication_filters(self):
        plan, client = planner(), Mock()
        client.invoke_web_search.side_effect = [
            {"results": [source(publishedAt=datetime(2026, 12, 2, tzinfo=timezone.utc))]},
            {"results": [source("https://www.federalreserve.gov/newsevents/pressreleases.htm")]},
        ]
        result = self.collect(plan, client)
        self.assertEqual(result["webSearch"]["status"], "ok")
        self.assertEqual(len(result["sources"]), 2)
        self.assertEqual(result["sources"][0]["publishedAt"], "2026-12-02T00:00:00Z")
        self.assertEqual(result["sources"][0]["id"], "W1")
        self.assertEqual(set(result["sources"][0]), {"id", "title", "url", "publishedAt", "excerpt"})
        json.dumps(result)  # SDK datetime values must not escape into the API response.
        plan.invoke_model.assert_called_once()
        first, second = client.invoke_web_search.call_args_list
        self.assertEqual(first.kwargs["filters"]["domainFilter"]["include"], research.NEWS_DOMAINS)
        self.assertNotIn("domainFilter", second.kwargs["filters"])
        for call in (first, second):
            self.assertIn("publishedDateFilter", call.kwargs["filters"])
            self.assertEqual(call.kwargs["maxResults"], 3)
            self.assertEqual(call.kwargs["webSearchId"], "web-search.v1")

    def test_private_identifiers_amounts_and_urls_are_removed_before_planning(self):
        email = "investor@example.com"
        sub = "0458d478-3091-70c5-a70d-92c8ed3c7965"
        question = f"我是Alice，{email} {sub} user-private-id 投入$300,000，也投入十万，持仓三十万美金。最新债券新闻？ https://example.com/?token=private"
        redacted = research.redact_public_question(question, ["Alice", "user-private-id", 300000])
        plan, client = planner(False), Mock()
        research.collect_web_research(redacted, "model", planner_client=plan, search_client=client)
        sent = plan.invoke_model.call_args.kwargs["body"]
        for private in (email, sub, "Alice", "user-private-id", "300,000", "300000", "十万", "三十万", "token=private"):
            self.assertNotIn(private, sent)
        self.assertIn("publicBond", sent)

    def test_configured_public_isin_survives_all_redaction_passes(self):
        metadata = {"issuer": "Example Issuer", "isin": "US1234567890", "symbol": "BOND7"}
        with patch.dict("os.environ", {"BOND_PUBLIC_METADATA_JSON": json.dumps(metadata)}):
            question = research.redact_public_question(
                "US1234567890 BOND7 recent news?", public_values=research.public_bond_metadata().values()
            )
            plan, client = planner(True, "US1234567890 BOND7 issuer news", 0), Mock()
            client.invoke_web_search.return_value = {"results": []}
            research.collect_web_research(question, "model", planner_client=plan, search_client=client)
            self.assertIn("US1234567890", plan.invoke_model.call_args.kwargs["body"])
            self.assertIn("US1234567890", client.invoke_web_search.call_args.kwargs["searchQuery"])
            self.assertIn("BOND7", client.invoke_web_search.call_args.kwargs["searchQuery"])
            self.assertNotIn("filters", client.invoke_web_search.call_args.kwargs)

    def test_default_metadata_uses_confirmed_public_bond_identity(self):
        self.assertEqual(research.public_bond_metadata(), {
            "assetClass": "bond", "symbol": "FTLNHD 11.8 03/09/29",
            "issuer": "New Metro Global Limited", "isin": "XS3298830434",
            "name": "新城发展 / Seazen Group 11.8% 2029年3月9日到期担保优先票据",
        })
        plan, client = planner(False), Mock()
        self.collect(plan, client)
        request = json.loads(plan.invoke_model.call_args.kwargs["body"])
        self.assertEqual(json.loads(request["messages"][0]["content"])["publicBond"], research.public_bond_metadata())
        self.assertIn("Never guess a specific issuer", request["system"])

    def test_unsafe_urls_and_credential_links_are_dropped(self):
        for url in ("javascript:alert(1)", "file:///etc/passwd", "http://127.0.0.1/", "http://169.254.169.254/",
                    "https://user:password@example.com/", "https://host.internal/", "http://localhost/",
                    "https://example.com/?X-Amz-Credential=secret", "https://example.com/?key=secret",
                    "https://[::1]/", "https://2130706433/", "https://example.com:99999/"):
            with self.subTest(url=url):
                self.assertIsNone(research.safe_public_url(url))
        self.assertEqual(research.safe_public_url("https://example.com/news#section"), "https://example.com/news")

    def test_sources_are_deduplicated_bounded_and_snippets_truncated(self):
        client = Mock()
        results = [source(f"https://example.com/news/{index}") for index in range(10)]
        results[0]["text"] = "a" * 2000
        client.invoke_web_search.return_value = {"results": results + [source(None)]}
        result = self.collect(client=client)
        self.assertEqual(len(result["sources"]), 6)
        self.assertEqual(len(result["sources"][0]["excerpt"]), 700)
        self.assertEqual(len({s["url"] for s in result["sources"]}), 6)
        self.assertEqual(client.invoke_web_search.call_count, 2)

    def test_zero_results_is_empty_not_a_claim_that_no_news_exists(self):
        client = Mock()
        client.invoke_web_search.return_value = {"results": []}
        result = self.collect(client=client)
        self.assertEqual(result["webSearch"]["status"], "empty")

    def test_old_sdk_permissions_timeout_and_invalid_plans_degrade(self):
        result = self.collect(client=object())
        self.assertEqual(result["webSearch"]["status"], "unavailable")
        for error, expected in ((RuntimeError("AccessDenied"), "unavailable"), (TimeoutError(), "timeout")):
            client = Mock()
            client.invoke_web_search.side_effect = error
            result = self.collect(client=client)
            self.assertEqual(result["webSearch"]["status"], expected)
            self.assertEqual(result["sources"], [])
        bad_plan = planner()
        bad_plan.invoke_model.side_effect = ValueError("Malformed output")
        client = Mock()
        result = self.collect(bad_plan, client)
        self.assertEqual(result["webSearch"]["status"], "unavailable")
        client.invoke_web_search.assert_not_called()

    def test_partial_search_retains_available_sources(self):
        client = Mock()
        client.invoke_web_search.side_effect = [{"results": [source()]}, TimeoutError()]
        result = self.collect(client=client)
        self.assertEqual(result["webSearch"]["status"], "partial")
        self.assertEqual(len(result["sources"]), 1)

    def test_low_lambda_time_budget_skips_optional_research(self):
        context = Mock()
        context.get_remaining_time_in_millis.return_value = 19000
        plan, client = planner(), Mock()
        result = self.collect(plan, client, context=context)
        self.assertEqual(result["webSearch"]["status"], "timeout")
        plan.invoke_model.assert_not_called()
        client.invoke_web_search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
