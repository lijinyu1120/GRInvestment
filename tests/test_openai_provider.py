import json
from contextlib import redirect_stdout
import io
import os
import sys
import types
import unittest
from unittest.mock import patch

from ai_chatbot_lambda import openai_provider as provider


def message(text, annotations=None):
    return {"type": "message", "content": [{"type": "output_text", "text": text, "annotations": annotations or []}]}


def citation(text, marker, url, title="Public report"):
    start = text.index(marker)
    return {"type": "url_citation", "url": url, "title": title,
            "start_index": start, "end_index": start + len(marker)}


def researched(text="Issuer paid its coupon. citea", url="https://97caijing.com/article/coupon", sources=None):
    marker = "citea"
    return {"status": "completed", "output": [
        {"type": "web_search_call", "status": "completed", "action": {"type": "search", "sources": sources or []}},
        message(text, [citation(text, marker, url)])
    ]}


class MockClient:
    def __init__(self, responses):
        self.results = iter(responses)
        self.calls = []
        self.responses = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        result = next(self.results)
        if isinstance(result, BaseException):
            raise result
        return result


class Context:
    def __init__(self, milliseconds):
        self.milliseconds = milliseconds

    def get_remaining_time_in_millis(self):
        return self.milliseconds


class OpenAIProviderTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"WEB_SEARCH_ENABLED": "true", "OPENAI_MODEL": provider.DEFAULT_MODEL}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_final_answer_has_no_tools_storage_or_conversation(self):
        client = MockClient([{"status": "completed", "output": [message("Your portfolio answer.")]}])
        self.assertEqual(provider.generate_answer("private portfolio $300000", "Use the authenticated account.", client=client), "Your portfolio answer.")
        request = client.calls[0]
        self.assertEqual(request["input"], "private portfolio $300000")
        self.assertEqual(request["model"], "gpt-6.1-terra")
        self.assertEqual(request["reasoning"], {"effort": "low"})
        self.assertEqual(request["max_output_tokens"], 1800)
        self.assertFalse(request["store"])
        for field in ("tools", "previous_response_id", "conversation", "include"):
            self.assertNotIn(field, request)
        self.assertEqual(len(client.calls), 1)

    def test_model_dump_sdk_object_is_supported(self):
        class SDKResponse:
            def model_dump(self, mode):
                self.mode = mode
                return {"status": "completed", "output": [message("SDK answer") ]}
        response = SDKResponse()
        self.assertEqual(provider.generate_answer("question", "instructions", client=MockClient([response])), "SDK answer")
        self.assertEqual(response.mode, "json")

    def test_missing_key_and_sdk_are_distinguishable_configuration_errors(self):
        with self.assertRaises(provider.OpenAIConfigurationError):
            provider.generate_answer("question", "instructions")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "server-secret"}), patch.dict(sys.modules, {"openai": None}):
            with self.assertRaises(provider.OpenAIConfigurationError) as raised:
                provider.generate_answer("question", "instructions")
        self.assertNotIn("server-secret", str(raised.exception))

    def test_sdk_client_uses_server_key_timeout_and_no_retries(self):
        client = MockClient([{"output": [message("Answer")]}])
        seen = []
        def constructor(**kwargs):
            seen.append(kwargs)
            return client
        module = types.SimpleNamespace(OpenAI=constructor)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "server-only-key"}), patch.dict(sys.modules, {"openai": module}):
            self.assertEqual(provider.generate_answer("question", "rules"), "Answer")
        self.assertEqual(seen, [{"api_key": "server-only-key", "timeout": provider.ANSWER_TIMEOUT_SECONDS, "max_retries": 0}])

    def test_final_api_timeout_rate_limit_quota_and_empty_output_are_safe_failures(self):
        class RateLimitError(Exception):
            pass
        for result in (TimeoutError("secret"), RateLimitError("secret quota"),
                       {"output": []}, {"status": "incomplete", "output": [message("truncated")]},
                       {"status": "failed", "error": {"message": "secret"}}):
            client = MockClient([result])
            with self.subTest(result=type(result).__name__):
                with self.assertRaises(provider.OpenAIUnavailableError) as raised:
                    provider.generate_answer("private", "rules", client=client)
                self.assertNotIn("secret", str(raised.exception))
                self.assertEqual(len(client.calls), 1)

    def test_timeout_budget_can_skip_requests(self):
        client = MockClient([])
        with self.assertRaises(provider.OpenAIUnavailableError):
            provider.generate_answer("question", "rules", context=Context(800), client=client)
        result = provider.collect_openai_research("latest news", context=Context(10000), client=client)
        self.assertEqual(result["webSearch"]["status"], "timeout")
        self.assertEqual(client.calls, [])

    def test_disabled_research_does_not_create_client_or_call_api(self):
        for flag in (None, "false"):
            with patch.dict(os.environ, {"WEB_SEARCH_ENABLED": flag} if flag else {}, clear=True):
                with patch.object(provider, "_new_client", side_effect=AssertionError("must stay disabled")):
                    result = provider.collect_openai_research("latest news")
            self.assertEqual(result["webSearch"]["status"], "disabled")
            self.assertEqual(result["sources"], [])

    def test_public_request_redacts_identity_and_money_and_uses_only_public_metadata(self):
        client = MockClient([researched()])
        sub = "00000000-0000-4000-8000-000000000101"
        result = provider.collect_openai_research(
            f"Latest issuer news? investor@example.com {sub} $300000 https://private.example.com?token=secret", client=client)
        self.assertEqual(result["webSearch"]["status"], "ok")
        request = client.calls[0]
        serialized = json.dumps(request)
        for private in (sub, "investor@example.com", "300000", "private.example.com", "token=secret"):
            self.assertNotIn(private, serialized)
        self.assertEqual(set(json.loads(request["input"])), {"question", "publicBond", "todayUTC", "officialDocuments"})
        self.assertEqual(request["tools"], [{"type": "web_search", "search_context_size": "low", "filters": {"allowed_domains": ["97caijing.com"]}}])
        self.assertEqual(request["tool_choice"], "auto")
        self.assertEqual(request["max_tool_calls"], 1)
        self.assertEqual(request["include"], ["web_search_call.action.sources"])
        self.assertFalse(request["store"])
        self.assertEqual(len(client.calls), 1)

    def test_no_search_means_not_needed_and_no_model_memory_as_evidence(self):
        client = MockClient([{"output": [message("An uncited claim about the issuer.")]}])
        result = provider.collect_openai_research("calculate my personal return", client=client)
        self.assertEqual(result["webSearch"]["status"], "not_needed")
        self.assertEqual(result["sources"], [])
        self.assertNotIn("summary", result)
        self.assertEqual(len(client.calls), 1)

    def test_no_cited_sources_triggers_only_one_unrestricted_fallback(self):
        empty = {"output": [{"type": "web_search_call", "action": {"type": "search", "sources": [{"url": "https://97caijing.com/uncited"}]}}, message("Uncited generated claim.")]}
        client = MockClient([empty, researched(url="https://www.hkex.com.hk/news/bond")])
        result = provider.collect_openai_research("latest issuer news", client=client)
        self.assertEqual(result["webSearch"]["status"], "ok")
        self.assertEqual(len(client.calls), 2)
        self.assertNotIn("filters", client.calls[1]["tools"][0])
        self.assertEqual(result["sources"][0]["url"], "https://www.hkex.com.hk/news/bond")
        self.assertNotIn("Uncited", json.dumps(result))

    def test_two_empty_searches_are_empty_without_passing_uncited_claims(self):
        empty = {"output": [{"type": "web_search_call", "action": {}}, message("No news exists!")]}
        client = MockClient([empty, empty])
        result = provider.collect_openai_research("latest issuer news", client=client)
        self.assertEqual(result["webSearch"]["status"], "empty")
        self.assertEqual(result["sources"], [])
        self.assertNotIn("No news exists", json.dumps(result))
        self.assertEqual(len(client.calls), 2)

    def test_citations_are_bound_to_their_own_claim_and_explicit_source_dates(self):
        text = "An unverified introduction.\n\nIssuer paid its coupon. citea\nThe exchange published a notice. citeb"
        first = "https://www.97caijing.com/news/coupon"
        second = "https://old.97caijing.com/news/notice"
        payload = {"output": [
            {"type": "web_search_call", "action": {"sources": [{"url": first, "publishedAt": "2026-12-03"}, {"url": second}]}},
            message(text, [citation(text, "citea", first), citation(text, "citeb", second)])
        ]}
        result = provider.collect_openai_research("latest news", client=MockClient([payload]))
        self.assertEqual([source["id"] for source in result["sources"]], ["W1", "W2"])
        a, b = result["sources"]
        self.assertEqual(a["excerpt"], "Issuer paid its coupon.")
        self.assertEqual(b["excerpt"], "The exchange published a notice.")
        self.assertEqual(a["publishedAt"], "2026-12-03T00:00:00")
        self.assertIsNone(b["publishedAt"])
        self.assertNotIn("unverified", json.dumps(result))

    def test_unsafe_urls_and_missing_offsets_never_become_evidence(self):
        unsafe = ["https://127.0.0.1/news", "file:///tmp/news", "https://97caijing.com/a?api_key=secret", "https://user:pass@97caijing.com/a", "https://97caijing.com.evil.invalid/a"]
        text = "An unsupported claim. citea"
        annotations = [citation(text, "citea", url) for url in unsafe]
        annotations += [{"type": "url_citation", "url": "https://97caijing.com/no-offsets"},
                        {**citation(text, "citea", "https://97caijing.com/invalid-offsets"), "end_index": 100000}]
        payload = {"output": [{"type": "web_search_call", "action": {}}, message(text, annotations)]}
        result = provider.collect_openai_research("latest news", client=MockClient([payload, payload]))
        self.assertEqual(result["sources"], [])
        self.assertEqual(result["webSearch"]["status"], "empty")

    def test_two_sources_for_one_sentence_and_two_sentences_in_one_paragraph(self):
        text = "First supported claim. citea citeb Second supported claim. citec"
        urls = [f"https://97caijing.com/{letter}" for letter in "abc"]
        payload = {"output": [{"type": "web_search_call", "action": {}}, message(text, [
            citation(text, f"cite{letter}", url) for letter, url in zip("abc", urls)
        ])]}
        result = provider.collect_openai_research("latest news", client=MockClient([payload]))
        self.assertEqual([source["excerpt"] for source in result["sources"]], [
            "First supported claim.", "First supported claim.", "Second supported claim."
        ])

    def test_failed_search_item_is_unavailable_instead_of_no_news_or_not_needed(self):
        payload = {"status": "completed", "output": [
            {"type": "web_search_call", "status": "failed", "action": {}}, message("No news exists.")
        ]}
        result = provider.collect_openai_research("latest news", client=MockClient([payload]))
        self.assertEqual(result["sources"], [])
        self.assertEqual(result["webSearch"]["status"], "unavailable")

    def test_mixed_completed_and_searching_calls_keep_only_completed_attributed_citations(self):
        first = "https://97caijing.com/completed-search"
        opened = "https://old.97caijing.com/completed-page"
        unfinished = "https://97caijing.com/unfinished"
        text = "First verified report. citea\nSecond verified report. citeb\nUnsupported report. citec"
        for status in ("searching", "failed"):
            with self.subTest(status=status):
                payload = {"status": "completed", "output": [
                    {"type": "web_search_call", "status": "completed", "action": {"sources": [
                        {"url": first, "publishedAt": "2026-12-01"}]}},
                    {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": opened}},
                    {"type": "web_search_call", "status": status, "error": {"message": "PRIVATE_RAW_ERROR"},
                     "action": {"url": unfinished, "sources": [{"url": unfinished},
                        {"url": first, "publishedAt": "2027-01-01", "title": "PRIVATE_RAW_ERROR"}]}},
                    message(text, [citation(text, f"cite{letter}", url)
                                   for letter, url in zip("abc", (first, opened, unfinished))]),
                ]}
                client, output = MockClient([payload]), io.StringIO()
                with redirect_stdout(output):
                    result = provider.collect_openai_research("latest issuer news", client=client)
                self.assertEqual(result["webSearch"]["status"], "partial")
                self.assertEqual([s["url"] for s in result["sources"]], [first, opened])
                self.assertEqual(result["sources"][0]["publishedAt"], "2026-12-01T00:00:00")
                self.assertEqual([s["excerpt"] for s in result["sources"]], ["First verified report.", "Second verified report."])
                self.assertNotIn("PRIVATE_RAW_ERROR", json.dumps(result) + output.getvalue())
                self.assertNotIn("Unsupported", json.dumps(result))
                self.assertEqual(len(client.calls), 1)

    def test_mixed_calls_without_completed_attributed_evidence_are_unavailable_without_fallback(self):
        first, unfinished = "https://97caijing.com/completed", "https://97caijing.com/unfinished"
        for completed in (None, {"type": "web_search_call", "status": "completed", "action": {"url": first}},
                          {"type": "web_search_call", "action": {"url": unfinished}}):
            for cited in (False, True):
                with self.subTest(completed=completed, cited=cited):
                    text = "Unsupported report. citea"
                    calls = [completed] if completed else []
                    payload = {"status": "completed", "output": calls + [
                        {"type": "web_search_call", "status": "searching", "action": {"url": unfinished}},
                        message(text, [citation(text, "citea", unfinished)] if cited else []),
                    ]}
                    client = MockClient([payload])
                    result = provider.collect_openai_research("latest issuer news", client=client)
                    self.assertEqual(result["webSearch"]["status"], "unavailable")
                    self.assertEqual(result["sources"], [])
                    self.assertEqual(len(client.calls), 1)

    def test_mixed_source_identity_ignores_tracking_but_not_document_ids_or_unfinished_sources(self):
        document = "https://links.sgx.com/FileOpen/Offering.ashx?App=Prospectus&FileID=66622"
        different_document = document.replace("66622", "67847")
        opened = "https://www.aephel.com/research/bonds/XS3099012406"
        unfinished = "https://cbonds.com/bonds/1871349/"
        text = "Official document claim. citea\nOpened page claim. citeb\nDifferent document claim. citec\nUnfinished claim. cited"
        payload = {"status": "completed", "output": [
            {"type": "web_search_call", "status": "completed", "action": {"sources": [
                {"url": document + "#page=18", "publishedAt": "2025-06-12"}]}},
            {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": opened}},
            {"type": "web_search_call", "status": "searching", "action": {"sources": [
                {"url": unfinished}, {"url": different_document}]}},
            message(text, [citation(text, f"cite{letter}", url + "&utm_source=openai" if "?" in url
                                   else url + "?utm_source=openai")
                           for letter, url in zip("abcd", (document, opened, different_document, unfinished))]),
        ]}
        sources, searched = provider._research_sources(payload)
        self.assertTrue(searched)
        self.assertTrue(provider.has_incomplete_webcalls(payload))
        self.assertEqual([s["url"] for s in sources], [document, opened])
        self.assertEqual(sources[0]["publishedAt"], "2025-06-12T00:00:00")
        self.assertNotIn("Different document", json.dumps(sources))
        self.assertNotIn("Unfinished claim", json.dumps(sources))

    def test_token_limited_public_research_retains_only_completed_attributed_evidence(self):
        url = "https://97caijing.com/official-document"
        text = "An evidenced option term. citea\nAn unconsulted claim. citeb\nAn uncited truncated tail"
        payload = researched(text=text, url=url, sources=[{"url": url}])
        payload.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        payload["output"][-1] = message(text, [citation(text, "citea", url + "?utm_source=openai"),
                                               citation(text, "citeb", "https://97caijing.com/unconsulted")])
        client, output = MockClient([payload]), io.StringIO()
        with redirect_stdout(output):
            result = provider.collect_openai_research("public bond redemption terms", client=client)
        self.assertEqual(result["webSearch"]["status"], "partial")
        self.assertEqual([s["url"] for s in result["sources"]], [url])
        self.assertEqual(result["sources"][0]["excerpt"], "An evidenced option term.")
        self.assertNotIn("unconsulted", json.dumps(result))
        self.assertNotIn("truncated tail", json.dumps(result))
        self.assertIn('"incompleteReason": "max_output_tokens"', output.getvalue())
        self.assertEqual(client.calls[0]["max_output_tokens"], 2000)
        self.assertEqual(len(client.calls), 1)
        with self.assertRaises(provider.OpenAIUnavailableError):
            provider.generate_answer("private", "rules", client=MockClient([payload]))

    def test_token_limited_research_without_attributed_completed_evidence_and_other_terminal_errors_are_unavailable(self):
        url = "https://97caijing.com/official-document"
        base = researched(url=url, sources=[{"url": url}])
        base.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        for change in ("no_sources", "no_citation", "legacy_call", "searching_call", "content_filter", "unknown_reason", "error", "failed"):
            with self.subTest(change=change):
                payload = json.loads(json.dumps(base))
                if change == "no_sources":
                    payload["output"][0]["action"]["sources"] = []
                elif change == "no_citation":
                    payload["output"][-1]["content"][0]["annotations"] = []
                elif change in ("legacy_call", "searching_call"):
                    payload["output"][0]["status"] = None if change == "legacy_call" else "searching"
                elif change in ("content_filter", "unknown_reason"):
                    payload["incomplete_details"]["reason"] = "content_filter" if change == "content_filter" else "other"
                elif change == "error":
                    payload["error"] = {"message": "PRIVATE_RAW_ERROR"}
                else:
                    payload["status"] = "failed"
                client, output = MockClient([payload]), io.StringIO()
                with redirect_stdout(output):
                    result = provider.collect_openai_research("public redemption terms", client=client)
                self.assertEqual(result["webSearch"]["status"], "unavailable")
                self.assertEqual(result["sources"], [])
                self.assertEqual(len(client.calls), 1)
                self.assertNotIn("PRIVATE_RAW_ERROR", json.dumps(result) + output.getvalue())

    def test_total_research_deadline_skips_the_second_call(self):
        empty = {"output": [{"type": "web_search_call", "action": {}}]}
        client = MockClient([empty])
        with patch.object(provider.time, "monotonic", side_effect=[0, 0, provider.RESEARCH_TOTAL_TIMEOUT_SECONDS]):
            result = provider.collect_openai_research("latest news", client=client)
        self.assertEqual(result["webSearch"]["status"], "timeout")
        self.assertEqual(len(client.calls), 1)

    def test_research_failures_are_soft_without_retry_or_secret_error_output(self):
        class RateLimitError(Exception):
            pass
        for error, expected in [(TimeoutError("sk-secret"), "timeout"), (RateLimitError("sk-secret quota"), "unavailable")]:
            client = MockClient([error])
            result = provider.collect_openai_research("latest news", client=client)
            self.assertEqual(result["webSearch"]["status"], expected)
            self.assertEqual(result["sources"], [])
            self.assertNotIn("sk-secret", json.dumps(result))
            self.assertEqual(len(client.calls), 1)
        result = provider.collect_openai_research("latest news")
        self.assertEqual(result["webSearch"]["status"], "unavailable")

    def test_sync_research_uses_each_requests_public_instrument_without_cross_user_defaults(self):
        current = provider.public_bond_metadata({"isin": "XS3099012406"})
        legacy = provider.public_bond_metadata({})
        client = MockClient([researched(), researched()])
        for metadata in (current, legacy):
            result = provider.collect_openai_research(
                "Latest issuer news? investor@example.com $100000", client=client, metadata=metadata
            )
            self.assertEqual(result["webSearch"]["status"], "ok")
        requests = [json.loads(call["input"]) for call in client.calls]
        self.assertEqual(requests[0]["publicBond"], current)
        self.assertEqual(requests[1]["publicBond"], legacy)
        self.assertEqual(requests[0]["officialDocuments"], provider.public_bond_reference_urls(current))
        self.assertEqual(requests[1]["officialDocuments"], provider.public_bond_reference_urls(legacy))
        self.assertIn("prospectus", client.calls[0]["instructions"])
        self.assertIn("not guaranteed redemption", client.calls[0]["instructions"])
        self.assertNotIn("XS3298830434", client.calls[0]["input"])
        self.assertNotIn("XS3099012406", client.calls[1]["input"])
        for call in client.calls:
            self.assertNotIn("investor@example.com", call["input"])
            self.assertNotIn("100000", call["input"])

    def test_safe_diagnostic_has_only_allowed_categories_and_never_stringifies_errors(self):
        secret = "PRIVATE-sentinel-email@example.com-$12345-jobToken"
        class BadRequestError(Exception):
            status_code = 400
            code = "unsupported_value"
            param = "reasoning.effort"
            request_id = "req_test123"
            body = {"secret": secret}
            headers = {"secret": secret}
            def __str__(self):
                raise AssertionError("Diagnostic must not stringify an exception")
        payload = {"id": "resp_" + secret, "input": secret, "status": "incomplete",
                   "incomplete_details": {"reason": "max_output_tokens", "message": secret},
                   "error": {"code": "server_error", "message": secret},
                   "output": [{"type": "web_search_call", "status": "failed", "action": {"query": secret}},
                              message(secret)]}
        output = io.StringIO()
        with redirect_stdout(output):
            provider.log_research_diagnostic("resolve", error=BadRequestError(), payload=payload)
        self.assertNotIn(secret, output.getvalue())
        logged = json.loads(output.getvalue().split(": ", 1)[1])
        self.assertEqual(set(logged), {"phase", "exceptionType", "httpStatus", "errorCode", "errorParam", "requestId",
                                       "responseStatus", "incompleteReason", "webSearchCallStatusCounts"})
        self.assertEqual(logged["exceptionType"], "BadRequestError")
        self.assertEqual(logged["httpStatus"], 400)
        self.assertEqual(logged["errorCode"], "unsupported_value")
        self.assertEqual(logged["errorParam"], "reasoning.effort")
        self.assertEqual(logged["requestId"], "req_test123")
        self.assertEqual(logged["incompleteReason"], "max_output_tokens")
        self.assertEqual(logged["webSearchCallStatusCounts"], {"failed": 1})

    def test_diagnostic_masks_unknown_strings_and_rejects_non_request_identifiers(self):
        secret = "PRIVATE_SENTINEL"
        error = type(secret, (Exception,), {"code": secret, "param": secret, "request_id": "resp_" + secret,
                                           "status_code": True})()
        output = io.StringIO()
        with redirect_stdout(output):
            provider.log_research_diagnostic(secret, error, {
                "status": secret, "incomplete_details": {"reason": secret},
                "output": [{"type": "web_search_call", "status": secret}],
            })
        self.assertNotIn(secret, output.getvalue())
        logged = json.loads(output.getvalue().split(": ", 1)[1])
        for field in ("phase", "exceptionType", "errorCode", "errorParam", "responseStatus", "incompleteReason"):
            self.assertEqual(logged[field], "other")
        self.assertIsNone(logged["httpStatus"])
        self.assertIsNone(logged["requestId"])
        self.assertEqual(logged["webSearchCallStatusCounts"], {"other": 1})

    def test_sync_source_failure_logs_only_safe_status_without_question_or_response_text(self):
        secret = "PRIVATE_SYNC_SENTINEL"
        payload = {"status": "completed", "output": [
            {"type": "web_search_call", "status": "failed", "action": {"query": secret}}, message(secret),
        ]}
        output = io.StringIO()
        with redirect_stdout(output):
            result = provider.collect_openai_research(secret, client=MockClient([payload]))
        self.assertEqual(result["webSearch"]["status"], "unavailable")
        self.assertNotIn(secret, output.getvalue())
        self.assertIn('"phase": "sync_sources"', output.getvalue())
        self.assertIn('"failed": 1', output.getvalue())


if __name__ == "__main__":
    unittest.main()
