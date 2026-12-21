"""Synthesise the stack and check the properties the design depends on."""

import json
import shutil
import sys
from pathlib import Path

import pytest

if shutil.which("node") is None:
    pytest.skip("the CDK template tests need Node.js", allow_module_level=True)
cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402

INFRA = Path(__file__).resolve().parent.parent / "infra"
sys.path.insert(0, str(INFRA))
from stack import LerobotDqStack, Settings  # noqa: E402

CONTEXT = json.loads((INFRA / "cdk.json").read_text())["context"]


def synth(**overrides) -> Template:
    # An empty bundling list makes synthesis skip the pip install for the Lambda package.
    app = cdk.App(context={**CONTEXT, **overrides, "aws:cdk:bundling-stacks": []})
    env = cdk.Environment(account="111122223333", region="eu-west-1")
    return Template.from_stack(LerobotDqStack(app, "Test", settings=Settings.from_context(app.node), env=env))


@pytest.fixture(scope="module")
def template() -> Template:
    return synth()


def definition(template: Template) -> dict:
    machine = next(iter(template.find_resources("AWS::StepFunctions::StateMachine").values()))
    parts = machine["Properties"]["DefinitionString"]["Fn::Join"][1]
    return json.loads("".join(part if isinstance(part, str) else "REF" for part in parts))


def statements(template: Template, role_fragment: str) -> list[dict]:
    policies = template.find_resources("AWS::IAM::Policy").values()
    found = [p for p in policies if any(role_fragment in json.dumps(r) for r in p["Properties"]["Roles"])]
    return [s for p in found for s in p["Properties"]["PolicyDocument"]["Statement"]]


def test_only_manifests_trigger_the_workflow(template):
    template.resource_count_is("AWS::Events::Rule", 1)
    template.has_resource_properties(
        "AWS::Events::Rule",
        {
            "EventPattern": {
                "source": ["aws.s3"],
                "detail-type": ["Object Created"],
                "detail": {"object": {"key": [{"wildcard": "manifests/*/*/*.json"}]}},
            },
            "Targets": [Match.object_like({"DeadLetterConfig": Match.any_value(), "RetryPolicy": Match.any_value()})],
        },
    )


def test_distributed_map_reads_and_writes_s3(template):
    audit = definition(template)["States"]["AuditItems"]
    assert audit["ItemProcessor"]["ProcessorConfig"] == {"Mode": "DISTRIBUTED", "ExecutionType": "STANDARD"}
    assert audit["ItemReader"]["ReaderConfig"]["InputType"] == "JSONL"
    assert audit["ItemReader"]["Parameters"]["Key.$"] == "$.batch.work_key"
    assert "work/{}/{}/{}/map-run" in audit["ResultWriter"]["Parameters"]["Prefix.$"]
    assert audit["ResultPath"] is None  # results stay in S3, not in workflow state
    assert audit["ToleratedFailurePercentage"] == 100
    assert audit["MaxConcurrency"] == CONTEXT["maxConcurrency"]


def test_transient_errors_are_retried_with_bounded_backoff(template):
    retries = definition(template)["States"]["AuditItems"]["ItemProcessor"]["States"]["AuditItem"]["Retry"]
    transient = next(r for r in retries if "TransientError" in r["ErrorEquals"])
    assert transient == {
        "ErrorEquals": ["TransientError", "Lambda.TooManyRequestsException"],
        "IntervalSeconds": 5,
        "BackoffRate": 2,
        "MaxDelaySeconds": 60,
        "MaxAttempts": 5,
        "JitterStrategy": "FULL",
    }


def test_workflow_routes_duplicates_rejections_and_failures(template):
    states = definition(template)["States"]
    choices = {c["StringEquals"]: c["Next"] for c in states["NewBatch"]["Choices"]}
    assert choices == {"process": "AuditItems", "duplicate": "DuplicateDelivery"}
    assert states["NewBatch"]["Default"] == "ManifestRejected"
    assert states["DuplicateDelivery"]["Type"] == "Succeed" and states["ManifestRejected"]["Type"] == "Fail"
    assert states["AuditItems"]["Catch"][0]["Next"] == "MarkBatchFailed"
    assert states["FinalizeBatch"]["Catch"][0]["Next"] == "MarkBatchFailed"
    assert states["AnnounceCompletion"]["Parameters"]["Entries"][0]["DetailType"] == "Batch Audit Completed"


