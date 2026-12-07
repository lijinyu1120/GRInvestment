"""Deployment inspection and local plans. Secrets are never written or printed."""

import json
import argparse
import re
from pathlib import Path
import subprocess
import ssl
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "build/aws-release"
BACKUPS = RELEASE / "backups"
REGION = "us-east-1"
BUCKET = "gold-rain-investment-portfolio-bucket"
FUNCTION = "goldrain-ai-assistant-phase1"
API = "ifbga3pebi"
POOL = "us-east-1:53f7a0f0-54ef-42f3-8f02-b9b7199924a6"
PROVIDER = "cognito-idp.us-east-1.amazonaws.com/us-east-1_7SLl7qkYW"
ROLE = "identity-pool"
DISTRIBUTION = "E8Z7SAFIVENBJ"
FRONTEND_RELEASE = ["login.html", "dashboard.html", "aws-config.js", "portfolio.js", "price-service.js"]
STATIC = ["index.html", *FRONTEND_RELEASE]  # Backup/public-asset list; index.html is not published.


def aws(service, operation, *arguments, optional=False, input_json=None):
    if input_json is not None:
        arguments = (*arguments, "--cli-input-json", "file:///dev/stdin")
    result = subprocess.run(
        ["aws", service, operation, "--region", REGION, "--output", "json", "--no-cli-pager",
         "--cli-connect-timeout", "5", "--cli-read-timeout", "40", *arguments],
        capture_output=True, text=True, timeout=90,
        input=json.dumps(input_json) if input_json is not None else None,
    )
    if result.returncode:
        if optional and any(code in result.stderr for code in (
            "ResourceNotFoundException", "NoSuchBucketPolicy", "NoSuchCORSConfiguration", "NoSuchKey", "NoSuchWebsiteConfiguration", "NoSuchPublicAccessBlockConfiguration"
        )):
            return None
        match = re.search(r"An error occurred \(([A-Za-z0-9._-]+)\)", result.stderr)
        code = match.group(1) if match else next((label for marker, label in (
            ("Unable to load paramfile", "InputPipeError"), ("Error parsing parameter", "ParameterParsingError"),
            ("Could not connect to the endpoint URL", "EndpointConnectionError"),
            ("SSL validation failed", "TLSValidationError"), ("Read timeout", "ReadTimeout"),
            ("Connection was closed", "ConnectionClosed"), ("Invalid JSON", "InvalidJSON"),
        ) if marker in result.stderr), "CLIError")
        raise RuntimeError(f"AWS operation failed: {service} {operation} ({code})")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def save(name, value):
    path = BACKUPS / name
    if not path.exists():
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def inspect():
    BACKUPS.mkdir(parents=True, exist_ok=True)
    identity = aws("sts", "get-caller-identity")
    if identity["Account"] != "153499898755":
        raise RuntimeError("Unexpected AWS account")
    function = aws("lambda", "get-function", "--function-name", FUNCTION)
    config = function["Configuration"]
    variables = config.get("Environment", {}).get("Variables", {})
    env_summary = {
        "keyPresent": bool(variables.get("OPENAI_API_KEY", "").strip()),
        "provider": variables.get("AI_PROVIDER"), "model": variables.get("OPENAI_MODEL"),
        "webSearch": variables.get("WEB_SEARCH_ENABLED"),
    }
    if not env_summary["keyPresent"] or env_summary["provider"] != "openai":
        raise RuntimeError("OpenAI key/provider have not been configured on Lambda")
    save("lambda-config.json", {key: value for key, value in config.items() if key != "Environment"})
    if not (BACKUPS / "lambda-original.zip").exists():
        ca_bundle = ROOT / "build/aws-deploy-py312-x86_64/botocore/cacert.pem"
        tls = ssl.create_default_context(cafile=str(ca_bundle))
        with urllib.request.urlopen(function["Code"]["Location"], timeout=30, context=tls) as response:
            (BACKUPS / "lambda-original.zip").write_bytes(response.read())

    save("api.json", aws("apigatewayv2", "get-api", "--api-id", API))
    save("api-routes.json", aws("apigatewayv2", "get-routes", "--api-id", API))
    save("api-authorizers.json", aws("apigatewayv2", "get-authorizers", "--api-id", API))
    save("api-stages.json", aws("apigatewayv2", "get-stages", "--api-id", API))
    save("api-integrations.json", aws("apigatewayv2", "get-integrations", "--api-id", API))
    save("identity-roles.json", aws("cognito-identity", "get-identity-pool-roles", "--identity-pool-id", POOL))
    save("identity-tags.json", aws("cognito-identity", "get-principal-tag-attribute-map", "--identity-pool-id", POOL,
                                   "--identity-provider-name", PROVIDER, optional=True))
    role = aws("iam", "get-role", "--role-name", ROLE)
    save("investor-role.json", role)
    attached = aws("iam", "list-attached-role-policies", "--role-name", ROLE)
    save("investor-attached-policies.json", attached)
    managed = {}
    for policy in attached.get("AttachedPolicies", []):
        arn = policy["PolicyArn"]
        info = aws("iam", "get-policy", "--policy-arn", arn)["Policy"]
        managed[arn] = aws("iam", "get-policy-version", "--policy-arn", arn, "--version-id", info["DefaultVersionId"])
    save("investor-managed-documents.json", managed)
    inline = {}
    for name in aws("iam", "list-role-policies", "--role-name", ROLE).get("PolicyNames", []):
        inline[name] = aws("iam", "get-role-policy", "--role-name", ROLE, "--policy-name", name)["PolicyDocument"]
    save("investor-inline-documents.json", inline)
    bucket_policy = aws("s3api", "get-bucket-policy", "--bucket", BUCKET)
    save("bucket-policy.json", json.loads(bucket_policy["Policy"]))
    save("bucket-cors.json", aws("s3api", "get-bucket-cors", "--bucket", BUCKET, optional=True))
    website = aws("s3api", "get-bucket-website", "--bucket", BUCKET, optional=True)
    save("bucket-website.json", website)
    save("bucket-public-block.json", aws("s3api", "get-public-access-block", "--bucket", BUCKET, optional=True))
    distribution = aws("cloudfront", "get-distribution-config", "--id", DISTRIBUTION)
    save("cloudfront-config.json", distribution)
    root_objects = aws("s3api", "list-objects-v2", "--bucket", BUCKET, "--delimiter", "/")
    save("bucket-root-objects.json", root_objects)
    for name in STATIC:
        destination = BACKUPS / "frontend" / name
        destination.parent.mkdir(exist_ok=True)
        if not destination.exists():
            aws("s3api", "get-object", "--bucket", BUCKET, "--key", name, str(destination), optional=True)
    # Only identifier/status summaries are retained, never user attributes or tokens.
    users = aws("cognito-idp", "list-users", "--user-pool-id", "us-east-1_7SLl7qkYW")
    known_subs = {a["Value"] for u in users.get("Users", []) for a in u.get("Attributes", []) if a["Name"] == "sub"}
    local_subs = {p.parent.name for p in (ROOT / "goldrain-dev/portfolios").glob("*/portfolio.json")}
    print(json.dumps({
        "environment": env_summary, "lambdaRuntime": config["Runtime"], "architecture": config["Architectures"],
        "rootDocument": website.get("IndexDocument") if website else None,
        "cloudfrontRoot": distribution["DistributionConfig"].get("DefaultRootObject"),
        "staticObjects": [o["Key"] for o in root_objects.get("Contents", [])],
        "portfolioSubsAllMatchCognito": local_subs.issubset(known_subs),
        "inlinePolicies": inline, "attachedPolicyDocuments": managed,
        "backupDirectory": str(BACKUPS),
    }, ensure_ascii=False, indent=2))


