import base64
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from ai_chatbot_lambda import async_research as research
from ai_chatbot_lambda import openai_provider


USER_SUB = "00000000-0000-4000-8000-000000000001"
OTHER_SUB = "00000000-0000-4000-8000-000000000002"
SIGNING_KEY = "a-test-only-signing-key-with-at-least-32-bytes"
MESSAGE = "What is the latest public issuer news?"


def response(response_id="resp_first", status="queued", searched=False, cited=False, url="https://97caijing.com/news/public"):
    output = []
    if searched:
        output.append({"type": "web_search_call", "status": "completed", "action": {"type": "search", "sources": []}})
    text = "The issuer published a public notice. citea" if cited else "Unverified generated text must not become evidence."
    annotations = []
    if cited:
        marker = "citea"
        start = text.index(marker)
        annotations = [{"type": "url_citation", "url": url, "title": "Public issuer notice",
                        "start_index": start, "end_index": start + len(marker)}]
    if status == "completed":
        output.append({"type": "message", "content": [{"type": "output_text", "text": text, "annotations": annotations}]})
    return {"id": response_id, "status": status, "output": output}


class Client:
    def __init__(self, creates=(), retrieves=()):
        self.responses = self
        self.creates = iter(creates)
        self.retrieves = iter(retrieves)
        self.create_calls = []
        self.retrieve_calls = []

    @staticmethod
    def result(iterator):
        value = next(iterator)
        if isinstance(value, Exception):
            raise value
        return value

    def create(self, **kwargs):
        self.create_calls.append(kwargs)
        return self.result(self.creates)

    def retrieve(self, response_id, **kwargs):
        self.retrieve_calls.append((response_id, kwargs))
        return self.result(self.retrieves)


class Context:
    def __init__(self, remaining):
        self.remaining = remaining

    def get_remaining_time_in_millis(self):
        return self.remaining


class AsyncResearchTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"WEB_SEARCH_ENABLED": "true", "CHATBOT_JOB_SIGNING_KEY": SIGNING_KEY}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.clock = patch.object(research.time, "time", return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def start(self, client, question=MESSAGE, original_message=MESSAGE):
        return research.start_research(question, USER_SUB, original_message, client=client)

    def poll(self, token, client, original_message=MESSAGE):
        return research.poll_research(token, USER_SUB, original_message, client=client)

    def test_slow_research_survives_more_than_thirty_seconds_and_multiple_lambda_invocations(self):
        initial_client = Client(creates=[response()])
        initial = self.start(initial_client)
        self.assertTrue(initial["pending"])
        self.assertEqual(initial["retryAfter"], 2)
        self.assertNotIn("responseId", initial)
        token = initial["jobToken"]
        self.now.return_value = 1035
        second_client = Client(retrieves=[response(status="in_progress")])
        pending = self.poll(token, second_client)
        self.assertEqual(pending["jobToken"], token)
        self.now.return_value = 1075
        final_client = Client(retrieves=[response(status="completed", searched=True, cited=True)])
        final = self.poll(token, final_client)
        self.assertFalse(final["pending"])
        self.assertEqual(final["research"]["webSearch"]["status"], "ok")
        self.assertEqual(final["research"]["sources"][0]["id"], "W1")
        self.assertEqual(len(initial_client.create_calls), 1)
        self.assertEqual(len(second_client.retrieve_calls), 1)
        self.assertEqual(len(final_client.retrieve_calls), 1)
        self.assertEqual(final_client.create_calls, [])

    def test_instrument_metadata_is_public_signed_and_kept_when_poll_completes(self):
        metadata = research.public_bond_metadata({"isin": "XS3099012406"})
        client = Client(creates=[response()])
        started = research.start_research(MESSAGE, USER_SUB, MESSAGE, client=client, metadata=metadata)
        request = json.loads(client.create_calls[0]["input"])
        self.assertEqual(request["publicBond"], metadata)
        self.assertEqual(request["officialDocuments"], research.public_bond_reference_urls(metadata))
        self.assertIn("prospectus", client.create_calls[0]["instructions"])
        self.assertIn("not guaranteed redemption", client.create_calls[0]["instructions"])
        self.assertNotIn("XS3298830434", client.create_calls[0]["input"])
        self.assertNotIn(USER_SUB, client.create_calls[0]["input"])
        token = started["jobToken"]
        encoded, signature = token.split(".")
        job = json.loads(base64.urlsafe_b64decode(encoded + "=="))
        self.assertEqual(job["meta"], metadata)
        self.assertNotIn("officialDocuments", job)
        self.assertNotIn("officialDocuments", job["meta"])
        job["meta"]["isin"] = "XS3298830434"
        modified = base64.urlsafe_b64encode(json.dumps(job).encode()).rstrip(b"=").decode() + "." + signature
        blocked_client = Client()
        with self.assertRaises(research.InvalidResearchJob):
            self.poll(modified, blocked_client)
        self.assertEqual(blocked_client.retrieve_calls, [])
        final_client = Client(retrieves=[response(status="completed", searched=True, cited=True)])
        result = self.poll(token, final_client)
        self.assertEqual(result["bondMetadata"], metadata)
        self.assertEqual(len(final_client.retrieve_calls), 1)
        self.assertEqual(final_client.create_calls, [])

    def test_background_request_has_only_sanitized_public_data_and_short_network_timeout(self):
        original = f"{MESSAGE} Email private@example.com sub {USER_SUB} I own $300000; token=secret"
        client = Client(creates=[response()])
        pending = self.start(client, question=original, original_message=original)
        request = client.create_calls[0]
        self.assertTrue(request["background"])
        self.assertTrue(request["store"])
        self.assertEqual(request["max_tool_calls"], 2)
        self.assertLessEqual(request["timeout"], 6)
        self.assertNotIn("background_options", request)
        self.assertNotIn("previous_response_id", request)
        self.assertEqual(request["tools"], [{"type": "web_search", "search_context_size": "low"}])
        self.assertIn("first search site:97caijing.com", request["instructions"])
        self.assertIn("broader authoritative public sources", request["instructions"])
        self.assertEqual(set(json.loads(request["input"])), {"question", "publicBond", "todayUTC", "officialDocuments"})
        for private in ("private@example.com", USER_SUB, "300000", "secret", "portfolio", "holdings"):
            self.assertNotIn(private, request["input"])
        self.assertLessEqual(len(pending["jobToken"]), 6144)
        decoded = json.loads(base64.urlsafe_b64decode(pending["jobToken"].split(".")[0] + "=="))
        self.assertEqual(decoded["sub"], USER_SUB)
        self.assertNotIn(original, json.dumps(decoded))
        self.assertNotIn("private@example.com", json.dumps(decoded))
        self.assertNotIn("300000", json.dumps(decoded))

    def test_one_background_response_can_complete_two_public_searches_without_new_response(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        self.now.return_value = 1040
        payload = response(status="completed", searched=True, cited=True, url="https://www.hkex.com.hk/news/public")
        payload["output"].insert(0, {"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "site:97caijing.com issuer news", "sources": []}})
        client = Client(retrieves=[payload])
        final = self.poll(token, client)
        self.assertFalse(final["pending"])
        self.assertEqual(final["research"]["webSearch"]["status"], "ok")
        self.assertEqual(len(client.retrieve_calls), 1)
        self.assertEqual(client.create_calls, [])
        job = research._decode_job(token, USER_SUB, MESSAGE, SIGNING_KEY.encode())
        self.assertEqual(job["stage"], "web")
        self.assertEqual(job["exp"], 1180)
        self.assertEqual(final["research"]["sources"][0]["url"], "https://www.hkex.com.hk/news/public")

    def test_empty_result_never_creates_another_response(self):
        client = Client(creates=[response(status="completed", searched=True)])
        result = self.start(client)
        self.assertFalse(result["pending"])
        self.assertEqual(result["research"]["webSearch"]["status"], "empty")
        self.assertEqual(result["research"]["sources"], [])
        self.assertEqual(len(client.create_calls), 1)
        self.assertNotIn("Unverified", json.dumps(result))

    def test_replaying_the_old_token_only_retrieves_and_never_creates_more_searches(self):
        initial = Client(creates=[response()])
        token = self.start(initial)["jobToken"]
        client = Client(retrieves=[response(status="completed", searched=True) for _ in range(3)])
        for _ in range(3):
            result = self.poll(token, client)
            self.assertFalse(result["pending"])
            self.assertEqual(result["research"]["webSearch"]["status"], "empty")
        self.assertEqual(len(initial.create_calls), 1)
        self.assertEqual(len(client.retrieve_calls), 3)
        self.assertEqual(client.create_calls, [])

    def test_transient_retrieve_timeout_rate_limit_connection_and_server_error_keep_same_job(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        class StatusError(Exception):
            def __init__(self, status):
                self.status_code = status
        for error in (TimeoutError("secret"), ConnectionError("secret"), StatusError(429), StatusError(503)):
            with self.subTest(error=type(error).__name__):
                client = Client(retrieves=[error])
                result = self.poll(token, client)
                self.assertTrue(result["pending"])
                self.assertEqual(result["jobToken"], token)
                self.assertEqual(len(client.retrieve_calls), 1)
                self.assertEqual(client.create_calls, [])
                self.assertNotIn("secret", json.dumps(result))

    def test_missing_or_weak_signing_key_is_safe_config_error_before_any_api_call(self):
        for key in ("", "short"):
            with patch.dict(os.environ, {"CHATBOT_JOB_SIGNING_KEY": key}):
                client = Client()
                with self.assertRaises(openai_provider.OpenAIConfigurationError):
                    self.start(client)
                self.assertEqual(client.create_calls, [])

    def test_tamper_cross_user_changed_message_expired_and_oversized_jobs_are_rejected_before_retrieve(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        payload, signature = token.split(".")
        bad_signature = ("A" if signature[0] != "A" else "B") + signature[1:]
        cases = [
            (payload + "." + bad_signature, USER_SUB, MESSAGE),
            (token, OTHER_SUB, MESSAGE), (token, USER_SUB, MESSAGE + " changed"),
            ("x" * 8193, USER_SUB, MESSAGE), ("not.a.valid.token", USER_SUB, MESSAGE),
        ]
        for value, sub, original in cases:
            client = Client()
            with self.subTest(case=value[:10]), self.assertRaises(research.InvalidResearchJob):
                research.poll_research(value, sub, original, client=client)
            self.assertEqual(client.retrieve_calls, [])
            self.assertEqual(client.create_calls, [])
        self.now.return_value = 1180
        with self.assertRaises(research.InvalidResearchJob):
            self.poll(token, Client())

    def test_signed_but_invalid_job_fields_are_rejected(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        original = research._decode_job(token, USER_SUB, MESSAGE, SIGNING_KEY.encode())
        for updates in ({"stage": "third"}, {"rid": "../responses/private"}, {"exp": 2000},
                        {"v": True}, {"q": "private@example.com"}, {"meta": {"portfolio": "secret"}},
                        {"asOf": "yesterday"}, {"iat": 1100, "exp": 1280}):
            invalid = research._encode_job({**original, **updates}, SIGNING_KEY.encode())
            client = Client()
            with self.subTest(fields=updates), self.assertRaises(research.InvalidResearchJob):
                self.poll(invalid, client)
            self.assertEqual(client.retrieve_calls, [])

    def test_disabled_search_and_not_needed_do_not_require_external_calls(self):
        with patch.dict(os.environ, {"WEB_SEARCH_ENABLED": "false", "CHATBOT_JOB_SIGNING_KEY": ""}):
            result = self.start(Client())
        self.assertEqual(result["research"]["webSearch"]["status"], "disabled")
        client = Client(creates=[response(status="completed")])
        result = self.start(client)
        self.assertEqual(result["research"]["webSearch"]["status"], "not_needed")
        self.assertEqual(result["research"]["sources"], [])
        self.assertEqual(len(client.create_calls), 1)
        empty = self.start(Client(), question="private@example.com $300000")
        self.assertEqual(empty["research"]["webSearch"]["status"], "not_needed")

    def test_terminal_failed_cancelled_expired_and_incomplete_do_not_restart(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        for status in ("failed", "cancelled", "expired", "incomplete"):
            client = Client(retrieves=[response(status=status)])
            result = self.poll(token, client)
            self.assertFalse(result["pending"])
            self.assertEqual(result["research"]["webSearch"]["status"], "timeout" if status == "expired" else "unavailable")
            self.assertEqual(client.create_calls, [])

    def test_immediately_completed_research_can_return_evidence_without_polling(self):
        result = self.start(Client(creates=[response(status="completed", searched=True, cited=True)]))
        self.assertFalse(result["pending"])
        self.assertEqual(result["research"]["webSearch"]["status"], "ok")
        self.assertNotIn("jobToken", result)

    def test_mixed_tool_calls_return_partial_for_start_and_poll_without_restarting(self):
        first, unfinished = "https://97caijing.com/completed", "https://97caijing.com/unfinished"
        text = "Completed public evidence. citea\nUnsupported public claim. citeb"
        payload = response(status="completed")
        payload["output"] = [
            {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": first}},
            {"type": "web_search_call", "status": "searching", "error": {"message": "PRIVATE_RAW_ERROR"},
             "action": {"sources": [{"url": unfinished}]}},
            {"type": "message", "content": [{"type": "output_text", "text": text, "annotations": [
                {"type": "url_citation", "url": url + "?utm_source=openai", "start_index": text.index(marker),
                 "end_index": text.index(marker) + len(marker)}
                for marker, url in (("citea", first), ("citeb", unfinished))]}]},
        ]
        for poll in (False, True):
            with self.subTest(poll=poll):
                output = io.StringIO()
                if poll:
                    token = self.start(Client(creates=[response()]))["jobToken"]
                    client = Client(retrieves=[payload])
                    with redirect_stdout(output):
                        result = self.poll(token, client)
                    self.assertEqual(client.create_calls, [])
                    self.assertEqual(len(client.retrieve_calls), 1)
                else:
                    client = Client(creates=[payload])
                    with redirect_stdout(output):
                        result = self.start(client)
                    self.assertEqual(len(client.create_calls), 1)
                self.assertFalse(result["pending"])
                self.assertEqual(result["research"]["webSearch"]["status"], "partial")
                self.assertEqual([s["url"] for s in result["research"]["sources"]], [first])
                self.assertEqual(result["research"]["sources"][0]["excerpt"], "Completed public evidence.")
                self.assertNotIn("Unsupported", json.dumps(result))
                self.assertNotIn("PRIVATE_RAW_ERROR", json.dumps(result) + output.getvalue())

    def test_only_unfinished_call_citations_remain_unavailable(self):
        for with_completed in (False, True):
            payload = response(status="completed", searched=True, cited=True)
            payload["output"][0]["status"] = "searching"
            payload["output"][0]["action"]["url"] = "https://97caijing.com/news/public"
            if with_completed:
                payload["output"].insert(0, {"type": "web_search_call", "status": "completed",
                                              "action": {"url": "https://97caijing.com/other"}})
            client = Client(creates=[payload])
            result = self.start(client)
            self.assertEqual(result["research"]["webSearch"]["status"], "unavailable")
            self.assertEqual(result["research"]["sources"], [])
            self.assertEqual(len(client.create_calls), 1)

    def test_token_limited_response_keeps_completed_evidence_as_partial_without_new_search(self):
        initial = Client(creates=[response()])
        token = self.start(initial)["jobToken"]
        payload = response(status="completed", searched=True, cited=True)
        payload["output"][0]["action"]["sources"] = [{"url": "https://97caijing.com/news/public"}]
        payload.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
        payload["output"][-1]["content"][0]["text"] += "\nPRIVATE_UNCITED_TRUNCATED_TAIL"
        client, output = Client(retrieves=[payload]), io.StringIO()
        with redirect_stdout(output):
            result = self.poll(token, client)
        self.assertFalse(result["pending"])
        self.assertEqual(result["research"]["webSearch"]["status"], "partial")
        self.assertEqual(len(result["research"]["sources"]), 1)
        self.assertEqual(result["research"]["sources"][0]["excerpt"], "The issuer published a public notice.")
        self.assertNotIn("PRIVATE_UNCITED", json.dumps(result) + output.getvalue())
        self.assertIn('"phase": "resolve"', output.getvalue())
        self.assertIn('"incompleteReason": "max_output_tokens"', output.getvalue())
        self.assertEqual(initial.create_calls[0]["max_output_tokens"], 2000)
        self.assertEqual(len(initial.create_calls), 1)
        self.assertEqual(client.create_calls, [])
        self.assertEqual(len(client.retrieve_calls), 1)

    def test_token_limited_response_without_completed_attributed_citations_stays_unavailable(self):
        for variant in ("annotation_only", "no_citation", "legacy_call", "content_filter", "error"):
            with self.subTest(variant=variant):
                payload = response(status="completed", searched=True, cited=True)
                payload["output"][0]["action"]["sources"] = [{"url": "https://97caijing.com/news/public"}]
                payload.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
                if variant == "annotation_only":
                    payload["output"][0]["action"]["sources"] = []
                elif variant == "no_citation":
                    payload["output"][-1]["content"][0]["annotations"] = []
                elif variant == "legacy_call":
                    payload["output"][0]["status"] = None
                elif variant == "content_filter":
                    payload["incomplete_details"]["reason"] = "content_filter"
                else:
                    payload["error"] = {"message": "PRIVATE_RAW_ERROR"}
                client, output = Client(creates=[payload]), io.StringIO()
                with redirect_stdout(output):
                    result = self.start(client)
                self.assertEqual(result["research"]["webSearch"]["status"], "unavailable")
                self.assertEqual(result["research"]["sources"], [])
                self.assertEqual(len(client.create_calls), 1)
                self.assertNotIn("PRIVATE_RAW_ERROR", json.dumps(result) + output.getvalue())

    def test_create_failure_is_terminal_but_low_poll_budget_preserves_existing_job(self):
        result = self.start(Client(creates=[TimeoutError("secret")]))
        self.assertFalse(result["pending"])
        self.assertEqual(result["research"]["webSearch"]["status"], "timeout")
        token = self.start(Client(creates=[response()]))["jobToken"]
        client = Client()
        result = research.poll_research(token, USER_SUB, MESSAGE, context=Context(100), client=client)
        self.assertTrue(result["pending"])
        self.assertEqual(result["jobToken"], token)
        self.assertEqual(client.retrieve_calls, [])

    def test_invalid_or_mismatched_provider_response_does_not_expose_other_results(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        result = self.poll(token, Client(retrieves=[response("resp_other", "completed", searched=True, cited=True)]))
        self.assertEqual(result["research"]["webSearch"]["status"], "unavailable")
        self.assertEqual(result["research"]["sources"], [])

    def test_long_unicode_public_inputs_produce_a_bounded_verifiable_token(self):
        client = Client(creates=[response()])
        token = self.start(client, question="公开债券新闻" * 1000)["jobToken"]
        self.assertLessEqual(len(token), 6144)
        job = research._decode_job(token, USER_SUB, MESSAGE, SIGNING_KEY.encode())
        self.assertLessEqual(len(job["q"].encode("utf-8")), research.MAX_QUESTION_BYTES)

    def test_private_final_answer_still_has_no_background_storage_or_tools(self):
        client = Client(creates=[{"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "Private answer"}]}]}])
        answer = openai_provider.generate_answer("private portfolio data", "private answer instructions", client=client)
        self.assertEqual(answer, "Private answer")
        self.assertFalse(client.create_calls[0]["store"])
        self.assertNotIn("tools", client.create_calls[0])
        self.assertNotIn("background", client.create_calls[0])

    def test_full_ticker_isin_and_coupon_survive_canonical_metadata_order_without_whitelisting_amounts(self):
        metadata = research.public_bond_metadata({"isin": "XS3099012406"})
        question = f"{metadata['symbol']} {metadata['isin']} latest news? I invested $11.88."
        client = Client(creates=[response()])
        started = research.start_research(question, USER_SUB, question, client=client, metadata=metadata)
        job = research._decode_job(started["jobToken"], USER_SUB, question, SIGNING_KEY.encode())
        self.assertIn(metadata["symbol"], job["q"])
        self.assertIn(metadata["isin"], job["q"])
        self.assertNotIn("invested $11.88", job["q"])
        self.assertEqual(job["meta"]["couponRate"], "11.88")
        done = research.poll_research(started["jobToken"], USER_SUB, question,
                                     client=Client(retrieves=[response(status="completed", searched=True, cited=True)]))
        self.assertEqual(done["research"]["webSearch"]["status"], "ok")

    def test_terminal_incomplete_diagnostic_excludes_response_question_and_job_identifiers(self):
        secret = "PRIVATE_ASYNC_SENTINEL"
        token = self.start(Client(creates=[response()]))["jobToken"]
        payload = response(status="incomplete")
        payload.update(input=secret, incomplete_details={"reason": "max_output_tokens", "message": secret})
        payload["output"] = [{"type": "web_search_call", "status": "completed", "action": {"query": secret}},
                             {"type": "message", "content": [{"type": "output_text", "text": secret}]}]
        client = Client(retrieves=[payload])
        output = io.StringIO()
        with redirect_stdout(output):
            result = self.poll(token, client)
        self.assertEqual(result["research"]["webSearch"]["status"], "unavailable")
        self.assertNotIn(secret, output.getvalue())
        self.assertNotIn(token, output.getvalue())
        self.assertNotIn("resp_first", output.getvalue())
        self.assertNotIn(USER_SUB, output.getvalue())
        self.assertIn('"phase": "resolve"', output.getvalue())
        self.assertIn('"incompleteReason": "max_output_tokens"', output.getvalue())
        self.assertEqual(client.create_calls, [])

    def test_failed_search_parser_and_transient_poll_are_diagnosed_without_changing_their_results(self):
        token = self.start(Client(creates=[response()]))["jobToken"]
        payload = response(status="completed")
        payload["output"] = [{"type": "web_search_call", "status": "failed", "action": {"query": "PRIVATE_SENTINEL"}}]
        output = io.StringIO()
        with redirect_stdout(output):
            result = self.poll(token, Client(retrieves=[payload]))
        self.assertEqual(result["research"]["webSearch"]["status"], "unavailable")
        self.assertIn('"phase": "sources"', output.getvalue())
        self.assertNotIn("PRIVATE_SENTINEL", output.getvalue())
        output = io.StringIO()
        client = Client(retrieves=[TimeoutError("PRIVATE_SENTINEL")])
        with redirect_stdout(output):
            pending = self.poll(token, client)
        self.assertEqual(pending["jobToken"], token)
        self.assertIn('"phase": "retrieve"', output.getvalue())
        self.assertNotIn(token, output.getvalue())
        self.assertNotIn("PRIVATE_SENTINEL", output.getvalue())
        self.assertEqual(client.create_calls, [])


if __name__ == "__main__":
    unittest.main()
