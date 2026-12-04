"""Offline regression checks for the chatbot's authenticated portfolio selection."""

import importlib.util
import io
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "chatbot_lambda", ROOT / "ai_chatbot_lambda" / "lambda_script.py"
)
chatbot = importlib.util.module_from_spec(SPEC)
boto3_stub = types.ModuleType("boto3")
boto3_stub.client = Mock(return_value=Mock())
botocore_config_stub = types.ModuleType("botocore.config")
botocore_config_stub.Config = lambda **kwargs: kwargs
with patch.dict(sys.modules, {"boto3": boto3_stub, "botocore.config": botocore_config_stub}):
    SPEC.loader.exec_module(chatbot)

PORTFOLIOS = {
    path.parent.name: json.loads(path.read_text())
    for path in sorted((ROOT / "goldrain-dev" / "portfolios").glob("*/portfolio.json"))
}
SUBS = list(PORTFOLIOS)
PRICE = {
    "timestamp": "2026-05-16 12:00:00",
    "价格_中间价": "98.5",
    "应付利息": "1.5",
}


class S3Error(Exception):
    def __init__(self, code):
        super().__init__("private bucket ARN and other internal details")
        self.response = {"Error": {"Code": code}}


class ChatbotIdentityTests(unittest.TestCase):
    def setUp(self):
        self.s3 = Mock()
        self.bedrock = Mock()
        self.kb = Mock()
        self.kb.retrieve.return_value = {"retrievalResults": []}
        self.bedrock.invoke_model.side_effect = lambda **kwargs: {
            "body": io.BytesIO(json.dumps({"content": [{"type": "text", "text": "Your own portfolio."}]}).encode())
        }
        self.s3.get_object.side_effect = self.read_fixture
        self.services = patch.multiple(
            chatbot, s3=self.s3, bedrock=self.bedrock, bedrock_agent_runtime=self.kb
        )
        self.services.start()
        self.addCleanup(self.services.stop)
        self.environment = patch.dict("os.environ", {"WEB_SEARCH_ENABLED": "false", "AI_PROVIDER": "bedrock"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    @staticmethod
    def read_fixture(Bucket, Key):
        if Key == chatbot.BOND_PRICE_KEY:
            data = [PRICE, PRICE]
        else:
            data = PORTFOLIOS[Key.split("/")[1]]
        return {"Body": io.BytesIO(json.dumps(data).encode())}

    @staticmethod
    def event(sub=SUBS[0], body=None, http_api=False):
        claims = {"sub": sub}
        authorizer = {"jwt": {"claims": claims}} if http_api else {"claims": claims}
        return {
            "httpMethod": "POST",
            "requestContext": {"authorizer": authorizer},
            "body": json.dumps(body or {"message": "What is my investment?"}),
        }

    def test_all_five_investors_load_their_own_portfolio(self):
        self.assertEqual(len(PORTFOLIOS), 5)
        for sub, portfolio in PORTFOLIOS.items():
            with self.subTest(sub=sub):
                self.s3.reset_mock()
                self.bedrock.reset_mock()
                result = chatbot.lambda_handler(self.event(sub), None)
                self.assertEqual(result["statusCode"], 200)
                self.assertEqual(
                    self.s3.get_object.call_args_list[0].kwargs["Key"],
                    f"portfolios/{sub}/portfolio.json",
                )
                request = json.loads(self.bedrock.invoke_model.call_args.kwargs["body"])
                prompt = request["messages"][0]["content"]
                self.assertIn(sub, prompt)
                self.assertIn(json.dumps(portfolio, ensure_ascii=False, indent=2), prompt)

    def test_three_hundred_thousand_portfolio_uses_its_own_values(self):
        sub = next(sub for sub, p in PORTFOLIOS.items()
                   if p["holdings"]["BOND"]["actualTradeAmount"] == 300000)
        analysis = chatbot.build_analysis_data(PORTFOLIOS[sub], PRICE, PRICE)
        self.assertEqual(analysis["actualTradeAmount"], 300000)
        self.assertAlmostEqual(analysis["dirtyMarketValueEstimate"], 303909)

    def test_http_api_jwt_authorizer_supported(self):
        result = chatbot.lambda_handler(self.event(http_api=True), None)
        self.assertEqual(result["statusCode"], 200)

    def test_unprefixed_portfolio_user_id_supported(self):
        portfolio = dict(PORTFOLIOS[SUBS[0]], userId=SUBS[0])
        with patch.object(chatbot, "read_json_from_s3", side_effect=[portfolio, [PRICE, PRICE]]):
            result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(result["statusCode"], 200)

    def test_body_user_id_cannot_select_another_investor(self):
        result = chatbot.lambda_handler(
            self.event(SUBS[0], {"message": "My portfolio?", "userId": SUBS[1]}), None
        )
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(
            self.s3.get_object.call_args_list[0].kwargs["Key"],
            f"portfolios/{SUBS[0]}/portfolio.json",
        )

    def test_public_research_gets_no_private_identifiers_or_amounts(self):
        portfolio = PORTFOLIOS[SUBS[0]]
        message = f"My account {SUBS[0]} email {portfolio['email']} invested $100,000. Latest bond news?"
        package = {"sources": [], "webSearch": {"status": "unavailable", "asOf": "2026-12-03T00:00:00Z"}}
        with patch.object(chatbot, "collect_web_research", return_value=package) as collect:
            result = chatbot.lambda_handler(self.event(SUBS[0], {"message": message}), None)
        self.assertEqual(result["statusCode"], 200)
        public_question = collect.call_args.args[0]
        for private in (SUBS[0], portfolio["email"], "100,000", "100000"):
            self.assertNotIn(private, public_question)
        response_body = json.loads(result["body"])
        self.assertEqual(response_body["webSearch"]["status"], "unavailable")
        prompt = json.loads(self.bedrock.invoke_model.call_args.kwargs["body"])["messages"][0]["content"]
        self.assertIn('"status": "unavailable"', prompt)
        self.assertIn("it does NOT mean no news exists", prompt)

    def test_final_answer_extracts_only_text_blocks(self):
        self.bedrock.invoke_model.side_effect = lambda **kwargs: {"body": io.BytesIO(json.dumps({
            "content": [{"type": "thinking", "thinking": "hidden reasoning"},
                        {"type": "text", "text": "First answer."},
                        {"type": "tool_use", "name": "not an answer"},
                        {"type": "text", "text": "Second sentence."}]
        }).encode())}
        result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(json.loads(result["body"])["answer"], "First answer.\nSecond sentence.")

    def test_unverified_headers_and_body_are_not_authentication(self):
        event = {
            "body": json.dumps({"message": "My portfolio?", "userId": SUBS[0]}),
            "headers": {"Authorization": "Bearer unverified-token"},
        }
        result = chatbot.lambda_handler(event, None)
        self.assertEqual(result["statusCode"], 401)
        self.s3.get_object.assert_not_called()
        self.bedrock.invoke_model.assert_not_called()

    def test_missing_or_invalid_sub_never_reads_s3(self):
        for sub in (None, "", "../another-investor", "us-east-1:" + SUBS[0], 123):
            with self.subTest(sub=sub):
                result = chatbot.lambda_handler(self.event(sub), None)
                self.assertEqual(result["statusCode"], 401)
        self.s3.get_object.assert_not_called()

    def test_mismatched_or_missing_owner_is_rejected_before_model_call(self):
        for portfolio in (PORTFOLIOS[SUBS[1]], {"holdings": {}}, []):
            with self.subTest(portfolio=portfolio):
                with patch.object(chatbot, "read_json_from_s3", return_value=portfolio):
                    result = chatbot.lambda_handler(self.event(SUBS[0]), None)
                self.assertEqual(result["statusCode"], 403)
        self.bedrock.invoke_model.assert_not_called()

    def test_missing_portfolio_returns_404(self):
        self.s3.get_object.side_effect = S3Error("NoSuchKey")
        result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(result["statusCode"], 404)
        self.bedrock.invoke_model.assert_not_called()

    def test_s3_failure_does_not_expose_internal_details(self):
        self.s3.get_object.side_effect = S3Error("AccessDenied")
        result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(result["statusCode"], 500)
        self.assertNotIn("private bucket ARN", result["body"])

    def test_options_does_not_require_auth_and_allows_authorization(self):
        for event in ({"httpMethod": "OPTIONS"}, {"requestContext": {"http": {"method": "OPTIONS"}}}):
            result = chatbot.lambda_handler(event, None)
            self.assertEqual(result["statusCode"], 204)
            self.assertIn("Authorization", result["headers"]["Access-Control-Allow-Headers"])
        self.s3.get_object.assert_not_called()

    def test_invalid_json_and_invalid_messages_return_400(self):
        for body in ("{", "null", "[]", '{"message": 42}', '{"message": " "}'):
            with self.subTest(body=body):
                event = self.event()
                event["body"] = body
                result = chatbot.lambda_handler(event, None)
                self.assertEqual(result["statusCode"], 400)
        self.s3.get_object.assert_not_called()

    def test_openai_route_keeps_personal_s3_and_kb_without_bedrock_inference(self):
        research = {"sources": [], "webSearch": {"status": "not_needed", "asOf": None}}
        for sub, portfolio in PORTFOLIOS.items():
            with self.subTest(sub=sub), patch.dict("os.environ", {"AI_PROVIDER": "openai"}), \
                    patch.object(chatbot, "collect_openai_research", return_value=research) as collect, \
                    patch.object(chatbot, "generate_answer", return_value="Your personal holdings.") as answer:
                self.s3.reset_mock()
                result = chatbot.lambda_handler(self.event(sub), None)
                self.assertEqual(result["statusCode"], 200)
                data = json.loads(result["body"])
                self.assertEqual(data["provider"], "openai")
                self.assertEqual(data["answer"], "Your personal holdings.")
                self.assertEqual(self.s3.get_object.call_args_list[0].kwargs["Key"],
                                 f"portfolios/{sub}/portfolio.json")
                self.assertIn(str(portfolio["holdings"]["BOND"]["actualTradeAmount"]), answer.call_args.args[0])
                self.assertNotIn(sub, collect.call_args.args[0])
        self.bedrock.invoke_model.assert_not_called()
        self.assertTrue(self.kb.retrieve.called)

    def test_openai_failure_does_not_expose_upstream_error_or_switch_providers(self):
        research = {"sources": [], "webSearch": {"status": "disabled", "asOf": None}}
        with patch.dict("os.environ", {"AI_PROVIDER": "openai"}), \
                patch.object(chatbot, "collect_openai_research", return_value=research), \
                patch.object(chatbot, "generate_answer", side_effect=chatbot.OpenAIProviderError("sensitive-key")):
            result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(result["statusCode"], 503)
        self.assertNotIn("sensitive-key", result["body"])
        self.bedrock.invoke_model.assert_not_called()

    def test_unknown_provider_is_a_configuration_error(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "unknown"}):
            result = chatbot.lambda_handler(self.event(), None)
        self.assertEqual(result["statusCode"], 503)
        self.s3.get_object.assert_not_called()

    def test_product_document_retrieval_targets_the_corrected_2029_instrument(self):
        chatbot.retrieve_from_knowledge_base("What is the coupon?")
        query = self.kb.retrieve.call_args.kwargs["retrievalQuery"]["text"]
        self.assertIn("FTLNHD 11.8 03/09/29", query)
        self.assertIn("XS3298830434", query)
        self.assertNotIn("XS3192214685", query)

    @staticmethod
    def pending_job():
        return {"pending": True, "jobToken": "signed-public-research-job", "retryAfter": 2,
                "webSearch": {"status": "running", "asOf": "2026-12-03T00:00:00Z"}}

    @staticmethod
    def completed_job():
        return {"pending": False, "research": {
            "sources": [{"id": "W1", "title": "Public sector news", "url": "https://example.com/news",
                         "publishedAt": None, "excerpt": "Reported property-sector facts."}],
            "webSearch": {"status": "ok", "asOf": "2026-12-03T00:00:00Z"},
        }}

    def test_async_start_returns_202_before_market_kb_and_private_answer(self):
        portfolio = PORTFOLIOS[SUBS[0]]
        message = f"{SUBS[0]} {portfolio['email']} 我投入十万，最新债券新闻？"
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                patch.object(chatbot, "start_research", return_value=self.pending_job()) as start, \
                patch.object(chatbot, "collect_openai_research") as synchronous, \
                patch.object(chatbot, "generate_answer") as answer:
            result = chatbot.lambda_handler(self.event(SUBS[0], {"message": message, "asyncResearch": True}), None)
        self.assertEqual(result["statusCode"], 202)
        self.assertEqual(json.loads(result["body"]), self.pending_job())
        self.assertNotIn("answer", json.loads(result["body"]))
        self.assertEqual(self.s3.get_object.call_count, 1)
        self.assertEqual(self.s3.get_object.call_args.kwargs["Key"], f"portfolios/{SUBS[0]}/portfolio.json")
        self.kb.retrieve.assert_not_called()
        self.bedrock.invoke_model.assert_not_called()
        answer.assert_not_called()
        synchronous.assert_not_called()
        public_question, owner, original_message = start.call_args.args
        self.assertEqual((owner, original_message), (SUBS[0], message))
        for private in (SUBS[0], portfolio["email"], "十万"):
            self.assertNotIn(private, public_question)

    def test_async_start_rejects_wrong_portfolio_before_launching_research(self):
        self.s3.get_object.return_value = {"Body": io.BytesIO(json.dumps(PORTFOLIOS[SUBS[1]]).encode())}
        self.s3.get_object.side_effect = None
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                patch.object(chatbot, "start_research") as start:
            result = chatbot.lambda_handler(self.event(SUBS[0], {"message": "News?", "asyncResearch": True}), None)
        self.assertEqual(result["statusCode"], 403)
        start.assert_not_called()

    def test_async_start_completed_immediately_continues_private_answer(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                patch.object(chatbot, "start_research", return_value=self.completed_job()), \
                patch.object(chatbot, "collect_openai_research") as synchronous, \
                patch.object(chatbot, "generate_answer", return_value="Supported news and personal figures.") as answer:
            result = chatbot.lambda_handler(self.event(body={"message": "News?", "asyncResearch": True}), None)
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(self.s3.get_object.call_count, 2)
        self.assertTrue(self.kb.retrieve.called)
        answer.assert_called_once()
        synchronous.assert_not_called()

    def test_queued_poll_returns_202_without_any_s3_kb_or_private_generation(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                patch.object(chatbot, "poll_research", return_value=self.pending_job()) as poll, \
                patch.object(chatbot, "start_research") as start, \
                patch.object(chatbot, "collect_openai_research") as synchronous, \
                patch.object(chatbot, "generate_answer") as answer:
            result = chatbot.lambda_handler(self.event(body={
                "action": "poll", "jobToken": "signed-job", "message": "Original question",
            }), None)
        self.assertEqual(result["statusCode"], 202)
        poll.assert_called_once_with("signed-job", SUBS[0], "Original question", context=None)
        self.s3.get_object.assert_not_called()
        self.kb.retrieve.assert_not_called()
        self.bedrock.invoke_model.assert_not_called()
        start.assert_not_called()
        synchronous.assert_not_called()
        answer.assert_not_called()

    def test_invalid_or_cross_user_poll_is_400_before_private_or_provider_calls(self):
        for reason in ("Cross-user token", "Message mismatch", "Expired job", "Invalid signature"):
            with self.subTest(reason=reason), \
                    patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                    patch.object(chatbot, "poll_research", side_effect=chatbot.InvalidResearchJob(reason)), \
                    patch.object(chatbot, "generate_answer") as answer:
                result = chatbot.lambda_handler(self.event(SUBS[1], {
                    "action": "poll", "jobToken": "forged-job", "message": "Original question",
                }), None)
                self.assertEqual(result["statusCode"], 400)
                self.assertNotIn(reason, result["body"])
                answer.assert_not_called()
        self.s3.get_object.assert_not_called()
        self.kb.retrieve.assert_not_called()
        self.bedrock.invoke_model.assert_not_called()

    def test_completed_poll_reloads_current_authenticated_portfolio_and_latest_prices(self):
        owner = next(sub for sub, portfolio in PORTFOLIOS.items()
                     if portfolio["holdings"]["BOND"]["actualTradeAmount"] == 300000)
        forged_owner = next(sub for sub in SUBS if sub != owner)
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                patch.object(chatbot, "poll_research", return_value=self.completed_job()) as poll, \
                patch.object(chatbot, "start_research") as start, \
                patch.object(chatbot, "collect_openai_research") as synchronous, \
                patch.object(chatbot, "generate_answer", return_value="Current private holdings and cited news.") as answer:
            result = chatbot.lambda_handler(self.event(owner, {
                "action": "poll", "jobToken": "signed-job", "message": "Property-sector news?",
                "userId": forged_owner, "portfolio": PORTFOLIOS[forged_owner],
            }), None)
        self.assertEqual(result["statusCode"], 200)
        poll.assert_called_once_with("signed-job", owner, "Property-sector news?", context=None)
        keys = [call.kwargs["Key"] for call in self.s3.get_object.call_args_list]
        self.assertEqual(keys, [f"portfolios/{owner}/portfolio.json", chatbot.BOND_PRICE_KEY])
        prompt = answer.call_args.args[0]
        self.assertIn('"actualTradeAmount": 300000', prompt)
        self.assertIn('"价格_中间价": "98.5"', prompt)
        self.assertIn("Missing Knowledge Base context does not prevent answering public issuer/group news", prompt)
        self.assertIn("summarize those as general sector background", prompt)
        self.assertEqual(json.loads(result["body"])["sources"], self.completed_job()["research"]["sources"])
        self.kb.retrieve.assert_called_once()
        start.assert_not_called()
        synchronous.assert_not_called()
        self.bedrock.invoke_model.assert_not_called()

    def test_old_openai_clients_keep_synchronous_research(self):
        research = self.completed_job()["research"]
        for body in ({"message": "News?"}, {"message": "News?", "asyncResearch": "true"}):
            with self.subTest(body=body), \
                    patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "true"}), \
                    patch.object(chatbot, "start_research") as start, \
                    patch.object(chatbot, "collect_openai_research", return_value=research) as synchronous, \
                    patch.object(chatbot, "generate_answer", return_value="Legacy answer."):
                result = chatbot.lambda_handler(self.event(body=body), None)
                self.assertEqual(result["statusCode"], 200)
                synchronous.assert_called_once()
                start.assert_not_called()

    def test_disabled_web_search_does_not_start_background_work(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "openai", "WEB_SEARCH_ENABLED": "false"}), \
                patch.object(chatbot, "start_research") as start, \
                patch.object(chatbot, "collect_openai_research", return_value=self.completed_job()["research"]), \
                patch.object(chatbot, "generate_answer", return_value="Private answer."):
            result = chatbot.lambda_handler(self.event(body={"message": "My holdings?", "asyncResearch": True}), None)
        self.assertEqual(result["statusCode"], 200)
        start.assert_not_called()

    def test_oversized_message_or_invalid_poll_shape_never_reads_s3(self):
        bodies = [{"message": "a" * 4001},
                  {"action": "poll", "jobToken": "signed-job"},
                  {"action": "poll", "jobToken": "x" * 8193, "message": "News?"},
                  {"action": "poll", "jobToken": 123, "message": "News?"}]
        with patch.dict("os.environ", {"AI_PROVIDER": "openai"}), \
                patch.object(chatbot, "poll_research") as poll:
            for body in bodies:
                with self.subTest(body_length=len(str(body))):
                    result = chatbot.lambda_handler(self.event(body=body), None)
                    self.assertEqual(result["statusCode"], 400)
        self.s3.get_object.assert_not_called()
        poll.assert_not_called()

    def test_optional_kb_skips_when_private_answer_time_is_low(self):
        context = Mock()
        context.get_remaining_time_in_millis.return_value = 15000
        self.assertEqual(chatbot.retrieve_from_knowledge_base("Contract details?", context=context), [])
        self.kb.retrieve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
