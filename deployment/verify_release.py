"""Scoped post-deployment checks. Never print credentials or response bodies."""

from concurrent.futures import ThreadPoolExecutor
import argparse
import json
from pathlib import Path
import ssl
import sys
import time
import urllib.error
import urllib.request

from aws_release import API, BUCKET, DISTRIBUTION, FUNCTION, REGION, RELEASE, ROOT, aws

TLS = ssl.create_default_context(cafile=str(ROOT / "build/aws-deploy-py312-x86_64/botocore/cacert.pem"))


def request(url, method="GET", headers=None, payload=None):
    req = urllib.request.Request(url, data=payload, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15, context=TLS) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def invoke_probe(label, sub=None, question=None, verify_amounts=True):
    event = {"httpMethod": "POST", "body": json.dumps({
        "message": question or "State only the actual investment amount and nominal principal in USD for my portfolio."
    })}
    if sub:
        event["requestContext"] = {"authorizer": {"jwt": {"claims": {"sub": sub}}}}
    payload_path = RELEASE / f"probe-{label}-request.json"
    output_path = RELEASE / f"probe-{label}-response.json"
    payload_path.write_text(json.dumps(event))
    started = time.monotonic()
    metadata = aws("lambda", "invoke", "--function-name", FUNCTION,
                   "--cli-binary-format", "raw-in-base64-out", "--payload", "file://" + str(payload_path), str(output_path))
    response = json.loads(output_path.read_text())
    if metadata.get("FunctionError"):
        print(json.dumps({"probe": label, "lambdaFunctionError": True, "errorType": response.get("errorType")}))
        raise RuntimeError("Lambda runtime failed; inspect private probe output")
    body = json.loads(response.get("body", "{}"))
    result = {"probe": label, "httpStatus": response.get("statusCode"), "provider": body.get("provider"),
              "webSearch": body.get("webSearch", {}).get("status"),
              "elapsedSeconds": round(time.monotonic() - started, 2), "sourceCount": len(body.get("sources", []))}
    if sub and verify_amounts and response.get("statusCode") == 200:
        portfolio = json.loads((ROOT / "goldrain-dev/portfolios" / sub / "portfolio.json").read_text())
        holding = portfolio["holdings"]["BOND"]
        normalized = body.get("answer", "").replace(",", "")
        result["personalAmountsVerified"] = all(str(holding[field]) in normalized
                                               for field in ("actualTradeAmount", "nominalPrincipal"))
    print(json.dumps(result), flush=True)
    if response.get("statusCode") != (200 if sub else 401):
        raise RuntimeError("Lambda smoke check failed")
    if sub and (body.get("provider") != "openai" or verify_amounts and not result.get("personalAmountsVerified")):
        raise RuntimeError("Personal portfolio answer did not match")
    return result


def lambda_checks(sub):
    results = [invoke_probe("unauthenticated"), invoke_probe("selected-investor", sub)]
    (RELEASE / "lambda-smoke-results.json").write_text(json.dumps(results, indent=2) + "\n")


def news_checks(sub):
    result = invoke_probe("news", sub,
        "请联网查询久期财经及公开互联网，概括 FTLNHD 11.8 03/09/29 发行人最近的新闻，标明报道日期并引用来源。", False)
    (RELEASE / "news-smoke-results.json").write_text(json.dumps(result, indent=2) + "\n")
    if result["webSearch"] != "ok" or not result["sourceCount"]:
        raise RuntimeError("Public web research did not produce usable sources")


