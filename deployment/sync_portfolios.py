"""Review, back up and conditionally upload exactly six private portfolio objects.

Uses the user's AWS CLI credentials. Never calls Lambda, an AI provider, or S3 sync.
Run plan, backup, apply and verify separately; reports never include portfolio data.
"""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
ACCOUNT = "153499898755"
REGION = "us-east-1"
BUCKET = "gold-rain-investment-portfolio-bucket"
USER_POOL = "us-east-1_7SLl7qkYW"
EXPECTED_COUNT = 6
CACHE_CONTROL = "no-store, max-age=0"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
INSTRUMENTS = {
    "XS3298830434": {"key": "bond_values_093027.json", "symbol": "FTLNHD 11.8 03/09/29",
        "issuer": "New Metro Global Limited", "couponRate": 11.8, "maturityDate": "2029-03-09",
        "names": ("FTLNHD 11.8 03/09/29", "新城发展 / Seazen Group 11.8% 2029年3月9日到期担保优先票据")},
    "XS3099012406": {"key": "bond_values_062628.json", "symbol": "FUTLAN 11.88 06/26/28",
        "issuer": "SEAZEN GROUP LTD", "couponRate": 11.88, "maturityDate": "2028-06-26",
        "names": ("FUTLAN 11.88 06/26/28", "FUTLAN 11.88 06/26/28 Corp")},
}


class SyncError(RuntimeError):
    pass


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_json(data):
    def invalid_constant(_):
        raise ValueError("Non-finite JSON number")
    return json.loads(data, parse_constant=invalid_constant)


