"""Verify OpenAI using only a fixed test phrase and public bond news, never holdings."""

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


def main():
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
    os.environ["BOND_PUBLIC_METADATA_JSON"] = variables["BOND_PUBLIC_METADATA_JSON"]
    assert json.loads(variables["BOND_PUBLIC_METADATA_JSON"])["isin"] == "XS3298830434"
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
    started = time.monotonic()
    answer = generate_answer("Reply exactly DEPLOYMENT_OK.", "This is a public deployment connectivity test.", client=client)
    assert "DEPLOYMENT_OK" in answer
    print(json.dumps({"openaiConnectivity": "passed", "model": os.environ["OPENAI_MODEL"],
                      "elapsedSeconds": round(time.monotonic() - started, 2), "investorDataSent": False}), flush=True)
    started = time.monotonic()
    question = "请联网查询久期财经与公开互联网，概括 FTLNHD 11.8 03/09/29（New Metro Global Limited，新城发展）发行人最近的公开新闻，提供来源。"
    # Synthetic, nonexistent account identifier is used only to exercise token binding.
    # It is not sent to OpenAI and no portfolio is loaded or generated here.
    synthetic_sub = "00000000-0000-0000-0000-000000000000"
    job = start_research(question, synthetic_sub, question, client=client)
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
              "bond": "FTLNHD 11.8 03/09/29", "isin": "XS3298830434",
              "sources": [{k: s[k] for k in ("id", "title", "url", "publishedAt")}
                                                     for s in research["sources"]]}
    (ROOT / "build/aws-release/openai-public-checks.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if result["status"] != "ok" or not result["sourceCount"]:
        raise RuntimeError("Public web research did not produce cited sources")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("Public OpenAI verification stopped: " + type(error).__name__, flush=True)
        raise SystemExit(1)
