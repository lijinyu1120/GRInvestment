"""Offline checks for six-object, backup-first conditional portfolio uploads."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "deployment/sync_portfolios.py"
SPEC = importlib.util.spec_from_file_location("portfolio_sync", SCRIPT)
sync = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sync
SPEC.loader.exec_module(sync)


def remote(body, cache="old-cache"):
    return sync.Snapshot(True, body, '"' + hashlib.md5(body).hexdigest() + '"',
                         {"ContentType": "application/json", "CacheControl": cache,
                          "ServerSideEncryption": "AES256"})


class FakeAWS:
    def __init__(self, records):
        self.users = {sub: record["email"] for sub, record in records.items()}
        self.objects = {record["key"]: remote(b'{"old": true}')
                        for record in list(records.values())[:-1]}
        for isin, instrument in sync.INSTRUMENTS.items():
            self.objects[instrument["key"]] = remote(json.dumps([{
                "isin": isin, "timestamp": "2026-12-04 08:00:00", "价格_中间价": "94.50"
            }]).encode())
        self.puts, self.events = [], []
        self.reads = []
        self.anonymous = [403, 403]
        self.before_put = None

    def preflight(self):
        self.events.append("preflight")

    def validate_user(self, sub, email):
        self.events.append("cognito")
        if self.users.get(sub) != email:
            raise sync.SyncError("Cognito identity/email mismatch")

    def get(self, key):
        self.events.append("get")
        self.reads.append(key)
        return copy.deepcopy(self.objects.get(key, sync.Snapshot(False)))

    def put(self, key, staged_file, previous):
        self.events.append("put")
        if self.before_put:
            self.before_put(key)
        current = self.get(key)
        if current.exists != previous["exists"] or current.etag != previous["etag"]:
            raise sync.SyncError("PreconditionFailed")
        self.puts.append(key)
        self.objects[key] = remote(staged_file.read_bytes(), sync.CACHE_CONTROL)

    def head(self, key, etag):
        self.events.append("head")
        value = self.get(key)
        if value.etag != etag:
            raise sync.SyncError("PreconditionFailed")
        return value.metadata

    def anonymous_statuses(self, key):
        self.events.append("anonymous")
        return self.anonymous


class PortfolioSyncTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        for index in range(1, 7):
            sub = f"{index:08x}-0000-4000-8000-000000000000"
            path = self.root / "goldrain-dev/portfolios" / sub / "portfolio.json"
            path.parent.mkdir(parents=True)
            data = {"userId": sub if index == 6 else "us-east-1:" + sub,
                    "email": f"example{index}@example.com", "settings": {"currency": "USD"},
                    "holdings": {"BOND": {"nominalPrincipal": 105 + index,
                        "actualTradeAmount": 100 + index, "avgCost": 99,
                        "purchaseDate": "2026-12-01T00:00:00Z"}}}
            if index == 6:
                data["holdings"]["BOND"].update({
                    "isin": "XS3099012406", "symbol": "FUTLAN 11.88 06/26/28 Corp",
                    "issuer": "SEAZEN GROUP LTD", "couponRate": 11.88, "maturityDate": "2028-06-26",
                })
            path.write_text(json.dumps(data))
        self.runner = sync.PortfolioSync(self.root)
        self.aws = FakeAWS(self.runner.records())
        self.runner.aws = self.aws

    def prepared(self, backup=True):
        path = self.runner.plan()
        if backup:
            self.runner.backup(path)
        return path

    def test_plan_is_six_exact_keys_and_never_uploads_or_records_email(self):
        path = self.prepared(False)
        plan = json.loads(path.read_text())
        self.assertEqual(len(plan["entries"]), 6)
        self.assertTrue(all(e["key"] == f'portfolios/{e["sub"]}/portfolio.json' for e in plan["entries"]))
        self.assertEqual(self.aws.puts, [])
        self.assertEqual(self.aws.events.count("cognito"), 6)
        self.assertNotIn("@example.com", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(path.is_relative_to(self.root / "build/portfolio-sync"))

    def test_backup_keeps_original_bytes_and_explicit_absence_before_apply(self):
        path = self.prepared()
        entries = json.loads(path.read_text())["entries"]
        for entry in entries:
            folder = path.parent / "backups" / entry["sub"]
            if entry["remote"]["exists"]:
                self.assertEqual((folder / "portfolio.json").read_bytes(), b'{"old": true}')
            else:
                self.assertEqual(json.loads((folder / "absent.json").read_text()), {"existed": False})
        self.assertTrue((path.parent / "backup-complete.json").exists())
        self.assertEqual(self.aws.puts, [])

    def test_uploads_only_six_portfolio_objects_then_verifies_without_ai(self):
        path = self.prepared()
        market_before = {v["key"]: self.aws.objects[v["key"]].body for v in sync.INSTRUMENTS.values()}
        self.assertEqual(self.runner.apply(path), 6)
        self.assertEqual(len(self.aws.puts), 6)
        self.assertTrue(all(key.startswith("portfolios/") and key.endswith("/portfolio.json") for key in self.aws.puts))
        self.assertEqual(self.runner.verify(path), 6)
        self.assertEqual(self.aws.events.count("head"), 6)
        self.assertEqual(self.aws.events.count("anonymous"), 6)
        self.assertTrue(all(self.aws.objects[k].metadata["CacheControl"] == sync.CACHE_CONTROL for k in self.aws.puts))
        for key, body in market_before.items():
            self.assertIn(key, self.aws.reads)
            self.assertEqual(self.aws.objects[key].body, body)

    def test_apply_is_idempotent_without_rewriting_completed_objects(self):
        path = self.prepared()
        self.runner.apply(path)
        self.runner.apply(path)
        self.assertEqual(len(self.aws.puts), 6)

    def test_missing_or_tampered_backup_blocks_all_writes(self):
        path = self.prepared(False)
        with self.assertRaises(sync.SyncError):
            self.runner.apply(path)
        self.runner.backup(path)
        backup = next((path.parent / "backups").glob("*/portfolio.json"))
        backup.write_bytes(b"changed")
        with self.assertRaises(sync.SyncError):
            self.runner.apply(path)
        self.assertEqual(self.aws.puts, [])

    def test_local_changes_and_cognito_email_mismatch_block_uploads(self):
        path = self.prepared()
        first = next(iter(self.runner.records()))
        self.aws.users[first] = "someoneelse@example.com"
        with self.assertRaises(sync.SyncError):
            self.runner.apply(path)
        self.aws.users[first] = f"example1@example.com"
        local = self.root / "goldrain-dev/portfolios" / first / "portfolio.json"
        local.write_bytes(local.read_bytes() + b" ")
        with self.assertRaises(sync.SyncError):
            self.runner.apply(path)
        self.assertEqual(self.aws.puts, [])

    def test_remote_change_is_detected_before_first_upload(self):
        path = self.prepared()
        key = next(iter(self.aws.objects))
        self.aws.objects[key] = remote(b'{"concurrent": true}')
        with self.assertRaises(sync.SyncError):
            self.runner.apply(path)
        self.assertEqual(self.aws.puts, [])

    def test_conditional_write_also_catches_change_after_preflight(self):
        path = self.prepared()
        self.aws.before_put = lambda key: self.aws.objects.__setitem__(key, remote(b"concurrent change"))
        with self.assertRaisesRegex(sync.SyncError, "PreconditionFailed"):
            self.runner.apply(path)
        self.assertEqual(self.aws.puts, [])

    def test_count_owner_and_nonfinite_or_boolean_values_are_rejected_locally(self):
        path = next((self.root / "goldrain-dev/portfolios").glob("*/portfolio.json"))
        original = json.loads(path.read_text())
        for field, value in (("userId", "wrong-owner"), ("actualTradeAmount", True),
                             ("actualTradeAmount", float("nan")), ("actualTradeAmount", -1)):
            data = copy.deepcopy(original)
            if field == "userId":
                data[field] = value
            else:
                data["holdings"]["BOND"][field] = value
            path.write_text(json.dumps(data))
            with self.assertRaises(sync.SyncError):
                self.runner.records()
        path.unlink()
        with self.assertRaises(sync.SyncError):
            self.runner.records()
        self.assertEqual(self.aws.events, [])

    def test_exposure_or_wrong_remote_content_fails_verification(self):
        path = self.prepared()
        self.runner.apply(path)
        self.aws.anonymous = [403, 200]
        with self.assertRaisesRegex(sync.SyncError, "Anonymous"):
            self.runner.verify(path)
        self.aws.anonymous = [403, 403]
        self.aws.objects[next(iter(self.aws.objects))] = remote(b"wrong", sync.CACHE_CONTROL)
        with self.assertRaises(sync.SyncError):
            self.runner.verify(path)

    def test_missing_2028_history_prevents_all_six_portfolio_writes(self):
        self.aws.objects.pop("bond_values_062628.json")
        path = self.prepared()  # Planning and backups must work before the feed exists.
        with self.assertRaisesRegex(sync.SyncError, "missing"):
            self.runner.apply(path)
        self.assertEqual(self.aws.puts, [])

    def test_any_wrong_history_tag_rejects_the_entire_feed_before_writing(self):
        for isin, instrument in sync.INSTRUMENTS.items():
            key = instrument["key"]
            original = self.aws.objects[key]
            history = json.loads(original.body)
            history.append({"isin": "WRONG-INSTRUMENT", "timestamp": "2026-12-04 09:00:00", "价格_中间价": "90"})
            self.aws.objects[key] = remote(json.dumps(history).encode())
            path = self.prepared()
            with self.subTest(isin=isin), self.assertRaisesRegex(sync.SyncError, "invalid, mixed"):
                self.runner.apply(path)
            self.assertEqual(self.aws.puts, [])
            self.aws.objects[key] = original

    def test_legacy_2029_rows_are_allowed_but_untagged_2028_rows_are_not(self):
        legacy = [{"timestamp": "2026-12-04 08:00:00", "价格_中间价": "90"}]
        self.aws.objects["bond_values_093027.json"] = remote(json.dumps(legacy).encode())
        self.runner.apply(self.prepared())
        self.assertEqual(len(self.aws.puts), 6)
        self.aws.puts.clear()
        self.aws.objects["bond_values_062628.json"] = remote(json.dumps(legacy).encode())
        with self.assertRaisesRegex(sync.SyncError, "invalid, mixed"):
            self.runner.apply(self.prepared())
        self.assertEqual(self.aws.puts, [])

    def test_nonpositive_nonfinite_or_undated_quotes_do_not_open_the_upload_gate(self):
        for price, date in (("0", "2026-12-04"), ("-1", "2026-12-04"), ("NaN", "2026-12-04"),
                            ("Infinity", "2026-12-04"), ("94", "not-a-date"), (True, "2026-12-04")):
            history = [{"isin": "XS3099012406", "timestamp": date, "价格_中间价": price}]
            self.aws.objects["bond_values_062628.json"] = remote(json.dumps(history).encode())
            with self.subTest(price=price, date=date), self.assertRaises(sync.SyncError):
                self.runner.apply(self.prepared())
            self.assertEqual(self.aws.puts, [])

    def test_explicit_empty_unknown_or_conflicting_holding_identity_never_defaults_to_2029(self):
        path = sorted((self.root / "goldrain-dev/portfolios").glob("*/portfolio.json"))[-1]
        original = json.loads(path.read_text())
        for fields in ({"isin": None}, {"isin": ""}, {"isin": "UNKNOWN"},
                       {"symbol": "FTLNHD 11.8 03/09/29"}, {"issuer": "New Metro Global Limited"},
                       {"couponRate": 1}, {"maturityDate": "2029-03-09"}):
            data = copy.deepcopy(original)
            data["holdings"]["BOND"].update(fields)
            path.write_text(json.dumps(data))
            with self.subTest(fields=fields), self.assertRaisesRegex(sync.SyncError, "Unknown or conflicting"):
                self.runner.apply(self.prepared())
            self.assertEqual(self.aws.puts, [])


class AWSCLIContractTests(unittest.TestCase):
    def test_json_parameters_use_a_private_file_instead_of_stdin(self):
        parameters = {'Bucket': 'example', 'Key': 'synthetic.json', 'IfMatch': '"synthetic-etag"'}
        paths = []
        with tempfile.TemporaryDirectory() as directory:
            client = sync.AWSCLI(Path(directory))
            def execute(command, **options):
                uri = command[command.index('--cli-input-json') + 1]
                self.assertTrue(uri.startswith('file://'))
                self.assertNotIn('/dev/stdin', uri)
                path = Path(uri[len('file://'):])
                paths.append(path)
                self.assertEqual(json.loads(path.read_text()), parameters)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertNotIn('input', options)
                self.assertIn('--body', command)
                return types.SimpleNamespace(returncode=0, stdout='{}', stderr='')
            with patch.object(sync.subprocess, 'run', side_effect=execute):
                self.assertEqual(client.call('s3api', 'put-object', '--body', 'synthetic.json', input_json=parameters), {})
            self.assertEqual(len(paths), 1)
            self.assertFalse(paths[0].exists())
            self.assertFalse(paths[0].parent.exists())

    def test_parameter_file_is_cleaned_on_cli_failure_and_timeout(self):
        for failure in ('cli', 'timeout'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                paths = []
                def execute(command, **options):
                    uri = command[command.index('--cli-input-json') + 1]
                    path = Path(uri[len('file://'):])
                    paths.append(path)
                    self.assertTrue(path.is_file())
                    if failure == 'timeout':
                        raise sync.subprocess.TimeoutExpired(command, 60, stderr='PRIVATE_TEST_DATA')
                    return types.SimpleNamespace(returncode=252, stdout='',
                        stderr="Error parsing parameter 'cli-input-json': Invalid JSON received. PRIVATE_TEST_DATA")
                with patch.object(sync.subprocess, 'run', side_effect=execute):
                    with self.assertRaises(sync.SyncError) as caught:
                        sync.AWSCLI(Path(directory)).call('s3api', 'put-object', input_json={'Key': 'synthetic.json'})
                self.assertNotIn('PRIVATE_TEST_DATA', str(caught.exception))
                self.assertFalse(paths[0].exists())
                self.assertFalse(paths[0].parent.exists())

    def test_put_uses_conditions_no_acl_and_exact_content_metadata(self):
        client = sync.AWSCLI()
        client.call = Mock(return_value={})
        old = remote(b"old").summary()
        for previous in (old, sync.Snapshot(False).summary()):
            client.put("portfolios/test/portfolio.json", Path("staged.json"), previous)
            call = client.call.call_args
            self.assertEqual(call.args[:2], ("s3api", "put-object"))
            parameters = call.kwargs["input_json"]
            self.assertNotIn("ACL", parameters)
            self.assertEqual(parameters["ExpectedBucketOwner"], sync.ACCOUNT)
            self.assertEqual(parameters["ContentType"], "application/json")
            self.assertEqual(parameters["CacheControl"], sync.CACHE_CONTROL)
            if previous["exists"]:
                self.assertEqual(parameters["IfMatch"], previous["etag"])
                self.assertNotIn("IfNoneMatch", parameters)
            else:
                self.assertEqual(parameters["IfNoneMatch"], "*")
                self.assertNotIn("IfMatch", parameters)

    def test_wrong_account_and_missing_privacy_guard_fail_closed(self):
        client = sync.AWSCLI()
        client.call = Mock(return_value={"Account": "wrong"})
        with self.assertRaises(sync.SyncError):
            client.preflight()
        client.call.assert_called_once()
        client.call = Mock(side_effect=[{"Account": sync.ACCOUNT}, {"IfMatch": "", "IfNoneMatch": ""},
                                        {"Policy": '{"Statement": []}'}])
        with self.assertRaises(sync.SyncError):
            client.preflight()

    def test_cli_error_does_not_print_upstream_private_output(self):
        result = types.SimpleNamespace(returncode=1, stdout="", stderr="An error occurred (AccessDenied): PRIVATE_TEST_DATA")
        with patch.object(sync.subprocess, "run", return_value=result):
            with self.assertRaises(sync.SyncError) as caught:
                sync.AWSCLI().call("s3api", "get-object")
        self.assertIn("AccessDenied", str(caught.exception))
        self.assertNotIn("PRIVATE_TEST_DATA", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