def write_private(path, data, replace=False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not replace:
        with path.open("xb") as stream:
            os.chmod(path, 0o600)
            stream.write(data)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        os.chmod(temporary, 0o600)
        stream.write(data)
    os.replace(temporary, path)


def write_json(path, value, replace=False):
    write_private(path, (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(), replace)


@dataclass
class Snapshot:
    exists: bool
    body: bytes = b""
    etag: str | None = None
    metadata: dict = field(default_factory=dict)
    version_id: str | None = None

    def summary(self):
        return {"exists": self.exists, "etag": self.etag,
                "sha256": sha256(self.body) if self.exists else None,
                "versionId": self.version_id, "metadata": self.metadata}


class AWSCLI:
    def __init__(self, root=ROOT, profile=None):
        self.root, self.profile = root, profile

    def call(self, service, operation, *arguments, input_json=None, missing=False):
        command = ["aws", "--region", REGION, "--output", "json", "--no-cli-pager",
                   "--cli-connect-timeout", "5", "--cli-read-timeout", "30"]
        if self.profile:
            command.extend(["--profile", self.profile])
        command.extend([service, operation, *arguments])
        try:
            with ExitStack() as cleanup:
                if input_json is not None:
                    # AWS CLI v2 can fail to load /dev/stdin alongside a streaming
                    # --body argument. Use a private, short-lived parameter file.
                    scratch = self.root / 'build/portfolio-sync/.scratch'
                    scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
                    folder = cleanup.enter_context(tempfile.TemporaryDirectory(dir=scratch))
                    parameters = Path(folder) / 'parameters.json'
                    write_json(parameters, input_json)
                    command.extend(['--cli-input-json', 'file://' + str(parameters.resolve())])
                result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise SyncError("AWS CLI is unavailable or the operation timed out.") from None
        if result.returncode:
            match = re.search(r"An error occurred \(([A-Za-z0-9._-]+)\)", result.stderr)
            code = match.group(1) if match else (
                'CLIParameterError' if 'Error parsing parameter' in result.stderr else 'CLIError')
            if missing and code in ("NoSuchKey", "NotFound", "404"):
                return None
            # stderr can contain credentials, identifiers or request bodies: never echo it.
            raise SyncError(f"AWS {service} {operation} failed ({code}).")
        try:
            return json.loads(result.stdout) if result.stdout.strip() else {}
        except ValueError:
            raise SyncError("AWS CLI returned invalid JSON.") from None

    def preflight(self):
        if self.call("sts", "get-caller-identity").get("Account") != ACCOUNT:
            raise SyncError("The active AWS credentials belong to an unexpected account.")
        skeleton = self.call("s3api", "put-object", "--generate-cli-skeleton", "input")
        if not {"IfMatch", "IfNoneMatch"} <= skeleton.keys():
            raise SyncError("Update AWS CLI v2: conditional S3 writes are required.")
        result = self.call("s3api", "get-bucket-policy", "--bucket", BUCKET,
                           "--expected-bucket-owner", ACCOUNT)
        try:
            policy = json.loads(result["Policy"])
            statements = policy.get("Statement", [])
            if isinstance(statements, dict):
                statements = [statements]
            resource = f"arn:aws:s3:::{BUCKET}/portfolios/*"
            guarded = any(
                s.get("Effect") == "Deny" and s.get("Principal") in ("*", {"AWS": "*"})
                and any(a in ("*", "s3:*", "s3:GetObject", "s3:GetObject*")
                        for a in ([s.get("Action")] if isinstance(s.get("Action"), str) else s.get("Action", [])))
                and resource in ([s.get("Resource")] if isinstance(s.get("Resource"), str) else s.get("Resource", []))
                and str(s.get("Condition", {}).get("Null", {}).get("aws:PrincipalArn", "")).lower() == "true"
                and set(s.get("Condition", {})) == {"Null"}
                and set(s["Condition"]["Null"]) == {"aws:PrincipalArn"}
                for s in statements if isinstance(s, dict))
        except (KeyError, TypeError, ValueError):
            guarded = False
        if not guarded:
            raise SyncError("The existing anonymous-portfolio deny policy could not be confirmed; no policies were changed.")

    def validate_user(self, sub, email):
        result = self.call("cognito-idp", "list-users", "--user-pool-id", USER_POOL,
                           "--filter", f'sub = "{sub}"', "--limit", "2", "--no-paginate")
        users = result.get("Users", [])
        if len(users) != 1:
            raise SyncError(f"Cognito identity could not be uniquely confirmed for {sub}.")
        attributes = {a.get("Name"): a.get("Value") for a in users[0].get("Attributes", [])}
        if attributes.get("sub") != sub or str(attributes.get("email", "")).strip().casefold() != email.casefold():
            raise SyncError(f"Cognito identity/email mismatch for {sub}; no email values were printed.")

    def get(self, key):
        scratch = self.root / "build/portfolio-sync/.scratch"
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            destination = Path(directory) / "object"
            result = self.call("s3api", "get-object", "--bucket", BUCKET, "--key", key,
                               "--expected-bucket-owner", ACCOUNT, str(destination), missing=True)
            if result is None:
                return Snapshot(False)
            if not isinstance(result.get("ETag"), str) or not result["ETag"]:
                raise SyncError("S3 returned no ETag; refusing an unprotected write.")
            metadata = {k: result[k] for k in ("ContentType", "CacheControl", "Metadata", "ServerSideEncryption",
                        "SSEKMSKeyId", "BucketKeyEnabled", "ContentDisposition") if k in result}
            return Snapshot(True, destination.read_bytes(), result["ETag"], metadata, result.get("VersionId"))

    def put(self, key, staged_file, previous):
        parameters = {"Bucket": BUCKET, "Key": key, "ExpectedBucketOwner": ACCOUNT,
                      "ContentType": "application/json", "CacheControl": CACHE_CONTROL}
        if previous["exists"]:
            parameters["IfMatch"] = previous["etag"]
            for name in ("Metadata", "ServerSideEncryption", "SSEKMSKeyId", "BucketKeyEnabled", "ContentDisposition"):
                if name in previous["metadata"]:
                    parameters[name] = previous["metadata"][name]
        else:
            parameters["IfNoneMatch"] = "*"
        # No ACL, delete, list-prefix sync, static, transaction or market-data writes.
        return self.call("s3api", "put-object", "--body", str(staged_file), input_json=parameters)

    def head(self, key, etag):
        return self.call("s3api", "head-object", "--bucket", BUCKET, "--key", key,
                         "--if-match", etag, "--expected-bucket-owner", ACCOUNT)

    def anonymous_statuses(self, key):
        ca = self.root / "build/aws-deploy-py312-x86_64/botocore/cacert.pem"
        context = ssl.create_default_context(cafile=str(ca) if ca.is_file() else None)
        bases = [f"https://{BUCKET}.s3.{REGION}.amazonaws.com", "https://d2qvi8k4vgbf9r.cloudfront.net"]
        statuses = []
        for base in bases:
            request = urllib.request.Request(base + "/" + key, headers={"Cache-Control": "no-cache"})
            try:
                with urllib.request.urlopen(request, timeout=10, context=context) as response:
                    statuses.append(response.status)  # Never read a potentially exposed body.
            except urllib.error.HTTPError as error:
                statuses.append(error.code)
                error.close()
            except (OSError, urllib.error.URLError):
                raise SyncError("Anonymous privacy check could not be completed.") from None
        return statuses


class PortfolioSync:
    def __init__(self, root=ROOT, aws=None):
        self.root = Path(root).resolve()
        self.base = self.root / "build/portfolio-sync"
        self.aws = aws or AWSCLI(self.root)

    def records(self):
        directory = self.root / "goldrain-dev/portfolios"
        files = sorted(directory.glob("*/portfolio.json"))
        if len(files) != EXPECTED_COUNT:
            raise SyncError("Exactly six local portfolio.json files are required.")
        records = {}
        for path in files:
            sub = path.parent.name
            if not UUID.fullmatch(sub) or path.is_symlink() or path.parent.is_symlink():
                raise SyncError("Portfolio paths must use bare UUID directories without symlinks.")
            body = path.read_bytes()
            try:
                data = read_json(body)
                if not isinstance(data, dict) or data.get("userId") not in (sub, f"{REGION}:{sub}"):
                    raise ValueError()
                email = data.get("email")
                if not isinstance(email, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                    raise ValueError()
                holdings = data.get("holdings")
                if not isinstance(holdings, dict) or not holdings:
                    raise ValueError()
                for holding in holdings.values():
                    if not isinstance(holding, dict):
                        raise ValueError()
                    if "incomeAccounting" in holding:
                        from ai_chatbot_lambda.bond_returns import calculate_bond_returns
                        if calculate_bond_returns(holding)["status"] == "invalid":
                            raise ValueError("Invalid income accounting ledger")
                    for name in ("nominalPrincipal", "actualTradeAmount", "avgCost"):
                        value = holding.get(name)
                        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                            raise ValueError()
                    datetime.fromisoformat(holding["purchaseDate"].replace("Z", "+00:00"))
                if data.get("settings", {}).get("currency") != "USD":
                    raise ValueError()
            except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
                raise SyncError(f"Invalid local portfolio identity, email, USD holding values or date for {sub}.") from None
            records[sub] = {"body": body, "sha256": sha256(body), "email": email,
                            "key": f"portfolios/{sub}/portfolio.json"}
        return records

    def plan(self):
        records = self.records()
        self.aws.preflight()
        for sub, record in records.items():
            self.aws.validate_user(sub, record["email"])
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        run = self.base / stamp
        run.mkdir(parents=True, mode=0o700)
        entries = []
        for sub, record in records.items():
            entries.append({"sub": sub, "key": record["key"], "localSha256": record["sha256"],
                            "remote": self.aws.get(record["key"]).summary()})
        path = run / "plan.json"
        write_json(path, {"schema": 1, "createdAtUTC": stamp, "account": ACCOUNT, "region": REGION,
                          "bucket": BUCKET, "userPool": USER_POOL, "entries": entries})
        return path

    def load(self, path):
        path = Path(path).resolve()
        if path.name != "plan.json" or not path.is_relative_to(self.base.resolve()) or path.stat().st_size > 1000000:
            raise SyncError("Use the plan.json generated under this repository's ignored build/portfolio-sync directory.")
        plan = read_json(path.read_bytes())
        if not isinstance(plan, dict) or any(plan.get(k) != v for k, v in {"schema": 1, "account": ACCOUNT, "region": REGION,
                                           "bucket": BUCKET, "userPool": USER_POOL}.items()):
            raise SyncError("Plan target does not match this deployment.")
        records = self.records()
        entries = plan.get("entries")
        if (not isinstance(entries, list) or len(entries) != EXPECTED_COUNT
                or not all(isinstance(e, dict) for e in entries)
                or {e.get("sub") for e in entries} != set(records)):
            raise SyncError("Plan does not contain exactly the six current local portfolios.")
        for entry in entries:
            record = records[entry["sub"]]
            if entry.get("key") != record["key"] or entry.get("localSha256") != record["sha256"]:
                raise SyncError("Local portfolio files changed after planning. Generate a new plan.")
            remote = entry.get("remote")
            if not isinstance(remote, dict) or type(remote.get("exists")) is not bool:
                raise SyncError("Invalid remote snapshot in plan.")
            if remote["exists"] and (not isinstance(remote.get("etag"), str) or not remote["etag"]
                                       or not re.fullmatch(r"[0-9a-f]{64}", remote.get("sha256", ""))):
                raise SyncError("The plan lacks a usable remote hash/ETag.")
        return path, plan, records

    def backup(self, path):
        path, plan, _ = self.load(path)
        self.aws.preflight()
        for entry in plan["entries"]:
            current = self.aws.get(entry["key"])
            if current.summary() != entry["remote"]:
                raise SyncError("A remote object changed after planning. Generate a new plan before uploading.")
            folder = path.parent / "backups" / entry["sub"]
            file = folder / ("portfolio.json" if current.exists else "absent.json")
            content = current.body if current.exists else b'{"existed": false}\n'
            if file.exists():
                if file.read_bytes() != content:
                    raise SyncError("An existing backup does not match the planned snapshot.")
            else:
                write_private(file, content)
            metadata = folder / "snapshot.json"
            if metadata.exists():
                if read_json(metadata.read_bytes()) != entry["remote"]:
                    raise SyncError("Backup metadata does not match the plan.")
            else:
                write_json(metadata, entry["remote"])
        complete = path.parent / "backup-complete.json"
        value = {"planSha256": sha256(path.read_bytes()), "count": EXPECTED_COUNT}
        if complete.exists():
            if read_json(complete.read_bytes()) != value:
                raise SyncError("Backup completion marker does not match the plan.")
        else:
            write_json(complete, value)

    @staticmethod
    def desired(snapshot, record):
        return (snapshot.exists and sha256(snapshot.body) == record["sha256"]
                and snapshot.metadata.get("ContentType") == "application/json"
                and snapshot.metadata.get("CacheControl") == CACHE_CONTROL)

    def require_market_feeds(self, records):
        """Do not publish holdings until every required, distinct feed is usable."""
        normalize_symbol = lambda value: re.sub(r"[^A-Z0-9]", "", value.upper()).removesuffix("CORP")
        identity_fields = ("isin", "symbol", "issuer", "couponRate", "maturityDate", "name", "assetClass")
        required = {}
        for sub, record in records.items():
            holdings = read_json(record["body"])["holdings"]
            holding = holdings.get("BOND")
            if set(holdings) != {"BOND"} or not isinstance(holding, dict):
                raise SyncError(f"A single identified BOND holding is required for {sub}.")
            # Only the original metadata-free schema receives the legacy route.
            # An explicit empty/unknown identifier must never select that default.
            legacy = not any(field in holding for field in identity_fields)
            isin = "XS3298830434" if legacy else str(holding.get("isin", "")).strip().upper()
            instrument = INSTRUMENTS.get(isin)
            try:
                if instrument is None:
                    raise ValueError()
                if not legacy:
                    if "assetClass" in holding and holding["assetClass"] != "bond":
                        raise ValueError()
                    if "symbol" in holding and (not isinstance(holding["symbol"], str)
                            or normalize_symbol(holding["symbol"]) != normalize_symbol(instrument["symbol"])):
                        raise ValueError()
                    if "issuer" in holding and (not isinstance(holding["issuer"], str)
                            or holding["issuer"].strip().casefold() != instrument["issuer"].casefold()):
                        raise ValueError()
                    if "couponRate" in holding:
                        coupon = holding["couponRate"]
                        if isinstance(coupon, bool) or not math.isfinite(float(coupon)) or abs(float(coupon) - instrument["couponRate"]) > 0.000001:
                            raise ValueError()
                    if "maturityDate" in holding:
                        date = datetime.fromisoformat(holding["maturityDate"].replace("Z", "+00:00"))
                        if date.date().isoformat() != instrument["maturityDate"]:
                            raise ValueError()
                    if "name" in holding and (not isinstance(holding["name"], str)
                            or normalize_symbol(holding["name"]) not in {normalize_symbol(n) for n in instrument["names"]}):
                        raise ValueError()
            except (TypeError, ValueError, AttributeError, OverflowError):
                raise SyncError(f"Unknown or conflicting public bond identity for {sub}; no portfolios were uploaded.") from None
            required[isin] = instrument["key"]
        for isin, key in sorted(required.items()):
            snapshot = self.aws.get(key)
            if not snapshot.exists:
                raise SyncError(f"Required market history {key} is missing; no portfolios were uploaded.")
            try:
                history = read_json(snapshot.body)
                if not isinstance(history, list) or not history:
                    raise ValueError()
                usable = False
                for row in history:
                    if not isinstance(row, dict):
                        raise ValueError()
                    legacy_row = isin == "XS3298830434" and "isin" not in row
                    if not legacy_row and row.get("isin") != isin:
                        raise ValueError()
                    price = row.get("价格_中间价")
                    if isinstance(price, bool):
                        continue
                    try:
                        numeric_price = float(price)
                        date = row.get("timestamp")
                        if not isinstance(date, str):
                            continue
                        datetime.fromisoformat(date.replace("Z", "+00:00"))
                        usable = usable or math.isfinite(numeric_price) and numeric_price > 0
                    except (TypeError, ValueError, OverflowError):
                        continue
                if not usable:
                    raise ValueError()
            except (TypeError, ValueError, UnicodeError):
                raise SyncError(f"Required market history {key} is invalid, mixed or has no usable quote; no portfolios were uploaded.") from None

    def check_backups(self, path, plan):
        marker = path.parent / "backup-complete.json"
        if not marker.is_file() or read_json(marker.read_bytes()) != {"planSha256": sha256(path.read_bytes()), "count": EXPECTED_COUNT}:
            raise SyncError("Complete all six timestamped remote backups before applying.")
        for entry in plan["entries"]:
            folder = path.parent / "backups" / entry["sub"]
            file = folder / ("portfolio.json" if entry["remote"]["exists"] else "absent.json")
            if not file.is_file() or read_json((folder / "snapshot.json").read_bytes()) != entry["remote"]:
                raise SyncError("A required backup is missing or changed.")
            if entry["remote"]["exists"] and sha256(file.read_bytes()) != entry["remote"]["sha256"]:
                raise SyncError("A backup body changed. No upload was attempted.")
            if not entry["remote"]["exists"] and read_json(file.read_bytes()) != {"existed": False}:
                raise SyncError("An absent-object backup marker changed.")

    def apply(self, path):
        path, plan, records = self.load(path)
        self.check_backups(path, plan)
        self.aws.preflight()
        for sub, record in records.items():
            self.aws.validate_user(sub, record["email"])
        self.require_market_feeds(records)
        # Check all six before the first write; conditions also protect races after this check.
        current = {e["sub"]: self.aws.get(e["key"]) for e in plan["entries"]}
        for entry in plan["entries"]:
            snapshot = current[entry["sub"]]
            if snapshot.summary() != entry["remote"] and not self.desired(snapshot, records[entry["sub"]]):
                raise SyncError("A remote portfolio changed concurrently. No uploads were attempted.")
        completed = []
        for entry in plan["entries"]:
            record, snapshot = records[entry["sub"]], current[entry["sub"]]
            if not self.desired(snapshot, record):
                staged = path.parent / "staged" / entry["sub"] / "portfolio.json"
                if staged.exists():
                    if staged.read_bytes() != record["body"]:
                        raise SyncError("Staged upload differs from the reviewed plan.")
                else:
                    write_private(staged, record["body"])
                self.aws.put(entry["key"], staged, entry["remote"])
                if not self.desired(self.aws.get(entry["key"]), record):
                    raise SyncError("Post-upload hash/metadata verification failed; inspect the saved progress before retrying.")
            completed.append(entry["key"])
            write_json(path.parent / "apply-progress.json", {"completedKeys": completed, "count": len(completed)}, replace=True)
        return len(completed)

    def verify(self, path):
        _, plan, records = self.load(path)
        self.aws.preflight()
        for entry in plan["entries"]:
            snapshot = self.aws.get(entry["key"])
            if not self.desired(snapshot, records[entry["sub"]]):
                raise SyncError("An uploaded portfolio does not match its reviewed bytes or metadata.")
            head = self.aws.head(entry["key"], snapshot.etag)
            if head.get("ContentType") != "application/json" or head.get("CacheControl") != CACHE_CONTROL:
                raise SyncError("HEAD metadata verification failed.")
            if self.aws.anonymous_statuses(entry["key"]) != [403, 403]:
                raise SyncError("Anonymous S3/CloudFront access was not denied. No portfolio body was read anonymously.")
        return EXPECTED_COUNT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "backup", "apply", "verify"))
    parser.add_argument("--plan", type=Path, help="The timestamped plan.json from the plan step")
    parser.add_argument("--profile", help="Optional existing AWS CLI profile")
    args = parser.parse_args()
    if (args.mode == "plan") == (args.plan is not None):
        parser.error("Use --plan only with backup, apply or verify.")
    sync = PortfolioSync(aws=AWSCLI(profile=args.profile))
    try:
        if args.mode == "plan":
            path = sync.plan()
            print(f"Planned exactly six private portfolio objects. Plan: {path}")
            print("Next: backup --plan <the path above>; then apply; then verify.")
        elif args.mode == "backup":
            sync.backup(args.plan)
            print("All six remote objects or absence markers backed up under the timestamped plan directory.")
        elif args.mode == "apply":
            print(f"Verified {sync.apply(args.plan)} portfolio objects. Static assets, prices, transactions and IAM were not changed.")
        else:
            print(f"Verified {sync.verify(args.plan)} hashes and HEAD metadata; anonymous S3/CloudFront reads all returned 403.")
    except Exception as error:
        message = str(error) if isinstance(error, SyncError) else "Local state or request validation failed. No private data was printed."
        print("Stopped: " + message)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
