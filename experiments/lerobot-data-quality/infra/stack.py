"""S3 manifest -> EventBridge -> Step Functions (Distributed Map) -> Lambda workers."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import aws_cdk as cdk
import jsii
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

SOURCE = Path(__file__).resolve().parent.parent / "src"
# Keep in step with pyproject.toml: the workers must run the PyAV build the tests ran.
LAMBDA_REQUIREMENTS = ["av==19.0.2"]
PYTHON_VERSION = "3.13"
PLATFORM = "manylinux_2_28_aarch64"

AUDIT_TIMEOUT = cdk.Duration.minutes(15)
# The model call gives up before the function does, so a slow call fails cleanly and is retried.
MODEL_TIMEOUT_S = 780


@dataclass(frozen=True)
class Settings:
    inference_profile: str
    analyzer: str
    media_mode: str
    max_concurrency: int
    audit_memory_mb: int
    retain_data: bool
    source_bucket: str
    source_bucket_ssm_parameter: str
    source_prefix: str

    @classmethod
    def from_context(cls, node) -> Settings:
        def get(name: str):
            value = node.try_get_context(name)
            if value is None:
                raise ValueError(f"missing context value {name!r}; set it in cdk.json or with -c {name}=...")
            return value

        settings = cls(
            inference_profile=get("inferenceProfile"),
            analyzer=get("analyzer"),
            media_mode=get("mediaMode"),
            max_concurrency=int(get("maxConcurrency")),
            audit_memory_mb=int(get("auditMemoryMb")),
            retain_data=str(get("retainData")).lower() == "true",
            source_bucket=get("sourceBucket"),
            source_bucket_ssm_parameter=get("sourceBucketSsmParameter"),
            source_prefix=get("sourcePrefix").strip("/"),
        )
        if settings.analyzer not in ("pegasus", "mock"):
            raise ValueError("analyzer must be pegasus or mock")
        if settings.media_mode not in ("auto", "s3", "inline"):
            raise ValueError("mediaMode must be auto, s3 or inline")
        if settings.source_bucket and settings.source_bucket_ssm_parameter:
            raise ValueError("set sourceBucket or sourceBucketSsmParameter, not both")
        return settings


class LerobotDqStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, *, settings: Settings, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        self.settings = settings

        bucket = self._data_bucket()
        source_bucket, allowed_prefixes = self._sources(bucket)
        code = self._worker_code()

        register = self._function("Register", "register", code, memory=512, timeout=cdk.Duration.minutes(2))
        audit = self._function(
            "AuditItem",
            "audit_item",
            code,
            memory=settings.audit_memory_mb,
            timeout=AUDIT_TIMEOUT,
            # Room for one complete copy of a source video (up to 2 GB) when a problem has to be confirmed.
            storage=cdk.Size.mebibytes(3072),
        )
        finalize = self._function("Finalize", "finalize", code, memory=2048, timeout=cdk.Duration.minutes(15))
        mark_failed = self._function("MarkFailed", "mark_failed", code, memory=256, timeout=cdk.Duration.minutes(2))

        register.add_environment("DATA_BUCKET", bucket.bucket_name)
        register.add_environment("ALLOWED_SOURCE_PREFIXES", cdk.Fn.to_json_string(allowed_prefixes))
        bucket.grant_read(register, "manifests/*")
        bucket.grant_read(register, "state/*")
        for prefix in ("state/*", "work/*", "rejections/*"):
            bucket.grant_put(register, prefix)

        audit.add_environment("DATA_BUCKET", bucket.bucket_name)
        audit.add_environment("ANALYZER", settings.analyzer)
        audit.add_environment("MEDIA_MODE", settings.media_mode)
        audit.add_environment("INFERENCE_PROFILE", settings.inference_profile)
        audit.add_environment("BUCKET_OWNER", self.account)
        audit.add_environment("MODEL_TIMEOUT_S", str(MODEL_TIMEOUT_S))
        bucket.grant_read(audit, "uploads/*")
        bucket.grant_read(audit, "results/*")
        bucket.grant_put(audit, "results/*")
        if source_bucket:
            source_bucket.grant_read(audit, f"{settings.source_prefix}/*" if settings.source_prefix else "*")
        if settings.analyzer == "pegasus":
            self._grant_model(audit)

        for function in (finalize, mark_failed):
            function.add_environment("DATA_BUCKET", bucket.bucket_name)
            for prefix in ("state/*", "reports/*"):
                bucket.grant_read(function, prefix)
                bucket.grant_put(function, prefix)
        bucket.grant_read(finalize, "work/*")
        bucket.grant_read(finalize, "results/*")
        bucket.grant_delete(finalize, "reports/*")

        machine = self._state_machine(bucket, register, audit, finalize, mark_failed)
        dead_letters = self._trigger(bucket, machine)
        topic = self._alarms(machine, dead_letters)

        cdk.CfnOutput(self, "DataBucket", value=bucket.bucket_name)
        cdk.CfnOutput(self, "StateMachineArn", value=machine.state_machine_arn)
        cdk.CfnOutput(self, "AlarmTopicArn", value=topic.topic_arn)

    def _data_bucket(self) -> s3.Bucket:
        retain = self.settings.retain_data
        return s3.Bucket(
            self,
            "Data",
            versioned=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            event_bridge_enabled=True,
            removal_policy=cdk.RemovalPolicy.RETAIN if retain else cdk.RemovalPolicy.DESTROY,
            auto_delete_objects=not retain,
            lifecycle_rules=[
                s3.LifecycleRule(id="ExpireWorkFiles", prefix="work/", expiration=cdk.Duration.days(30)),
                s3.LifecycleRule(
                    id="Housekeeping",
                    noncurrent_version_expiration=cdk.Duration.days(90),
                    abort_incomplete_multipart_upload_after=cdk.Duration.days(7),
                ),
            ],
        )

    def _sources(self, bucket: s3.Bucket) -> tuple[s3.IBucket | None, list[str]]:
        """Where manifests may point. {project} and {collection} are filled in per manifest."""
        allowed = [cdk.Fn.join("", ["s3://", bucket.bucket_name, "/uploads/{project}/{collection}/"])]
        name = self.settings.source_bucket
        if self.settings.source_bucket_ssm_parameter:
            name = ssm.StringParameter.value_for_string_parameter(self, self.settings.source_bucket_ssm_parameter)
        if not name:
            return None, allowed
        prefix = f"{self.settings.source_prefix}/" if self.settings.source_prefix else ""
        allowed.append(cdk.Fn.join("", ["s3://", name, "/", prefix]))
        return s3.Bucket.from_bucket_name(self, "Source", name), allowed

    def _worker_code(self) -> lambda_.Code:
        install = f"pip install --no-cache-dir --target /asset-output {' '.join(LAMBDA_REQUIREMENTS)}"
        return lambda_.Code.from_asset(
            str(SOURCE),
            exclude=["**/__pycache__", "*.egg-info"],
            bundling=cdk.BundlingOptions(
                local=_PipBundling(),
                # Used only when local bundling fails.
                image=lambda_.Runtime.PYTHON_3_13.bundling_image,
                platform="linux/arm64",
                command=["bash", "-c", f"{install} && cp -r /asset-input/lerobot_dq /asset-output/"],
            ),
        )

    def _function(self, name, handler, code, *, memory: int, timeout: cdk.Duration, storage: cdk.Size | None = None):
        return lambda_.Function(
            self,
            f"{name}Function",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler=f"lerobot_dq.handlers.{handler}",
            code=code,
            memory_size=memory,
            timeout=timeout,
            ephemeral_storage_size=storage,
            log_group=logs.LogGroup(
                self,
                f"{name}Logs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=cdk.RemovalPolicy.DESTROY,
            ),
        )

    def _grant_model(self, function: lambda_.Function) -> None:
        profile = self.settings.inference_profile
        profile_arn = self.format_arn(service="bedrock", resource="inference-profile", resource_name=profile)
        # A geo or global profile invokes the model in whichever Region it routes to.
        model_id = re.sub(r"^(us|eu|apac|global|jp|au|ca)\.", "", profile)
        model_arn = f"arn:{self.partition}:bedrock:*::foundation-model/{model_id}"
        function.add_to_role_policy(iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=[profile_arn]))
        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[model_arn],
                conditions={"StringLike": {"bedrock:InferenceProfileArn": profile_arn}},
            )
        )

    def _state_machine(self, bucket, register, audit, finalize, mark_failed) -> sfn.StateMachine:
        ids = {name: sfn.JsonPath.string_at(f"$.batch.{name}") for name in ("project", "collection", "batch")}

        register_batch = tasks.LambdaInvoke(
            self,
            "RegisterBatch",
            lambda_function=register,
            payload=sfn.TaskInput.from_object(
                {
                    "bucket": sfn.JsonPath.string_at("$.bucket"),
                    "key": sfn.JsonPath.string_at("$.key"),
                    "version_id": sfn.JsonPath.string_at("$.version_id"),
                    "execution": sfn.JsonPath.string_at("$$.Execution.Id"),
                }
            ),
            payload_response_only=True,
            result_path="$.batch",
        )

        audit_item = tasks.LambdaInvoke(self, "AuditItem", lambda_function=audit, payload_response_only=True)
        # Model throttling or timeouts, and Lambda's own concurrency limit.
        audit_item.add_retry(
            errors=["TransientError", "Lambda.TooManyRequestsException"],
            interval=cdk.Duration.seconds(5),
            backoff_rate=2,
            max_delay=cdk.Duration.seconds(60),
            max_attempts=5,
            jitter_strategy=sfn.JitterType.FULL,
        )
        audit_item.add_retry(errors=["Sandbox.Timedout"], interval=cdk.Duration.seconds(10), max_attempts=1)

        audit_items = sfn.DistributedMap(
            self,
            "AuditItems",
            item_reader=sfn.S3JsonLItemReader(bucket=bucket, key=sfn.JsonPath.string_at("$.batch.work_key")),
            result_writer_v2=sfn.ResultWriterV2(
                bucket=bucket,
                prefix=sfn.JsonPath.format("work/{}/{}/{}/map-run", ids["project"], ids["collection"], ids["batch"]),
            ),
            max_concurrency=self.settings.max_concurrency,
            # A failed item is recorded as a processing error; it never stops the batch.
            tolerated_failure_percentage=100,
            map_execution_type=sfn.StateMachineType.STANDARD,
            result_path=sfn.JsonPath.DISCARD,
        )
        audit_items.item_processor(audit_item)

        finalize_batch = tasks.LambdaInvoke(
            self,
            "FinalizeBatch",
            lambda_function=finalize,
            payload=sfn.TaskInput.from_object(ids),
            payload_response_only=True,
            result_path="$.summary",
        )
        announce = tasks.EventBridgePutEvents(
            self,
            "AnnounceCompletion",
            entries=[
                tasks.EventBridgePutEventsEntry(
                    source="lerobot-dq",
                    detail_type="Batch Audit Completed",
                    detail=sfn.TaskInput.from_json_path_at("$.summary"),
                )
            ],
            result_path=sfn.JsonPath.DISCARD,
        )

        batch_failed = tasks.LambdaInvoke(
            self,
            "MarkBatchFailed",
            lambda_function=mark_failed,
            payload=sfn.TaskInput.from_object({**ids, "error": sfn.JsonPath.object_at("$.error")}),
            payload_response_only=True,
            result_path=sfn.JsonPath.DISCARD,
        ).next(sfn.Fail(self, "BatchFailed", error="BatchFailed", cause="See the batch state object and Map Run"))
        audit_items.add_catch(batch_failed, result_path="$.error")
        finalize_batch.add_catch(batch_failed, result_path="$.error")

        rejected = sfn.Fail(
            self, "ManifestRejected", error="ManifestRejected", cause_path=sfn.JsonPath.string_at("$.batch.reason")
        )
        route = (
            sfn.Choice(self, "NewBatch")
            .when(
                sfn.Condition.string_equals("$.batch.action", "process"),
                audit_items.next(finalize_batch).next(announce).next(sfn.Succeed(self, "BatchComplete")),
            )
            .when(sfn.Condition.string_equals("$.batch.action", "duplicate"), sfn.Succeed(self, "DuplicateDelivery"))
            .otherwise(rejected)
        )

        machine = sfn.StateMachine(
            self,
            "Workflow",
            definition_body=sfn.DefinitionBody.from_chainable(register_batch.next(route)),
            state_machine_type=sfn.StateMachineType.STANDARD,
            tracing_enabled=True,
            logs=sfn.LogOptions(
                destination=logs.LogGroup(
                    self,
                    "WorkflowLogs",
                    retention=logs.RetentionDays.ONE_MONTH,
                    removal_policy=cdk.RemovalPolicy.DESTROY,
                ),
                level=sfn.LogLevel.ERROR,
            ),
        )
        return machine

    def _trigger(self, bucket: s3.Bucket, machine: sfn.StateMachine) -> sqs.Queue:
        """Start one execution per manifest. Videos and report files never match this rule."""
        dead_letters = sqs.Queue(self, "TriggerDeadLetters", retention_period=cdk.Duration.days(14), enforce_ssl=True)
        events.Rule(
            self,
            "ManifestCreated",
            event_pattern=events.EventPattern(
                source=["aws.s3"],
                detail_type=["Object Created"],
                detail={
                    "bucket": {"name": [bucket.bucket_name]},
                    "object": {"key": [{"wildcard": "manifests/*/*/*.json"}]},
                },
            ),
            targets=[
                targets.SfnStateMachine(
                    machine,
                    input=events.RuleTargetInput.from_object(
                        {
                            "bucket": events.EventField.from_path("$.detail.bucket.name"),
                            "key": events.EventField.from_path("$.detail.object.key"),
                            "version_id": events.EventField.from_path("$.detail.object.version-id"),
                        }
                    ),
                    dead_letter_queue=dead_letters,
                    retry_attempts=3,
                    max_event_age=cdk.Duration.hours(1),
                )
            ],
        )
        return dead_letters

    def _alarms(self, machine: sfn.StateMachine, dead_letters: sqs.Queue) -> sns.Topic:
        topic = sns.Topic(self, "Alarms", enforce_ssl=True)
        alarms = [
            cloudwatch.Alarm(
                self,
                "WorkflowFailed",
                alarm_description="A batch was rejected or failed",
                metric=machine.metric_failed(period=cdk.Duration.minutes(5), statistic="Sum"),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            cloudwatch.Alarm(
                self,
                "ManifestNotDelivered",
                alarm_description="A manifest event could not start the workflow",
                metric=dead_letters.metric_approximate_number_of_messages_visible(period=cdk.Duration.minutes(5)),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
        ]
        for alarm in alarms:
            alarm.add_alarm_action(cloudwatch_actions.SnsAction(topic))
        return topic


@jsii.implements(cdk.ILocalBundling)
class _PipBundling:
    """Build the Lambda package with pip on this machine, so Docker is not needed."""

    def try_bundle(self, output_dir: str, *_args, **_kwargs) -> bool:
        command = [
            sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
            "--target", output_dir,
            "--platform", PLATFORM,
            "--implementation", "cp",
            "--python-version", PYTHON_VERSION,
            "--only-binary=:all:",
            *LAMBDA_REQUIREMENTS,
        ]  # fmt: skip
        try:
            subprocess.run(command, check=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as error:
            print(f"local bundling failed ({error}); falling back to Docker", file=sys.stderr)
            return False
        ignore = shutil.ignore_patterns("__pycache__")
        shutil.copytree(SOURCE / "lerobot_dq", Path(output_dir) / "lerobot_dq", ignore=ignore)
        return True