def prepare():
    plans = RELEASE / "plans"
    plans.mkdir(exist_ok=True)
    base = f"arn:aws:s3:::{BUCKET}/"
    public_keys = STATIC + ["bond_values_093027.json", "bond_values_062628.json", "bond_values_complete.json"]
    public_resources = [base + key for key in public_keys]
    own_resources = [base + "portfolios/${aws:PrincipalTag/portfolioSub}/" + key
                     for key in ("portfolio.json", "transactions.json")]
    investor_arn = "arn:aws:iam::153499898755:role/service-role/identity-pool"
    role_condition = {"ArnEquals": {"aws:PrincipalArn": investor_arn}}
    policy = {"Version": "2012-10-17", "Statement": [
        {"Sid": "PublicReadWebsiteAssetsOnly", "Effect": "Allow", "Principal": "*",
         "Action": "s3:GetObject", "Resource": public_resources},
        {"Sid": "DenyAnonymousPortfolioReads", "Effect": "Deny", "Principal": "*",
         "Action": "s3:GetObject*", "Resource": base + "portfolios/*",
         "Condition": {"Null": {"aws:PrincipalArn": "true"}}},
        {"Sid": "DenyInvestorReadingOtherObjects", "Effect": "Deny", "Principal": "*",
         "Action": "s3:GetObject*", "NotResource": own_resources + public_resources,
         "Condition": role_condition},
        {"Sid": "DenyInvestorWithoutPortfolioTag", "Effect": "Deny", "Principal": "*",
         "Action": "s3:GetObject*", "Resource": base + "portfolios/*",
         "Condition": {**role_condition, "Null": {"aws:PrincipalTag/portfolioSub": "true"}}},
        {"Sid": "DenyInvestorChangingHoldings", "Effect": "Deny", "Principal": "*",
         "Action": ["s3:PutObject*", "s3:DeleteObject*"], "Resource": base + "portfolios/*",
         "Condition": role_condition},
    ]}
    distribution = json.loads((BACKUPS / "cloudfront-config.json").read_text())["DistributionConfig"]
    origins = ["https://d2qvi8k4vgbf9r.cloudfront.net"]
    origins.extend("https://" + alias for alias in distribution.get("Aliases", {}).get("Items", []))
    documents = {
        "bucket-policy.json": policy,
        "s3-cors.json": {"CORSRules": [{"AllowedOrigins": origins, "AllowedMethods": ["GET", "HEAD"],
                                       "AllowedHeaders": ["*"], "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 300}]},
        "api-cors.json": {"AllowOrigins": origins, "AllowMethods": ["POST", "OPTIONS"],
                          "AllowHeaders": ["Content-Type", "Authorization"], "MaxAge": 300},
        "identity-tags.json": {"IdentityPoolId": POOL, "IdentityProviderName": PROVIDER,
                               "UseDefaults": False, "PrincipalTags": {"portfolioSub": "sub"}},
        "authorizer.json": {"ApiId": API, "Name": "goldrain-investor-jwt", "AuthorizerType": "JWT",
                            "IdentitySource": ["$request.header.Authorization"],
                            "JwtConfiguration": {"Issuer": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_7SLl7qkYW",
                                                 "Audience": ["1cicrektl5t4pacjdq2e2dq96s"]}},
        "investor-trust.json": json.loads((ROOT / "deployment/investor-role-trust-policy.json").read_text()),
        "investor-read.json": json.loads((ROOT / "deployment/investor-s3-read-policy.json").read_text()),
    }
    for name, document in documents.items():
        (plans / name).write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"plans": str(plans), "publicObjects": public_keys,
                      "investorPolicyToReplace": "StockPortfolioS3Access", "origins": origins,
                      "existingManagedPolicyRetained": "Cognito-authenticated-1755539831904"}, indent=2))