def public_checks():
    domain = "https://d2qvi8k4vgbf9r.cloudfront.net"
    endpoint = f"https://{API}.execute-api.{REGION}.amazonaws.com/chat"
    code, headers, _ = request(endpoint, "POST", {"Content-Type": "application/json"}, b'{"message":"test"}')
    assert code == 401, f"Unauthenticated API status: {code}"
    code, headers, _ = request(endpoint, "OPTIONS", {
        "Origin": domain, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    lower = {k.lower(): v.lower() for k, v in headers.items()}
    assert code in (200, 204)
    assert "authorization" in lower.get("access-control-allow-headers", "")
    assert lower.get("access-control-allow-origin") == domain
    print("HTTP API: unauthenticated 401; authenticated CORS preflight passed", flush=True)
    paths = ["portfolios/" + p.parent.name + "/portfolio.json" for p in
             (ROOT / "goldrain-dev/portfolios").glob("*/portfolio.json")]
    bases = [f"https://{BUCKET}.s3.{REGION}.amazonaws.com",
             f"http://{BUCKET}.s3-website-{REGION}.amazonaws.com", domain]
    urls = [base + "/" + key for base in bases for key in paths]
    with ThreadPoolExecutor(max_workers=5) as pool:
        statuses = list(pool.map(lambda url: request(url)[0], urls))
    assert all(status == 403 for status in statuses), f"Anonymous portfolio statuses: {statuses}"
    print("All portfolios: anonymous reads denied via S3 REST, S3 website, and CloudFront", flush=True)
    for name in ("login.html", "dashboard.html", "aws-config.js", "portfolio.js", "price-service.js"):
        code, _, body = request(domain + "/" + name)
        assert code == 200, f"Static asset unavailable: {name} ({code})"
        assert body == (ROOT / "goldrain-dev" / name).read_bytes(), f"Cached frontend differs: {name}"
    for key, isin in (("bond_values_093027.json", "XS3298830434"),
                      ("bond_values_062628.json", "XS3099012406")):
        code, _, body = request(domain + "/" + key)
        assert code == 200, f"Bond feed unavailable: {key} ({code})"
        records = json.loads(body)
        assert isinstance(records, list) and records, f"Empty bond feed: {key}"
        assert all(isinstance(row, dict) and (row.get("isin") == isin
            or isin == "XS3298830434" and "isin" not in row) for row in records), f"Wrong instrument in feed: {key}"
    print("Published HTML/JS match local release; both instrument-specific price feeds are available", flush=True)
    (RELEASE / "public-checks.json").write_text(json.dumps({
        "apiUnauthenticatedStatus": 401, "corsPreflightPassed": True,
        "anonymousPrivateObjectChecks": len(statuses), "allDenied": True,
        "frontendMatchesRelease": True, "sharedMarketDataAvailable": True,
    }, indent=2) + "\n")


def role_checks():
    arn = "arn:aws:iam::153499898755:role/service-role/identity-pool"
    subs = sorted(p.parent.name for p in (ROOT / "goldrain-dev/portfolios").glob("*/portfolio.json"))
    resources = [f"arn:aws:s3:::{BUCKET}/portfolios/{sub}/portfolio.json" for sub in subs]
    count = 0
    for sub in subs:
        context = json.dumps([{"ContextKeyName": "aws:PrincipalTag/portfolioSub", "ContextKeyValues": [sub], "ContextKeyType": "string"}])
        response = aws("iam", "simulate-principal-policy", "--policy-source-arn", arn,
                       "--action-names", "s3:GetObject", "--resource-arns", *resources, "--context-entries", context)
        for result in response["EvaluationResults"]:
            details = result.get("ResourceSpecificResults") or [result]
            assert len(details) == len(resources), "Missing per-object simulation results"
            for detail in details:
                own = detail["EvalResourceName"] == f"arn:aws:s3:::{BUCKET}/portfolios/{sub}/portfolio.json"
                decision = detail.get("EvalResourceDecision", detail.get("EvalDecision"))
                assert (decision == "allowed") == own
                count += 1
    response = aws("iam", "simulate-principal-policy", "--policy-source-arn", arn,
                   "--action-names", "s3:PutObject", "s3:DeleteObject", "--resource-arns", resources[0],
                   "--context-entries", json.dumps([{"ContextKeyName": "aws:PrincipalTag/portfolioSub", "ContextKeyValues": [subs[0]], "ContextKeyType": "string"}]))
    assert all(r["EvalDecision"] != "allowed" for r in response["EvaluationResults"])
    print(f"IAM simulation: {count} own/other-account checks passed; investor writes denied", flush=True)
    (RELEASE / "iam-simulation.json").write_text(json.dumps({"ownOtherChecksPassed": count, "writesDenied": True,
        "note": "IAM simulation; actual Cognito login remains a separate browser check"}, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("public", "roles", "lambda", "news"))
    parser.add_argument("--sub", help="Explicitly authorized investor's Cognito sub (real-data tests only)")
    args = parser.parse_args()
    if args.mode in ("lambda", "news"):
        known = {p.parent.name for p in (ROOT / "goldrain-dev/portfolios").glob("*/portfolio.json")}
        if args.sub not in known:
            parser.error("Real-data checks require --sub for an explicitly authorized investor")
    try:
        if args.mode in ("lambda", "news"):
            {"lambda": lambda_checks, "news": news_checks}[args.mode](args.sub)
        else:
            {"public": public_checks, "roles": role_checks}[args.mode]()
    except Exception as error:
        print("Deployment verification stopped: " + type(error).__name__, flush=True)
        raise SystemExit(1)
