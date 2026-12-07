"""Inspect, register, test and activate the existing ECS scraper without exposing secrets.

Run each subcommand explicitly from your Terminal. Task definitions and EventBridge
Input stay in memory; only resource identifiers are written to the rollback manifest.
"""

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys


ACCOUNT = "153499898755"
REGION = "us-east-1"
REPOSITORY = "fetch-data-jiuqi"
REGISTRY = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{REPOSITORY}"
CLUSTER = "web-scraper-cluster"
FAMILY = "web-scraper-task"
CONTAINER = "web-scraper"
RULE = "daily-run"
TARGET_ID = "0a8a6b1d1f7a49bc92f6f0c7411cdafe"
BUCKET = "gold-rain-investment-portfolio-bucket"
FEEDS = {"XS3298830434": "bond_values_093027.json", "XS3099012406": "bond_values_062628.json"}
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}\Z")
_TD_ARN = re.compile(rf"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{FAMILY}:[1-9][0-9]*\Z")
SDK_BUNDLE = Path(__file__).resolve().parents[1] / "build" / "aws-deploy-py312-x86_64"


class DeploymentError(RuntimeError):
    """A safe, actionable error message that never contains SDK responses."""


def _load_sdk():
    def load():
        return (importlib.import_module("boto3"), importlib.import_module("botocore"),
                importlib.import_module("botocore.config").Config)
    try:
        boto3, botocore, config_type = load()
    except ImportError:
        # Reuse only the existing deployment bundle when the host lacks the SDK.
        # boto3/botocore and their SDK dependencies are pure Python; no OpenAI or
        # Python-3.12 native extension from this bundle is imported here.
        if not all((SDK_BUNDLE / name / "__init__.py").is_file() for name in ("boto3", "botocore")):
            raise DeploymentError("The AWS SDK is missing and the existing deployment SDK bundle was not found.") from None
        bundle = str(SDK_BUNDLE)
        if bundle not in sys.path:
            sys.path.insert(0, bundle)
        importlib.invalidate_caches()
        try:
            boto3, botocore, config_type = load()
        except ImportError:
            raise DeploymentError("The existing deployment SDK bundle could not be imported by this Python.") from None
    ca_file = Path(botocore.__file__).with_name("cacert.pem")
    if not ca_file.is_file():
        raise DeploymentError("The AWS SDK certificate bundle is missing; TLS verification remains required.")
    return boto3, config_type, ca_file


def _clients():
    boto3, config_type, ca_file = _load_sdk()
    session = boto3.Session(region_name=REGION)
    config = config_type(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 1})
    # Botocore builds its verified TLS context from this bundled CA file instead
    # of depending on the host Python installation's possibly missing CA setup.
    return {service: session.client(service, config=config, verify=str(ca_file))
            for service in ("sts", "ecs", "ecr", "events", "s3")}


def _inspect_image_config(image):
    # Docker documents .Image as the registry image config. Docker handles its
    # own existing login/credential helper; no task-definition credentials are used.
    # References: docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/
    try:
        result = subprocess.run(
            ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Image}}", image],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise DeploymentError("Docker image inspection failed; check Docker buildx and your existing ECR login.") from None
    if result.returncode or len(result.stdout) > 262144:
        raise DeploymentError("Docker could not verify the registry image configuration; no task was registered.")
    try:
        config = json.loads(result.stdout)
        if not isinstance(config, dict):
            raise ValueError
    except (ValueError, TypeError):
        raise DeploymentError("Docker returned an invalid image configuration; no task was registered.") from None
    # Image config can contain Env/history/labels. Return only the two public
    # architecture fields; never print or persist stdout/stderr/config itself.
    return {"architecture": config.get("architecture"), "os": config.get("os")}