def apply_access():
    if not (BACKUPS / "lambda-original.zip").is_file():
        raise RuntimeError("Create deployment backups first")
    plans = RELEASE / "plans"
    aws("iam", "update-assume-role-policy", "--role-name", ROLE,
        "--policy-document", "file://" + str(plans / "investor-trust.json"))
    print("Updated Cognito role trust for principal tags", flush=True)
    aws("cognito-identity", "set-principal-tag-attribute-map", "--cli-input-json",
        "file://" + str(plans / "identity-tags.json"))
    print("Mapped immutable Cognito sub to portfolioSub", flush=True)
    aws("iam", "put-role-policy", "--role-name", ROLE, "--policy-name", "StockPortfolioS3Access",
        "--policy-document", "file://" + str(plans / "investor-read.json"))
    print("Replaced shared read/write permissions with own-portfolio read access", flush=True)
    aws("s3api", "put-bucket-policy", "--bucket", BUCKET,
        "--policy", "file://" + str(plans / "bucket-policy.json"))
    print("Restricted public bucket reads to website and market assets", flush=True)
    aws("s3api", "put-bucket-cors", "--bucket", BUCKET,
        "--cors-configuration", "file://" + str(plans / "s3-cors.json"))
    invalidation = aws("cloudfront", "create-invalidation", "--distribution-id", DISTRIBUTION,
                       "--paths", "/portfolios/*")
    (RELEASE / "privacy-invalidation.json").write_text(json.dumps(invalidation, indent=2) + "\n")
    print("Invalidated cached portfolio paths: " + invalidation["Invalidation"]["Id"], flush=True)