def test_bucket_is_private_versioned_and_emits_events(template):
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "VersioningConfiguration": {"Status": "Enabled"},
            "BucketEncryption": Match.any_value(),
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        },
    )
    template.has_resource("AWS::S3::Bucket", {"DeletionPolicy": "Retain"})
    template.has_resource_properties(
        "Custom::S3BucketNotifications", {"NotificationConfiguration": {"EventBridgeConfiguration": {}}}
    )


def test_model_access_is_limited_to_the_configured_profile(template):
    bedrock = [s for s in statements(template, "AuditItemFunction") if "bedrock:InvokeModel" in json.dumps(s)]
    resources = json.dumps([s["Resource"] for s in bedrock])
    assert len(bedrock) == 2
    assert ":bedrock:eu-west-1:111122223333:inference-profile/us.twelvelabs.pegasus-1-5-v1:0" in resources
    assert ":bedrock:*::foundation-model/twelvelabs.pegasus-1-5-v1:0" in resources
    assert any("bedrock:InferenceProfileArn" in json.dumps(s.get("Condition", {})) for s in bedrock)


def test_workers_cannot_touch_what_they_do_not_need(template):
    audit = json.dumps(statements(template, "AuditItemFunction"))
    assert "/uploads/*" in audit and "/results/*" in audit
    assert "/reports/*" not in audit and "/state/*" not in audit and "s3:DeleteObject" not in audit
    register = json.dumps(statements(template, "RegisterFunction"))
    assert "/manifests/*" in register and "/uploads/*" not in register and "bedrock" not in register


def test_workers_get_their_configuration_from_the_environment(template):
    template.has_resource_properties(
        "AWS::Lambda::Function",
        {
            "Handler": "lerobot_dq.handlers.audit_item",
            "Runtime": "python3.13",
            "Architectures": ["arm64"],
            "Timeout": 900,
            "MemorySize": CONTEXT["auditMemoryMb"],
            "Environment": {
                "Variables": Match.object_like(
                    {
                        "ANALYZER": "pegasus",
                        "INFERENCE_PROFILE": "us.twelvelabs.pegasus-1-5-v1:0",
                        "MEDIA_MODE": "auto",
                        "MODEL_TIMEOUT_S": "780",
                    }
                )
            },
        },
    )


def test_mock_analyzer_gets_no_model_permissions():
    template = synth(analyzer="mock", maxConcurrency=40, retainData="false")
    assert "bedrock" not in json.dumps(statements(template, "AuditItemFunction"))
    assert definition(template)["States"]["AuditItems"]["MaxConcurrency"] == 40
    template.has_resource("AWS::S3::Bucket", {"DeletionPolicy": "Delete"})


def test_existing_dataset_bucket_is_read_only(template):
    shared = synth(sourceBucketSsmParameter="/physical-ai/datasets-bucket", sourcePrefix="groot-data")
    audit = statements(shared, "AuditItemFunction")
    source = [s for s in audit if "groot-data/*" in json.dumps(s)]
    assert source and all(a.startswith(("s3:Get", "s3:List")) for s in source for a in s["Action"])
    register = next(
        iter(
            shared.find_resources(
                "AWS::Lambda::Function", {"Properties": {"Handler": "lerobot_dq.handlers.register"}}
            ).values()
        )
    )
    assert "groot-data/" in json.dumps(register["Properties"]["Environment"]["Variables"]["ALLOWED_SOURCE_PREFIXES"])


def test_settings_are_validated():
    with pytest.raises(ValueError, match="analyzer"):
        synth(analyzer="gpt")
    with pytest.raises(ValueError, match="not both"):
        synth(sourceBucket="a", sourceBucketSsmParameter="/b")
