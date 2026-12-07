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
        sub = "00000000-0000-4000-8000-000000000101"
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

    def test_official_reference_urls_are_server_owned_and_match_only_known_isins(self):
        metadata = research.public_bond_metadata({"isin": "XS3099012406"})
        expected = [
            "https://www.hkexnews.hk/listedco/listconews/sehk/2025/0630/2025063000574_c.pdf",
            "https://links.sgx.com/1.0.0/prospectus-circulars/55163",
        ]
        self.assertEqual(research.public_bond_reference_urls(metadata), expected)
        self.assertEqual(research.public_bond_reference_urls({**metadata, "url": "https://untrusted.example.com"}), expected)
        refs = research.public_bond_reference_urls(metadata)
        refs.clear()
        self.assertEqual(research.public_bond_reference_urls(metadata), expected)
        for unknown in ({}, {"isin": "XS0000000000"}, {"isin": []}, None):
            self.assertEqual(research.public_bond_reference_urls(unknown), [])
        legacy = research.public_bond_reference_urls(research.public_bond_metadata({}))
        self.assertTrue(legacy)
        self.assertTrue(set(legacy).isdisjoint(expected))

    def test_unsafe_urls_and_credential_links_are_dropped(self):
        for url in ("javascript:alert(1)", "file:///etc/passwd", "http://127.0.0.1/", "http://169.254.169.254/",
                    "https://user:password@example.com/", "https://host.internal/", "http://localhost/",
                    "https://example.com/?X-Amz-Credential=secret", "https://example.com/?key=secret",
                    "https://[::1]/", "https://2130706433/", "https://example.com:99999/"):
            with self.subTest(url=url):
                self.assertIsNone(research.safe_public_url(url))
        self.assertEqual(research.safe_public_url("https://example.com/news#section"), "https://example.com/news")

    def test_source_identity_removes_tracking_but_keeps_document_parameters_and_exact_paths(self):
        url = "https://links.sgx.com/FileOpen/Offering%20Memorandum.ashx?App=Prospectus&FileID=66622"
        tracked = url + "&utm_source=openai&UTM_campaign=bonds&fbclid=click&gclid=click#page=18"
        self.assertEqual(research.public_source_identity(tracked), url)
        self.assertEqual(research.public_source_identity(url + "&u%74m_medium=search"), url)
        self.assertNotEqual(research.public_source_identity(tracked),
                            research.public_source_identity(url.replace("66622", "67847")))
        self.assertEqual(research.public_source_identity("https://example.com/a?ref=offering&utm_source=openai"),
                         "https://example.com/a?ref=offering")
        self.assertEqual(research.public_source_identity("https://example.com/a?document=utm_source"),
                         "https://example.com/a?document=utm_source")
        self.assertNotEqual(research.public_source_identity("https://cbonds.com/bonds/1871349/"),
                            research.public_source_identity("https://cbonds.com/bonds/1871349"))
        self.assertIsNone(research.public_source_identity("https://example.com/a?api_key=secret&utm_source=openai"))
        self.assertIsNone(research.public_source_identity("https://example.com/a?utm_token=secret"))
        for query in ("edition=", "id=123&id=124", "id=124&id=123", "notutm_source=report"):
            original = "https://example.com/a?" + query
            self.assertEqual(research.public_source_identity(original + "&utm_source=openai"), original)
        self.assertNotEqual(research.public_source_identity("https://example.com/a?edition="),
                            research.public_source_identity("https://example.com/a"))
        self.assertNotEqual(research.public_source_identity("https://example.com/a?id=123&id=124"),
                            research.public_source_identity("https://example.com/a?id=124&id=123"))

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

    def test_holding_identity_has_two_explicit_instrument_routes(self):
        legacy = research.public_bond_metadata({"nominalPrincipal": 100, "actualTradeAmount": 90})
        current = research.public_bond_metadata({
            "isin": "XS3099012406", "symbol": "FUTLAN11.8806/26/28Corp", "issuer": "SEAZEN GROUP LTD",
            "couponRate": 11.88, "maturityDate": "2028-06-26", "priceDataKey": "portfolios/other/portfolio.json",
        })
        self.assertEqual(legacy["isin"], "XS3298830434")
        self.assertEqual(research.bond_price_key(legacy), "bond_values_093027.json")
        self.assertEqual(current["isin"], "XS3099012406")
        self.assertEqual(research.bond_price_key(current), "bond_values_062628.json")
        self.assertNotIn("priceDataKey", current)
        self.assertNotIn("nominalPrincipal", legacy)
        with patch.dict("os.environ", {"BOND_PUBLIC_METADATA_JSON": json.dumps({"isin": "XS3099012406"})}):
            self.assertEqual(research.public_bond_metadata({})["isin"], "XS3298830434")

    def test_unknown_missing_or_conflicting_identity_does_not_default_to_2029(self):
        for holding in (
            {"isin": None}, {"isin": ""}, {"symbol": None},
            {"symbol": "FUTLAN 11.88 06/26/28"}, {"isin": "UNKNOWN"},
            {"isin": "XS3099012406", "symbol": "FTLNHD 11.8 03/09/29"},
            {"isin": "XS3099012406", "issuer": "New Metro Global Limited"},
            {"isin": "XS3099012406", "maturityDate": "2029-03-09"},
            {"isin": "XS3099012406", "couponRate": "NaN"},
        ):
            with self.subTest(holding=holding):
                metadata = research.public_bond_metadata(holding)
                self.assertEqual(metadata, {"assetClass": "bond"})
                self.assertIsNone(research.bond_price_key(metadata))

    def test_web_planning_uses_request_instrument_instead_of_global_defaults(self):
        metadata = research.public_bond_metadata({"isin": "XS3099012406"})
        plan, client = planner(True, "FUTLAN 11.88 06/26/28 XS3099012406 news"), Mock()
        client.invoke_web_search.return_value = {"results": []}
        research.collect_web_research("This issuer's news?", "model", planner_client=plan,
                                      search_client=client, metadata=metadata)
        request = json.loads(plan.invoke_model.call_args.kwargs["body"])
        public = json.loads(request["messages"][0]["content"])
        self.assertEqual(public["publicBond"], metadata)
        self.assertNotIn("XS3298830434", request["messages"][0]["content"])
        self.assertIn("XS3099012406", client.invoke_web_search.call_args.kwargs["searchQuery"])

    def test_public_protection_is_stable_and_idempotent_after_metadata_key_sorting(self):
        metadata = research.public_bond_metadata({"isin": "XS3099012406"})
        question = f"{metadata['symbol']} {metadata['isin']} latest news? Invested $11.88 on 2028-06-26."
        canonical = json.loads(json.dumps(metadata, sort_keys=True))
        first = research.redact_public_question(question, public_values=metadata.values())
        reordered = research.redact_public_question(question, public_values=canonical.values())
        self.assertEqual(first, reordered)
        self.assertEqual(research.redact_public_question(first, public_values=canonical.values()), first)
        self.assertIn(metadata["symbol"], first)
        self.assertIn(metadata["isin"], first)
        amount_only = research.redact_public_question("I invested $11.88 on 2028-06-26.", public_values=metadata.values())
        self.assertNotIn("11.88", amount_only)
        self.assertNotIn("2028-06-26", amount_only)
        repeated = list(metadata.values()) + list(reversed(list(metadata.values())))
        self.assertEqual(research.redact_public_question(question, public_values=repeated), first)


if __name__ == "__main__":
    unittest.main()