def apply_api():
    plans = RELEASE / "plans"
    authorizers = aws("apigatewayv2", "get-authorizers", "--api-id", API).get("Items", [])
    found = next((item for item in authorizers if item["Name"] == "goldrain-investor-jwt"), None)
    if found is None:
        found = aws("apigatewayv2", "create-authorizer", "--cli-input-json", "file://" + str(plans / "authorizer.json"))
    aws("apigatewayv2", "update-route", "--api-id", API, "--route-id", "ni6tn9k",
        "--authorization-type", "JWT", "--authorizer-id", found["AuthorizerId"])
    aws("apigatewayv2", "update-api", "--api-id", API,
        "--cors-configuration", "file://" + str(plans / "api-cors.json"))
    (RELEASE / "authorizer-id.txt").write_text(found["AuthorizerId"] + "\n")
    print("Attached Cognito JWT authorization and configured authenticated-request CORS", flush=True)


def deploy_lambda():
    import hashlib
    manifest = json.loads((ROOT / "build/deployment-manifest.json").read_text())
    archive = ROOT / "build" / manifest["archive"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != manifest["archiveSha256"]:
        raise RuntimeError("Deployment ZIP hash changed")
    for name, expected in manifest["sourceSha256"].items():
        if hashlib.sha256((ROOT / "ai_chatbot_lambda" / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError("Rebuild ZIP after source changes")
    current = aws("lambda", "get-function-configuration", "--function-name", FUNCTION)
    variables = current.get("Environment", {}).get("Variables", {})
    if not variables.get("OPENAI_API_KEY") or variables.get("AI_PROVIDER") != "openai":
        raise RuntimeError("OpenAI server configuration is missing")
    artifact_key = "deployments/chatbot/" + manifest["archiveSha256"] + ".zip"
    aws("s3api", "put-object", "--bucket", BUCKET, "--key", artifact_key, "--body", str(archive),
        "--server-side-encryption", "AES256", "--content-type", "application/zip")
    print("Staged encrypted deployment artifact in private S3 path", flush=True)
    result = aws("lambda", "update-function-code", "--function-name", FUNCTION,
                 "--s3-bucket", BUCKET, "--s3-key", artifact_key, "--revision-id", current["RevisionId"], "--publish")
    state = {key: result.get(key) for key in ("Version", "CodeSha256", "LastUpdateStatus", "RevisionId")}
    (RELEASE / "lambda-deployed.json").write_text(json.dumps(state, indent=2) + "\n")
    print("Uploaded Lambda code; published version " + str(result.get("Version")), flush=True)
    aws("lambda", "wait", "function-updated-v2", "--function-name", FUNCTION)
    print("Lambda code update completed", flush=True)


def deploy_frontend():
    files = FRONTEND_RELEASE
    for name in files:
        source = ROOT / "goldrain-dev" / name
        content_type = "text/html; charset=utf-8" if name.endswith(".html") else "application/javascript; charset=utf-8"
        aws("s3api", "put-object", "--bucket", BUCKET, "--key", name, "--body", str(source),
            "--content-type", content_type, "--cache-control", "no-cache, max-age=0, must-revalidate")
        print("Published frontend: " + name, flush=True)
    invalidation = aws("cloudfront", "create-invalidation", "--distribution-id", DISTRIBUTION, "--paths", "/*")
    (RELEASE / "frontend-invalidation.json").write_text(json.dumps(invalidation, indent=2) + "\n")
    print("Website cache invalidation: " + invalidation["Invalidation"]["Id"], flush=True)


def enable_search():
    # The AWS SDK sends secrets directly in memory; no CLI args, pipes or files contain them.
    import sys
    sys.path.insert(0, str(ROOT / "build/aws-deploy-py312-x86_64"))
    import boto3
    from botocore.config import Config
    client = boto3.client("lambda", region_name=REGION,
                          config=Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 1}))
    current = client.get_function_configuration(FunctionName=FUNCTION)
    variables = current.get("Environment", {}).get("Variables", {}).copy()
    if not variables.get("OPENAI_API_KEY"):
        raise RuntimeError("OpenAI server key is missing")
    variables["WEB_SEARCH_ENABLED"] = "true"
    client.update_function_configuration(FunctionName=FUNCTION, RevisionId=current["RevisionId"],
                                         Environment={"Variables": variables})
    print("Enabled public web research; existing server credentials preserved", flush=True)
    aws("lambda", "wait", "function-updated-v2", "--function-name", FUNCTION)
    version = aws("lambda", "publish-version", "--function-name", FUNCTION,
                  "--description", "OpenAI answers with enabled public web research")
    (RELEASE / "lambda-search-enabled.json").write_text(json.dumps({
        "Version": version["Version"], "CodeSha256": version["CodeSha256"],
        "webSearchEnabled": True,
    }, indent=2) + "\n")
    print("Published web-enabled Lambda configuration: version " + version["Version"], flush=True)


def configure_async():
    import secrets
    import sys
    sys.path.insert(0, str(ROOT / "build/aws-deploy-py312-x86_64"))
    import boto3
    from botocore.config import Config
    client = boto3.client("lambda", region_name=REGION,
                          config=Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 1}))
    current = client.get_function_configuration(FunctionName=FUNCTION)
    variables = current.get("Environment", {}).get("Variables", {}).copy()
    if not variables.get("OPENAI_API_KEY"):
        raise RuntimeError("OpenAI server key is missing")
    if not variables.get("CHATBOT_JOB_SIGNING_KEY"):
        variables["CHATBOT_JOB_SIGNING_KEY"] = secrets.token_urlsafe(48)
    variables["WEB_SEARCH_ENABLED"] = "true"
    metadata = {
        "symbol": "FTLNHD 11.8 03/09/29", "issuer": "New Metro Global Limited",
        "isin": "XS3298830434", "name": "新城发展 / Seazen Group 11.8% 2029年3月9日到期担保优先票据",
    }
    variables["BOND_PUBLIC_METADATA_JSON"] = json.dumps(metadata, ensure_ascii=False)
    client.update_function_configuration(FunctionName=FUNCTION, RevisionId=current["RevisionId"],
                                         Environment={"Variables": variables})
    aws("lambda", "wait", "function-updated-v2", "--function-name", FUNCTION)
    print(json.dumps({"webSearchEnabled": True, "jobSigningKeyConfigured": True,
                      "bond": metadata, "secretsPrintedOrSaved": False}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("inspect", "prepare", "apply-access", "apply-api", "deploy-lambda", "deploy-frontend", "enable-search", "configure-async"), nargs="?", default="inspect")
    args = parser.parse_args()
    try:
        {"inspect": inspect, "prepare": prepare, "apply-access": apply_access,
         "apply-api": apply_api, "deploy-lambda": deploy_lambda, "deploy-frontend": deploy_frontend,
         "enable-search": enable_search, "configure-async": configure_async}[args.mode]()
    except Exception as error:
        # Do not print exception objects that might contain presigned URLs or environment values.
        detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        print(f"Deployment step stopped: {detail}; check the last completed step before retrying.")
        raise SystemExit(1)
