"""Offline ECS/EventBridge deployment checks; all cloud and blob reads are mocked."""

from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deployment import deploy_scraper as deploy


OLD = f"arn:aws:ecs:{deploy.REGION}:{deploy.ACCOUNT}:task-definition/{deploy.FAMILY}:3"
NEW = OLD.rsplit(":", 1)[0] + ":4"
TASK = f"arn:aws:ecs:{deploy.REGION}:{deploy.ACCOUNT}:task/{deploy.CLUSTER}/abc123"
DIGEST = "sha256:" + "a" * 64
CHILD_DIGEST = "sha256:" + "b" * 64
CONFIG_DIGEST = "sha256:" + "c" * 64
SECRET = "private-environment-value-never-print"
INPUT_SECRET = "private-event-input-never-print"


def task_definition(arn):
    return {"taskDefinition": {
        "taskDefinitionArn": arn, "family": deploy.FAMILY, "status": "ACTIVE", "revision": int(arn.rsplit(":", 1)[1]),
        "cpu": "256", "memory": "512", "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
        "taskRoleArn": f"arn:aws:iam::{deploy.ACCOUNT}:role/ecsTaskRole",
        "executionRoleArn": f"arn:aws:iam::{deploy.ACCOUNT}:role/ECS-Task-Execution-Role",
        "registeredBy": "private-source-response-must-not-be-cloned",
        "containerDefinitions": [{"name": deploy.CONTAINER, "image": deploy.REGISTRY + ":latest", "essential": True,
            "environment": [{"name": name, "value": SECRET} for name in
                            ("SITE_PHONE", "SITE_PASSWORD", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")],
            "secrets": [{"name": "OTHER_SECRET", "valueFrom": "arn:aws:ssm:us-east-1:153499898755:parameter/secret"}],
            "logConfiguration": {"logDriver": "awslogs", "options": {"awslogs-group": "/ecs/scraper"}}}],
    }, "tags": [{"key": "app", "value": "scraper"}]}


def target():
    return {"Id": deploy.TARGET_ID, "Arn": f"arn:aws:ecs:{deploy.REGION}:{deploy.ACCOUNT}:cluster/{deploy.CLUSTER}",
            "RoleArn": f"arn:aws:iam::{deploy.ACCOUNT}:role/ecsEventsRole",
            "EcsParameters": {"TaskDefinitionArn": OLD, "TaskCount": 1, "LaunchType": "FARGATE", "PlatformVersion": "LATEST",
                "NetworkConfiguration": {"awsvpcConfiguration": {
                    "Subnets": ["subnet-current"], "SecurityGroups": ["sg-current"], "AssignPublicIp": "ENABLED"}}},
            "Input": json.dumps({"containerOverrides": [{"name": deploy.CONTAINER,
                      "environment": [{"name": "SITE_PASSWORD", "value": INPUT_SECRET}]}]}),
            "RetryPolicy": {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 2},
            "DeadLetterConfig": {"Arn": "arn:aws:sqs:us-east-1:153499898755:existing-dlq"}}


class ScraperDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.clients = {name: Mock() for name in ("sts", "ecs", "ecr", "events", "s3")}
        self.clients["sts"].get_caller_identity.return_value = {
            "Account": deploy.ACCOUNT, "Arn": f"arn:aws:iam::{deploy.ACCOUNT}:user/operator"}
        self.target = target()
        self.other_target = {"Id": "other-target", "Arn": "arn:aws:sqs:us-east-1:153499898755:other"}
        self.clients["events"].list_targets_by_rule.return_value = {"Targets": [self.other_target, self.target]}
        self.clients["events"].describe_rule.return_value = {"ScheduleExpression": "cron(0 6 * * ? *)"}
        self.clients["events"].put_targets.return_value = {"FailedEntryCount": 0}
        self.clients["ecs"].describe_task_definition.side_effect = lambda taskDefinition, **kwargs: task_definition(taskDefinition)
        self.clients["ecs"].register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": NEW}}
        self.clients["ecs"].run_task.return_value = {"tasks": [{"taskArn": TASK}]}
        self.clients["ecs"].describe_tasks.return_value = {"tasks": [{
            "taskArn": TASK, "taskDefinitionArn": NEW, "lastStatus": "STOPPED", "desiredStatus": "STOPPED", "stopCode": "EssentialContainerExited",
            "stoppedReason": INPUT_SECRET, "containers": [{"name": deploy.CONTAINER, "lastStatus": "STOPPED",
                                                          "exitCode": 0, "reason": SECRET}]}]}
        fields = ("family", "cpu", "memory", "networkMode", "requiresCompatibilities", "taskRoleArn",
                  "executionRoleArn", "containerDefinitions", "runtimePlatform", "tags")
        register_shape = SimpleNamespace(members={name: None for name in fields})
        override_shape = SimpleNamespace(members={name: None for name in ("containerOverrides", "cpu", "memory", "taskRoleArn")})
        run_shape = SimpleNamespace(members={"overrides": override_shape})
        operation_model = Mock(side_effect=lambda name: SimpleNamespace(
            input_shape=register_shape if name == "RegisterTaskDefinition" else run_shape))
        self.clients["ecs"].meta = SimpleNamespace(service_model=SimpleNamespace(operation_model=operation_model))
        self.clients["ecr"].describe_images.return_value = {"imageDetails": [{"imageDigest": DIGEST}]}
        self.clients["ecr"].batch_get_image.side_effect = self.image_manifest
        self.reader = Mock(return_value={"architecture": "amd64", "os": "linux"})
        self.service = deploy.ScraperDeployment(self.clients, image_inspector=self.reader)
        self.clients["s3"].get_object.side_effect = self.feed
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manifest = Path(directory.name) / "activation.json"

    @staticmethod
    def image_manifest(**kwargs):
        digest = kwargs["imageIds"][0]["imageDigest"]
        return {"images": [{"imageId": {"imageDigest": digest}, "imageManifest": json.dumps({
            "schemaVersion": 2, "config": {"digest": CONFIG_DIGEST}})}]}

    @staticmethod
    def feed(Bucket, Key):
        isin = next(isin for isin, key in deploy.FEEDS.items() if key == Key)
        record = {"isin": isin, "timestamp": "2026-12-04T12:00:00Z", "价格_中间价": "97.25"}
        return {"Body": io.BytesIO(json.dumps([record]).encode()), "Metadata": {"isin": isin}}

    def test_every_operation_stops_at_wrong_account_before_other_aws_calls(self):
        self.clients["sts"].get_caller_identity.return_value = {"Account": "000000000000"}
        for operation in (self.service.inspect, lambda: self.service.register(deploy.REGISTRY + ":release-1"),
                          lambda: self.service.run_once(NEW), lambda: self.service.status(TASK),
                          lambda: self.service.activate(NEW, self.manifest, TASK), lambda: self.service.rollback(self.manifest)):
            with self.assertRaises(deploy.DeploymentError):
                operation()
        for name in ("ecs", "ecr", "events", "s3"):
            self.assertEqual(self.clients[name].method_calls, [])
        self.assertFalse(self.manifest.exists())

    def test_inspect_prints_identity_configuration_names_and_no_secret_values(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = deploy.main(["inspect"], clients=self.clients)
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("actorArn", text)
        self.assertIn("AWS_SECRET_ACCESS_KEY", text)
        self.assertIn("cron(0 6 * * ? *)", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(INPUT_SECRET, text)
        self.clients["ecs"].register_task_definition.assert_not_called()
        self.clients["events"].put_targets.assert_not_called()

    def test_register_preserves_sensitive_config_in_memory_and_pins_the_image_digest(self):
        original = task_definition(OLD)
        self.clients["ecs"].describe_task_definition.return_value = original
        self.clients["ecs"].describe_task_definition.side_effect = None
        before = deepcopy(original)
        result = self.service.register(deploy.REGISTRY + ":release-1")
        request = self.clients["ecs"].register_task_definition.call_args.kwargs
        expected = {key: value for key, value in original["taskDefinition"].items() if key in {
            "family", "cpu", "memory", "networkMode", "requiresCompatibilities", "taskRoleArn",
            "executionRoleArn", "containerDefinitions", "runtimePlatform"}}
        expected = deepcopy(expected)
        expected["tags"] = original["tags"]
        expected["containerDefinitions"][0]["image"] = deploy.REGISTRY + "@" + DIGEST
        self.assertEqual(request, expected)
        self.assertEqual(original, before)
        self.assertNotIn("registeredBy", request)
        self.assertNotIn("taskDefinitionArn", request)
        self.assertEqual(result["taskDefinitionArn"], NEW)
        self.assertNotIn(SECRET, json.dumps(result))
        self.reader.assert_called_once_with(deploy.REGISTRY + "@" + DIGEST)
        self.clients["ecr"].get_download_url_for_layer.assert_not_called()
        self.clients["events"].put_targets.assert_not_called()

    def test_multiarch_index_selects_and_pins_only_the_linux_amd64_child(self):
        def manifest(**kwargs):
            digest = kwargs["imageIds"][0]["imageDigest"]
            if digest == DIGEST:
                content = {"manifests": [{"digest": CHILD_DIGEST, "platform": {"architecture": "amd64", "os": "linux"}},
                    {"digest": "sha256:" + "d" * 64, "platform": {"architecture": "arm64", "os": "linux"}}]}
                return {"images": [{"imageId": {"imageDigest": digest}, "imageManifest": json.dumps(content)}]}
            return self.image_manifest(**kwargs)
        self.clients["ecr"].batch_get_image.side_effect = manifest
        result = self.service.register(deploy.REGISTRY + ":release-1")
        self.assertEqual(result["image"], deploy.REGISTRY + "@" + CHILD_DIGEST)
        self.reader.assert_called_once_with(deploy.REGISTRY + "@" + CHILD_DIGEST)

    def test_register_omits_empty_or_aws_owned_tags_and_preserves_business_tags(self):
        for tags, expected in (([], None), ([{'key': 'aws:managed', 'value': 'owned'}], None),
                               ([{'key': 'aws:managed', 'value': 'owned'}, {'key': 'app', 'value': 'scraper'}],
                                [{'key': 'app', 'value': 'scraper'}])):
            with self.subTest(tags=tags):
                original = task_definition(OLD)
                original['tags'] = tags
                self.clients['ecs'].describe_task_definition.side_effect = None
                self.clients['ecs'].describe_task_definition.return_value = original
                self.service.register(deploy.REGISTRY + ':release-1')
                request = self.clients['ecs'].register_task_definition.call_args.kwargs
                if expected is None:
                    self.assertNotIn('tags', request)
                else:
                    self.assertEqual(request['tags'], expected)
                self.assertEqual(original['tags'], tags)

    def test_aws_failure_output_contains_only_safe_operation_code_and_request_id(self):
        class Failure(Exception):
            operation_name = 'RegisterTaskDefinition'
            response = {'Error': {'Code': 'ClientException', 'Message': 'Tags can not be empty. ' + SECRET},
                        'ResponseMetadata': {'RequestId': 'a31b1fa5-075c-4d40-ba11-6d394dc5c27d'}}
        self.clients['ecs'].register_task_definition.side_effect = Failure(SECRET)
        output = io.StringIO()
        with redirect_stdout(output), patch.object(deploy, '_inspect_image_config', self.reader):
            code = deploy.main(['register', '--image', deploy.REGISTRY + ':release-1'], clients=self.clients)
        self.assertEqual(code, 2)
        self.assertIn('RegisterTaskDefinition', output.getvalue())
        self.assertIn('ClientException', output.getvalue())
        self.assertIn('ECS rejected an empty tag list.', output.getvalue())
        self.assertIn('a31b1fa5-075c-4d40-ba11-6d394dc5c27d', output.getvalue())
        self.assertNotIn(SECRET, output.getvalue())
        self.assertNotIn(INPUT_SECRET, output.getvalue())

    def test_wrong_repository_latest_missing_digest_or_arm_image_never_register(self):
        for image in ("public.example.com/other:tag", deploy.REGISTRY + ":latest"):
            with self.assertRaises(deploy.DeploymentError):
                self.service.register(image)
        self.clients["ecr"].describe_images.return_value = {"imageDetails": []}
        with self.assertRaises(deploy.DeploymentError):
            self.service.register(deploy.REGISTRY + ":release-1")
        self.clients["ecr"].describe_images.return_value = {"imageDetails": [{"imageDigest": DIGEST}]}
        self.reader.return_value = {"architecture": "arm64", "os": "linux"}
        with self.assertRaises(deploy.DeploymentError):
            self.service.register(deploy.REGISTRY + ":release-1")
        self.clients["ecs"].register_task_definition.assert_not_called()

    def test_run_once_preserves_current_network_and_private_overrides_without_changing_schedule(self):
        before = deepcopy(self.target)
        result = self.service.run_once(NEW)
        request = self.clients["ecs"].run_task.call_args.kwargs
        self.assertEqual(request["networkConfiguration"], {"awsvpcConfiguration": {
            "subnets": ["subnet-current"], "securityGroups": ["sg-current"], "assignPublicIp": "ENABLED"}})
        self.assertEqual(request["overrides"], json.loads(self.target["Input"]))
        self.assertEqual(request["launchType"], "FARGATE")
        self.assertEqual(request["platformVersion"], "LATEST")
        self.assertEqual(self.target, before)
        self.assertEqual(result["taskArns"], [TASK])
        self.assertFalse(result["scheduleChanged"])
        self.assertNotIn(INPUT_SECRET, json.dumps(result))
        self.clients["events"].put_targets.assert_not_called()

    def test_unsupported_input_or_missing_network_fails_before_running(self):
        self.target["Input"] = json.dumps({"arbitraryField": INPUT_SECRET})
        with self.assertRaises(deploy.DeploymentError):
            self.service.run_once(NEW)
        del self.target["EcsParameters"]["NetworkConfiguration"]
        with self.assertRaises(deploy.DeploymentError):
            self.service.run_once(NEW)
        self.clients["ecs"].run_task.assert_not_called()

    def test_status_only_returns_safe_status_and_exit_fields(self):
        result = self.service.status(TASK)
        text = json.dumps(result)
        self.assertEqual(result["containers"][0]["exitCode"], 0)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(INPUT_SECRET, text)
        self.assertNotIn("reason", text)

    def test_activate_updates_only_the_target_task_arn_and_writes_a_safe_manifest(self):
        before = deepcopy(self.target)
        self.service.activate(NEW, self.manifest, TASK)
        expected = deepcopy(before)
        expected["EcsParameters"]["TaskDefinitionArn"] = NEW
        self.clients["events"].put_targets.assert_called_once_with(Rule=deploy.RULE, Targets=[expected])
        self.clients["events"].put_rule.assert_not_called()
        self.assertEqual(self.target, before)
        record = json.loads(self.manifest.read_text())
        self.assertEqual(record["oldTaskDefinitionArn"], OLD)
        self.assertEqual(record["newTaskDefinitionArn"], NEW)
        self.assertEqual(record["state"], "activated")
        self.assertEqual(record["testedTaskArn"], TASK)
        self.assertNotIn(SECRET, self.manifest.read_text())
        self.assertNotIn(INPUT_SECRET, self.manifest.read_text())
        self.assertNotIn("Input", record)
        self.assertNotIn("containerDefinitions", record)

    def test_activation_requires_a_successful_stopped_test_of_the_exact_new_revision(self):
        good = deepcopy(self.clients["ecs"].describe_tasks.return_value["tasks"][0])
        for changes in (
            {"taskDefinitionArn": OLD}, {"lastStatus": "RUNNING"}, {"containers": []},
            {"containers": [{"name": deploy.CONTAINER, "lastStatus": "STOPPED", "exitCode": 1}]},
            {"containers": [{"name": "other-container", "lastStatus": "STOPPED", "exitCode": 0}]},
        ):
            with self.subTest(changes=list(changes)):
                task = {**deepcopy(good), **changes}
                self.clients["ecs"].describe_tasks.return_value = {"tasks": [task]}
                with self.assertRaises(deploy.DeploymentError):
                    self.service.activate(NEW, self.manifest, TASK)
                self.clients["s3"].get_object.assert_not_called()
                self.clients["events"].put_targets.assert_not_called()
                self.assertFalse(self.manifest.exists())

    def test_bad_bond_identity_or_price_blocks_activation_before_eventbridge_write(self):
        for change in ({"isin": "WRONG"}, {"价格_中间价": "NaN"}, {"价格_中间价": 0}):
            def bad_feed(Bucket, Key):
                record = {"isin": next(iter(deploy.FEEDS)), "timestamp": "2026-12-04T12:00:00Z", "价格_中间价": 97}
                record.update(change)
                return {"Body": io.BytesIO(json.dumps([record]).encode())}
            self.clients["s3"].get_object.side_effect = bad_feed
            with self.assertRaises(deploy.DeploymentError):
                self.service.activate(NEW, self.manifest, TASK)
            self.clients["events"].put_targets.assert_not_called()
            self.assertFalse(self.manifest.exists())

    def test_a_contaminated_history_blocks_activation_even_when_its_latest_record_is_correct(self):
        def mixed_feed(Bucket, Key):
            isin = next(isin for isin, key in deploy.FEEDS.items() if key == Key)
            records = [{"isin": "WRONG", "timestamp": "2026-12-03T12:00:00Z", "价格_中间价": 96},
                       {"isin": isin, "timestamp": "2026-12-04T12:00:00Z", "价格_中间价": 97}]
            return {"Body": io.BytesIO(json.dumps(records).encode())}
        self.clients["s3"].get_object.side_effect = mixed_feed
        with self.assertRaises(deploy.DeploymentError):
            self.service.activate(NEW, self.manifest, TASK)
        self.clients["events"].put_targets.assert_not_called()
        self.assertFalse(self.manifest.exists())

    def test_rollback_preserves_current_target_fields_and_refuses_stale_record(self):
        self.service.activate(NEW, self.manifest, TASK)
        self.target["EcsParameters"]["TaskDefinitionArn"] = NEW
        self.target["RetryPolicy"]["MaximumRetryAttempts"] = 7
        result = self.service.rollback(self.manifest)
        written = self.clients["events"].put_targets.call_args.kwargs["Targets"][0]
        self.assertEqual(written["EcsParameters"]["TaskDefinitionArn"], OLD)
        self.assertEqual(written["RetryPolicy"]["MaximumRetryAttempts"], 7)
        self.assertEqual(written["Input"], self.target["Input"])
        self.assertEqual(result["taskDefinitionArn"], OLD)
        self.target["EcsParameters"]["TaskDefinitionArn"] = NEW.rsplit(":", 1)[0] + ":5"
        before = self.clients["events"].put_targets.call_count
        with self.assertRaises(deploy.DeploymentError):
            self.service.rollback(self.manifest)
        self.assertEqual(self.clients["events"].put_targets.call_count, before)

    def test_raw_sdk_failure_does_not_print_credentials_or_event_input(self):
        self.clients["events"].list_targets_by_rule.side_effect = RuntimeError(SECRET + INPUT_SECRET)
        output = io.StringIO()
        with redirect_stdout(output):
            code = deploy.main(["inspect"], clients=self.clients)
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, output.getvalue())
        self.assertNotIn(INPUT_SECRET, output.getvalue())

    def test_missing_system_sdk_uses_only_the_existing_pure_python_bundle(self):
        bundle = self.manifest.parent / "sdk-bundle"
        for package in ("boto3", "botocore"):
            (bundle / package).mkdir(parents=True)
            (bundle / package / "__init__.py").write_text("")
        ca_file = bundle / "botocore" / "cacert.pem"
        ca_file.write_text("test-only-ca-path")
        boto3 = SimpleNamespace(Session=Mock())
        core = SimpleNamespace(__file__=str(bundle / "botocore" / "__init__.py"))
        config_type = Mock()
        with patch.object(deploy, "SDK_BUNDLE", bundle), \
                patch.object(deploy.sys, "path", list(deploy.sys.path)) as search_path, \
                patch.object(deploy.importlib, "import_module", side_effect=[
                    ModuleNotFoundError("system boto3 missing"), boto3, core, SimpleNamespace(Config=config_type),
                ]) as load:
            sdk, config, ca = deploy._load_sdk()
            self.assertIs(sdk, boto3)
            self.assertIs(config, config_type)
            self.assertEqual(ca, ca_file)
            self.assertEqual(search_path[0], str(bundle))
            self.assertEqual(load.call_count, 4)
        boto3.Session.assert_not_called()

    def test_installed_sdk_does_not_add_the_fallback_bundle(self):
        core_file = self.manifest.parent / "__init__.py"
        core_file.write_text("")
        core_file.with_name("cacert.pem").write_text("test-only-ca-path")
        before = list(deploy.sys.path)
        with patch.object(deploy.sys, "path", list(before)) as search_path, \
                patch.object(deploy.importlib, "import_module", side_effect=[
                    SimpleNamespace(), SimpleNamespace(__file__=str(core_file)), SimpleNamespace(Config=Mock()),
                ]):
            deploy._load_sdk()
            self.assertEqual(search_path, before)

    def test_missing_sdk_and_missing_bundle_fails_without_installing_or_loading_credentials(self):
        with patch.object(deploy, "SDK_BUNDLE", self.manifest.parent / "does-not-exist"), \
                patch.object(deploy.importlib, "import_module", side_effect=ModuleNotFoundError("missing")):
            with self.assertRaises(deploy.DeploymentError):
                deploy._load_sdk()

    def test_clients_use_default_credentials_and_verified_botocore_ca_for_every_service(self):
        boto3, config_type = Mock(), Mock()
        ca_file = self.manifest.parent / "cacert.pem"
        with patch.object(deploy, "_load_sdk", return_value=(boto3, config_type, ca_file)):
            deploy._clients()
        boto3.Session.assert_called_once_with(region_name=deploy.REGION)
        config_type.assert_called_once_with(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 1})
        calls = boto3.Session.return_value.client.call_args_list
        self.assertEqual(len(calls), 5)
        for call in calls:
            self.assertEqual(call.kwargs["verify"], str(ca_file))
            self.assertNotIn("aws_access_key_id", call.kwargs)
            self.assertNotIn("aws_secret_access_key", call.kwargs)

    def test_docker_reads_config_by_pinned_digest_without_printing_its_env_or_creating_auth_arguments(self):
        image = deploy.REGISTRY + "@" + DIGEST
        output = io.StringIO()
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "architecture": "amd64", "os": "linux", "config": {"Env": ["SECRET=" + SECRET]},
        }), stderr=INPUT_SECRET)
        with redirect_stdout(output), patch.object(deploy.subprocess, "run", return_value=result) as run:
            config = deploy._inspect_image_config(image)
        self.assertEqual(config, {"architecture": "amd64", "os": "linux"})
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(run.call_args.args[0], [
            "docker", "buildx", "imagetools", "inspect", "--format", "{{json .Image}}", image,
        ])
        self.assertEqual(run.call_args.kwargs["timeout"], 60)
        self.assertNotIn("env", run.call_args.kwargs)

    def test_docker_auth_failure_and_timeout_are_safe_and_do_not_register(self):
        for failure in (subprocess.CompletedProcess([], 1, stdout="", stderr=SECRET),
                        subprocess.TimeoutExpired(["docker"], 60, output=SECRET)):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(deploy.subprocess, "run", **(
                        {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
                    )):
                self.service.image_inspector = deploy._inspect_image_config
                with self.assertRaises(deploy.DeploymentError) as raised:
                    self.service.register(deploy.REGISTRY + ":release-1")
                self.assertNotIn(SECRET, str(raised.exception))
                self.clients["ecs"].register_task_definition.assert_not_called()


if __name__ == "__main__":
    unittest.main()