def _write_manifest(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _safe_aws_error(error):
    """Expose operation/code identifiers, never an SDK message or request body."""
    response = getattr(error, 'response', None)
    if not isinstance(response, dict):
        return None
    details = response.get('Error', {})
    metadata = response.get('ResponseMetadata', {})
    if not isinstance(details, dict) or not isinstance(metadata, dict):
        return None
    operations = {'GetCallerIdentity', 'ListTargetsByRule', 'DescribeRule', 'DescribeImages',
                  'BatchGetImage', 'DescribeTaskDefinition', 'RegisterTaskDefinition', 'RunTask',
                  'DescribeTasks', 'GetObject', 'PutTargets'}
    codes = {'ClientException', 'AccessDenied', 'AccessDeniedException', 'InvalidParameterException',
             'InvalidParameterValueException', 'ServerException', 'ThrottlingException',
             'ResourceNotFoundException', 'ExpiredTokenException', 'InvalidClientTokenId',
             'UnrecognizedClientException', 'RepositoryNotFoundException', 'ImageNotFoundException'}
    operation = getattr(error, 'operation_name', None)
    result = {'operation': operation if operation in operations else 'AWS operation',
              'errorCode': details.get('Code') if details.get('Code') in codes else 'AWSServiceError'}
    request_id = metadata.get('RequestId')
    if isinstance(request_id, str) and re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', request_id):
        result['requestId'] = request_id
    message = str(details.get('Message', '')).lower()
    if operation == 'RegisterTaskDefinition' and 'tag' in message and 'empty' in message:
        result['reason'] = 'ECS rejected an empty tag list.'
    return result


class ScraperDeployment:
    def __init__(self, clients, image_inspector=None):
        self.clients = clients
        self.image_inspector = image_inspector or _inspect_image_config

    def _identity(self):
        identity = self.clients["sts"].get_caller_identity()
        if identity.get("Account") != ACCOUNT:
            raise DeploymentError("The active AWS credentials belong to the wrong account.")
        return {"account": ACCOUNT, "actorArn": identity.get("Arn"), "region": REGION}

    def _target(self):
        result, cursor = [], None
        while True:
            page = self.clients["events"].list_targets_by_rule(Rule=RULE, **({"NextToken": cursor} if cursor else {}))
            result.extend(page.get("Targets", []))
            cursor = page.get("NextToken")
            if not cursor:
                break
        matches = [target for target in result if target.get("Id") == TARGET_ID]
        if len(matches) != 1:
            raise DeploymentError("The configured scraper schedule target was not found uniquely.")
        target = matches[0]
        cluster_arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"
        if target.get("Arn") != cluster_arn:
            raise DeploymentError("The schedule target points to an unexpected ECS cluster.")
        self._task_arn(target.get("EcsParameters", {}).get("TaskDefinitionArn"))
        return target

    @staticmethod
    def _task_arn(arn):
        if not isinstance(arn, str) or not _TD_ARN.fullmatch(arn):
            raise DeploymentError("Use a full task-definition ARN from the existing scraper family and account.")
        return arn

    def _task(self, arn):
        self._task_arn(arn)
        result = self.clients["ecs"].describe_task_definition(taskDefinition=arn, include=["TAGS"])
        task = result.get("taskDefinition", {})
        containers = [item for item in task.get("containerDefinitions", []) if item.get("name") == CONTAINER]
        platform = task.get("runtimePlatform", {})
        if (task.get("family") != FAMILY or task.get("taskDefinitionArn") != arn
                or task.get("status") != "ACTIVE" or len(containers) != 1
                or "FARGATE" not in task.get("requiresCompatibilities", [])
                or platform.get("cpuArchitecture", "X86_64") != "X86_64"
                or platform.get("operatingSystemFamily", "LINUX") != "LINUX"):
            raise DeploymentError("The task definition is not the expected active Linux/X86_64 Fargate scraper.")
        return result, containers[0]

    def inspect(self):
        actor = self._identity()
        target = self._target()
        definition, container = self._task(target["EcsParameters"]["TaskDefinitionArn"])
        task = definition["taskDefinition"]
        rule = self.clients["events"].describe_rule(Name=RULE)
        vpc = target["EcsParameters"].get("NetworkConfiguration", {}).get("awsvpcConfiguration", {})
        return {**actor, "cluster": CLUSTER, "family": FAMILY, "taskDefinitionArn": task["taskDefinitionArn"],
                "container": CONTAINER, "image": container.get("image"), "cpu": task.get("cpu"),
                "memory": task.get("memory"), "architecture": "X86_64", "taskRoleArn": task.get("taskRoleArn"),
                "executionRoleArn": task.get("executionRoleArn"),
                "environmentNames": sorted(item["name"] for item in container.get("environment", [])),
                "secretCount": len(container.get("secrets", [])), "logDriver": container.get("logConfiguration", {}).get("logDriver"),
                "rule": RULE, "schedule": rule.get("ScheduleExpression"), "targetId": TARGET_ID,
                "targetRoleArn": target.get("RoleArn"), "hasInput": "Input" in target,
                "subnetCount": len(vpc.get("Subnets", [])), "securityGroupCount": len(vpc.get("SecurityGroups", [])),
                "assignPublicIp": vpc.get("AssignPublicIp")}

    def _manifest(self, digest):
        response = self.clients["ecr"].batch_get_image(
            registryId=ACCOUNT, repositoryName=REPOSITORY, imageIds=[{"imageDigest": digest}]
        )
        images = response.get("images", [])
        if response.get("failures") or len(images) != 1 or images[0].get("imageId", {}).get("imageDigest") != digest:
            raise DeploymentError("The ECR image digest could not be retrieved.")
        return json.loads(images[0]["imageManifest"])

    def _image(self, image):
        if not isinstance(image, str) or not image.startswith(REGISTRY + ":"):
            raise DeploymentError("Use a tagged image in the existing fetch-data-jiuqi ECR repository.")
        tag = image[len(REGISTRY) + 1:]
        if tag == "latest" or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise DeploymentError("Use a unique version tag instead of latest.")
        response = self.clients["ecr"].describe_images(
            registryId=ACCOUNT, repositoryName=REPOSITORY, imageIds=[{"imageTag": tag}]
        )
        details = response.get("imageDetails", [])
        digest = details[0].get("imageDigest", "") if len(details) == 1 else ""
        if not _DIGEST.fullmatch(digest):
            raise DeploymentError("The requested ECR tag has no verifiable image digest.")
        manifest = self._manifest(digest)
        if "manifests" in manifest:
            candidates = [entry for entry in manifest["manifests"]
                          if entry.get("platform", {}).get("architecture") == "amd64"
                          and entry.get("platform", {}).get("os") == "linux"]
            if len(candidates) != 1 or not _DIGEST.fullmatch(candidates[0].get("digest", "")):
                raise DeploymentError("The image index must contain exactly one Linux/amd64 image.")
            digest = candidates[0]["digest"]
            manifest = self._manifest(digest)
        config_digest = manifest.get("config", {}).get("digest", "")
        if not _DIGEST.fullmatch(config_digest):
            raise DeploymentError("The image has no verifiable architecture configuration.")
        pinned_image = f"{REGISTRY}@{digest}"
        config = self.image_inspector(pinned_image)
        if config.get("architecture") != "amd64" or config.get("os") != "linux":
            raise DeploymentError("The scraper image must be Linux/amd64 for the existing Fargate task.")
        return pinned_image

    def register(self, image):
        actor = self._identity()
        target = self._target()
        pinned_image = self._image(image)
        source_arn = target["EcsParameters"]["TaskDefinitionArn"]
        original, _ = self._task(source_arn)
        shape = self.clients["ecs"].meta.service_model.operation_model("RegisterTaskDefinition").input_shape
        allowed = set(shape.members)
        request = {key: deepcopy(value) for key, value in original["taskDefinition"].items() if key in allowed}
        request.pop('tags', None)
        tags = [deepcopy(tag) for tag in original.get('tags', [])
                if not tag['key'].lower().startswith('aws:')]
        # ECS can reject an explicitly empty list even though the SDK shape
        # accepts it. Omit absent tags and never re-submit AWS-owned tags.
        if 'tags' in allowed and tags:
            request['tags'] = tags
        for container in request["containerDefinitions"]:
            if container.get("name") == CONTAINER:
                container["image"] = pinned_image
        result = self.clients["ecs"].register_task_definition(**request)
        arn = result.get("taskDefinition", {}).get("taskDefinitionArn")
        self._task_arn(arn)
        return {**actor, "sourceTaskDefinitionArn": source_arn, "taskDefinitionArn": arn,
                "image": pinned_image, "scheduleChanged": False}

    def run_once(self, arn):
        actor = self._identity()
        self._task(arn)
        target = self._target()
        if "InputPath" in target or "InputTransformer" in target:
            raise DeploymentError("The current target transforms event input; a safe one-off override cannot be derived.")
        parameters = target["EcsParameters"]
        vpc = parameters.get("NetworkConfiguration", {}).get("awsvpcConfiguration", {})
        if not isinstance(vpc.get("Subnets"), list) or not vpc["Subnets"]:
            raise DeploymentError("The current target has no usable Fargate network configuration.")
        request = {"cluster": CLUSTER, "taskDefinition": arn, "count": parameters.get("TaskCount", 1),
                   "networkConfiguration": {"awsvpcConfiguration": {
                       "subnets": deepcopy(vpc["Subnets"]), "securityGroups": deepcopy(vpc.get("SecurityGroups", [])),
                       **({"assignPublicIp": vpc["AssignPublicIp"]} if "AssignPublicIp" in vpc else {}),
                   }}}
        mapping = {"LaunchType": "launchType", "PlatformVersion": "platformVersion", "Group": "group",
                   "CapacityProviderStrategy": "capacityProviderStrategy", "EnableECSManagedTags": "enableECSManagedTags",
                   "EnableExecuteCommand": "enableExecuteCommand", "PlacementConstraints": "placementConstraints",
                   "PlacementStrategy": "placementStrategy", "PropagateTags": "propagateTags", "ReferenceId": "referenceId"}
        for source, destination in mapping.items():
            if source in parameters:
                request[destination] = deepcopy(parameters[source])
        if "Tags" in parameters:
            request["tags"] = [{"key": tag["Key"], "value": tag["Value"]} for tag in parameters["Tags"]]
        if "Input" in target:
            overrides = json.loads(target["Input"])
            shape = self.clients["ecs"].meta.service_model.operation_model("RunTask").input_shape
            if not isinstance(overrides, dict) or set(overrides) - set(shape.members["overrides"].members):
                raise DeploymentError("The target Input is not a supported ECS TaskOverride object.")
            request["overrides"] = overrides
        result = self.clients["ecs"].run_task(**request)
        if result.get("failures") or not result.get("tasks"):
            raise DeploymentError("ECS did not start the requested test task; the schedule was not changed.")
        return {**actor, "taskArns": [task["taskArn"] for task in result["tasks"]], "scheduleChanged": False}

    def _execution(self, task_arn):
        if not isinstance(task_arn, str) or not task_arn.startswith(f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/{CLUSTER}/"):
            raise DeploymentError("Use a task ARN from the existing scraper cluster and account.")
        result = self.clients["ecs"].describe_tasks(cluster=CLUSTER, tasks=[task_arn])
        if (result.get("failures") or len(result.get("tasks", [])) != 1
                or result["tasks"][0].get("taskArn") != task_arn):
            raise DeploymentError("The requested scraper task was not found.")
        return result["tasks"][0]

    def status(self, task_arn):
        actor = self._identity()
        task = self._execution(task_arn)
        return {**actor, "taskArn": task_arn, "taskDefinitionArn": task.get("taskDefinitionArn"),
                "lastStatus": task.get("lastStatus"), "desiredStatus": task.get("desiredStatus"),
                "stopCode": task.get("stopCode"), "containers": [
                    {"name": item.get("name"), "lastStatus": item.get("lastStatus"), "exitCode": item.get("exitCode")}
                    for item in task.get("containers", [])]}

    def _verify_feeds(self):
        summary = []
        for isin, key in FEEDS.items():
            obj = self.clients["s3"].get_object(Bucket=BUCKET, Key=key)
            data = obj["Body"].read(5 * 1024 * 1024 + 1)
            if len(data) > 5 * 1024 * 1024:
                raise DeploymentError("A market history is too large for this activation check.")
            records = json.loads(data)
            if not isinstance(records, list) or any(not isinstance(record, dict) or not (
                record.get("isin") == isin or isin == "XS3298830434" and "isin" not in record
            ) for record in records):
                raise DeploymentError("A market history contains missing or conflicting bond identity tags.")
            latest = records[-1] if isinstance(records, list) and records else {}
            try:
                price = float(latest.get("价格_中间价"))
                timestamp = datetime.fromisoformat(str(latest.get("timestamp", "")).replace("Z", "+00:00"))
            except (TypeError, ValueError, AttributeError):
                raise DeploymentError("Both market histories must have a valid latest price and timestamp.") from None
            if (latest.get("isin") != isin or not math.isfinite(price) or price <= 0
                    or obj.get("Metadata", {}).get("isin", isin) != isin):
                raise DeploymentError("Both market histories must match their exact bond ISIN and have positive prices.")
            summary.append({"isin": isin, "key": key, "timestamp": timestamp.isoformat()})
        return summary

    def _replace_target(self, target, arn):
        changed = deepcopy(target)
        changed["EcsParameters"]["TaskDefinitionArn"] = arn
        result = self.clients["events"].put_targets(Rule=RULE, Targets=[changed])
        if result.get("FailedEntryCount", 0) or result.get("FailedEntries"):
            raise DeploymentError("EventBridge did not confirm the target update; inspect the target before retrying.")

    def activate(self, arn, manifest_path, tested_task):
        actor = self._identity()
        self._task(arn)
        task = self._execution(tested_task)
        scraper = [container for container in task.get("containers", []) if container.get("name") == CONTAINER]
        if (task.get("taskDefinitionArn") != arn or task.get("lastStatus") != "STOPPED" or len(scraper) != 1
                or type(scraper[0].get("exitCode")) is not int or scraper[0]["exitCode"] != 0):
            raise DeploymentError("Activation requires a stopped test task of this exact revision with scraper exit code 0.")
        target = self._target()
        old = target["EcsParameters"]["TaskDefinitionArn"]
        if old == arn:
            raise DeploymentError("This task definition is already active.")
        feeds = self._verify_feeds()
        path = Path(manifest_path)
        if path.exists():
            raise DeploymentError("Choose a new manifest path so the previous rollback record is preserved.")
        manifest = {"schema": 1, "account": ACCOUNT, "region": REGION, "rule": RULE, "targetId": TARGET_ID,
                    "cluster": CLUSTER, "oldTaskDefinitionArn": old, "newTaskDefinitionArn": arn,
                    "testedTaskArn": tested_task,
                    "createdAtUTC": datetime.now(timezone.utc).isoformat(), "state": "prepared"}
        _write_manifest(path, manifest)
        self._replace_target(target, arn)
        manifest["state"] = "activated"
        _write_manifest(path, manifest)
        return {**actor, "oldTaskDefinitionArn": old, "taskDefinitionArn": arn,
                "manifest": str(path), "markets": feeds, "scheduleTimeChanged": False}

    def rollback(self, manifest_path):
        actor = self._identity()
        path = Path(manifest_path)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if any(manifest.get(key) != value for key, value in {
            "schema": 1, "account": ACCOUNT, "region": REGION, "rule": RULE, "targetId": TARGET_ID, "cluster": CLUSTER,
        }.items()):
            raise DeploymentError("This rollback manifest does not belong to the scraper deployment.")
        old = self._task_arn(manifest.get("oldTaskDefinitionArn"))
        new = self._task_arn(manifest.get("newTaskDefinitionArn"))
        self._task(old)
        target = self._target()
        if target["EcsParameters"]["TaskDefinitionArn"] != new:
            raise DeploymentError("The schedule changed after this deployment; refusing a stale rollback.")
        self._replace_target(target, old)
        manifest["state"] = "rolledBack"
        # Persist only known safe fields, even if the supplied file contained other data.
        safe_fields = {"schema", "account", "region", "rule", "targetId", "cluster", "oldTaskDefinitionArn",
                       "newTaskDefinitionArn", "testedTaskArn", "createdAtUTC", "state"}
        _write_manifest(path, {key: value for key, value in manifest.items() if key in safe_fields})
        return {**actor, "taskDefinitionArn": old, "manifest": str(path), "scheduleTimeChanged": False}


def main(argv=None, clients=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("inspect")
    commands.add_parser("register").add_argument("--image", required=True)
    commands.add_parser("run-once").add_argument("--task-definition", required=True)
    commands.add_parser("status").add_argument("--task", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--task-definition", required=True)
    activate.add_argument("--tested-task", required=True)
    activate.add_argument("--manifest", required=True)
    commands.add_parser("rollback").add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    try:
        deploy = ScraperDeployment(clients if clients is not None else _clients())
        if args.operation == "inspect":
            result = deploy.inspect()
        elif args.operation == "register":
            result = deploy.register(args.image)
        elif args.operation == "run-once":
            result = deploy.run_once(args.task_definition)
        elif args.operation == "status":
            result = deploy.status(args.task)
        elif args.operation == "activate":
            result = deploy.activate(args.task_definition, args.manifest, args.tested_task)
        else:
            result = deploy.rollback(args.manifest)
        print(json.dumps(result, indent=2))
        return 0
    except DeploymentError as error:
        print("Scraper deployment stopped: " + str(error))
    except Exception as error:
        # SDK exception text can echo credentials, Event Input or environment values.
        details = _safe_aws_error(error)
        if details:
            print('Scraper deployment stopped safely: ' + json.dumps(details))
        else:
            print("Scraper deployment stopped safely (" + type(error).__name__ + ").")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
