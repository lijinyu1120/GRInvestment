"""Verify OpenAI using fixed public bond questions, never investor holdings."""

import argparse
import json
import os
from pathlib import Path
import re
import ssl
import sys
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build/aws-deploy-py312-x86_64"))
sys.path.insert(0, str(ROOT / "ai_chatbot_lambda"))
import boto3
from botocore.config import Config
from openai_provider import generate_answer
from async_research import start_research, poll_research
from web_research import public_bond_metadata


def main(args):
    aws_client = boto3.client("lambda", region_name="us-east-1",
                             config=Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1}))
    config = aws_client.get_function_configuration(FunctionName="goldrain-ai-assistant-phase1")
    variables = config.get("Environment", {}).get("Variables", {})
    key = variables.get("OPENAI_API_KEY", "")
    assert key and variables.get("WEB_SEARCH_ENABLED") == "true"
    assert len(variables.get("CHATBOT_JOB_SIGNING_KEY", "")) >= 32
    os.environ["OPENAI_MODEL"] = variables.get("OPENAI_MODEL", "gpt-6.1-terra")
    os.environ["WEB_SEARCH_ENABLED"] = "true"
    os.environ["CHATBOT_JOB_SIGNING_KEY"] = variables["CHATBOT_JOB_SIGNING_KEY"]
    metadata = public_bond_metadata({"isin": args.isin})
    assert metadata.get("isin") == args.isin
    tls = ssl.create_default_context(cafile=str(ROOT / "build/aws-deploy-py312-x86_64/botocore/cacert.pem"))

    class PublicResponses:
        durations = []

        def create(self, **payload):
            timeout = payload.pop("timeout", 15)
            req = urllib.request.Request("https://api.openai.com/v1/responses", method="POST",
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                data=json.dumps(payload).encode())
            try:
                started = time.monotonic()
                with urllib.request.urlopen(req, timeout=timeout, context=tls) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as error:
                try:
                    detail = json.loads(error.read()).get("error", {})
                    code = str(detail.get("code") or detail.get("type") or "request_failed")
                    code = code if re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", code) else "request_failed"
                except Exception:
                    code = "request_failed"
                print(json.dumps({"publicOpenAIProbeHTTP": error.code, "errorCode": code}), flush=True)
                raise RuntimeError("OpenAI public probe failed") from None
            finally:
                self.durations.append(time.monotonic() - started)

        def retrieve(self, response_id, include=None, timeout=6):
            assert re.fullmatch(r"resp_[A-Za-z0-9_-]{1,192}", response_id)
            query = urlencode([("include[]", value) for value in include or []])
            req = urllib.request.Request("https://api.openai.com/v1/responses/" + response_id + "?" + query,
                headers={"Authorization": "Bearer " + key})
            started = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=tls) as response:
                    return json.loads(response.read())
            finally:
                self.durations.append(time.monotonic() - started)

    client = SimpleNamespace(responses=PublicResponses())
    if not args.research_only:
        started = time.monotonic()
        answer = generate_answer("Reply exactly DEPLOYMENT_OK.", "This is a public deployment connectivity test.", client=client)
        assert "DEPLOYMENT_OK" in answer
        print(json.dumps({"openaiConnectivity": "passed", "model": os.environ["OPENAI_MODEL"],
                          "elapsedSeconds": round(time.monotonic() - started, 2), "investorDataSent": False}), flush=True)
    started = time.monotonic()
    if args.scenario == "redemption":
        question = "给我这只债券的具体信息，尤其是这是含权债券，可以在2027年提前赎回，想了解提前赎回的相关信息"
    else:
        question = "请联网查询久期财经与公开互联网，概括这只债券发行人最近的公开新闻，提供来源。"
    # Synthetic, nonexistent account identifier is used only to exercise token binding.
    # It is not sent to OpenAI and no portfolio is loaded or generated here.
    synthetic_sub = "00000000-0000-0000-0000-000000000000"
    job = start_research(question, synthetic_sub, question, client=client, metadata=metadata)
    polls = 0
    while job["pending"] and time.monotonic() - started < 175:
        time.sleep(2)
        job = poll_research(job["jobToken"], synthetic_sub, question, client=client)
        polls += 1
    if job["pending"]:
        raise RuntimeError("Public background probe exceeded its overall deadline")
    research = job["research"]
    result = {"webSearchEnabled": True, "status": research["webSearch"]["status"],
              "sourceCount": len(research["sources"]), "elapsedSeconds": round(time.monotonic() - started, 2),
              "investorDataSent": False, "background": True, "pollCount": polls,
              "maxRequestSeconds": round(max(client.responses.durations), 2),
              "bond": metadata["symbol"], "isin": args.isin, "scenario": args.scenario,
              "sources": [{k: s[k] for k in ("id", "title", "url", "publishedAt")}
                                                     for s in research["sources"]]}
    destination = ROOT / "build/aws-release/openai-public-checks.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if result["status"] not in ("ok", "partial") or not result["sourceCount"]:
        raise RuntimeError("Public web research did not produce cited sources")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isin", choices=("XS3298830434", "XS3099012406"), default="XS3298830434")
    parser.add_argument("--scenario", choices=("news", "redemption"), default="news")
    parser.add_argument("--research-only", action="store_true", help="Skip the separate model connectivity request.")
    args = parser.parse_args()
    try:
        main(args)
    except Exception as error:
        print("Public OpenAI verification stopped: " + type(error).__name__, flush=True)
        raise SystemExit(1)
