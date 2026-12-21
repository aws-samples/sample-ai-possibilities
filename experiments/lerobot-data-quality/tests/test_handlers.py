"""The Lambda wrappers, with S3 replaced by a local store."""

import io
import json

import pytest
from conftest import episodes, raw

from lerobot_dq import handlers
from lerobot_dq.errors import ProcessingError

KEY = "manifests/proj/coll/b1.json"


class FakeS3:
    def __init__(self, objects):
        self.objects = objects

    def head_object(self, Bucket, Key, **_):
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, Bucket, Key, **_):
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture
def lambda_env(store, samples, make_manifest, monkeypatch):
    import boto3

    handlers._store.cache_clear()
    handlers._analyzer.cache_clear()
    objects = {KEY: raw(make_manifest())}
    monkeypatch.setattr(boto3, "client", lambda *a, **k: FakeS3(objects))
    monkeypatch.setattr(handlers, "_store", lambda: store)
    monkeypatch.setenv("DATA_BUCKET", "bucket")
    monkeypatch.setenv("ANALYZER", "mock")
    monkeypatch.setenv("ALLOWED_SOURCE_PREFIXES", json.dumps([str(samples["root"])]))
    yield objects
    monkeypatch.undo()
    handlers._analyzer.cache_clear()


def event(execution="arn:execution-1", key=KEY):
    return {"bucket": "bucket", "key": key, "execution": execution}


def test_workflow_through_the_handlers(lambda_env, store):
    registered = handlers.register(event(), None)
    assert registered["action"] == "process" and registered["items"] == 4

    items = [json.loads(line) for line in store.get(registered["work_key"]).decode().splitlines()]
    outputs = [handlers.audit_item(item, None) for item in items]
    assert all(o["kind"] == "audited" and not o["reused"] for o in outputs)
    assert all(handlers.audit_item(item, None)["reused"] for item in items)

    done = handlers.finalize({k: registered[k] for k in ("project", "collection", "batch")}, None)
    assert done["bucket"] == "bucket" and done["episodes"] == 2
    assert done["reports"]["episodes"] == "reports/proj/coll/batches/b1/episodes.jsonl"
    assert len(json.dumps(done)) < 2000  # small enough to travel in workflow state
    assert set(episodes(store, "proj", "coll", "b1")) == {"shard-000", "shard-001"}


def test_duplicate_event_and_same_execution_retry(lambda_env):
    assert handlers.register(event("arn:execution-1"), None)["action"] == "process"
    assert handlers.register(event("arn:execution-1"), None)["action"] == "process"
    assert handlers.register(event("arn:execution-2"), None)["action"] == "duplicate"


def test_manifest_under_the_wrong_key_is_rejected(lambda_env):
    lambda_env["manifests/other/coll/b1.json"] = lambda_env[KEY]
    result = handlers.register(event(key="manifests/other/coll/b1.json"), None)
    assert result["action"] == "rejected" and "does not match" in result["reason"]


def test_oversized_manifest_is_rejected_without_reading_it(lambda_env, monkeypatch):
    monkeypatch.setattr(handlers, "MAX_MANIFEST_BYTES", 10)
    assert handlers.register(event(), None)["action"] == "rejected"


def test_sources_outside_the_allowed_prefix_are_rejected(lambda_env, monkeypatch):
    monkeypatch.setenv("ALLOWED_SOURCE_PREFIXES", json.dumps(["s3://bucket/uploads/{project}/{collection}/"]))
    assert handlers.register(event(), None)["action"] == "rejected"


def test_transient_model_error_is_raised_for_step_functions_to_retry(lambda_env, store, monkeypatch):
    class Throttled:
        name = "mock"

        def analyze(self, clip):
            raise ProcessingError("ThrottlingException", "slow down", retryable=True)

    registered = handlers.register(event(), None)
    item = json.loads(store.get(registered["work_key"]).decode().splitlines()[0])
    monkeypatch.setattr(handlers, "_analyzer", lambda: Throttled())
    with pytest.raises(handlers.TransientError, match="ThrottlingException"):
        handlers.audit_item(item, None)
    assert not store.list("results/")


def test_mark_failed_updates_the_collection(lambda_env, store):
    registered = handlers.register(event(), None)
    ids = {k: registered[k] for k in ("project", "collection", "batch")}
    handlers.mark_failed({**ids, "error": {"Error": "States.Timeout", "Cause": "too slow"}}, None)
    state = json.loads(store.get("state/proj/coll/b1.json"))
    assert state["status"] == "failed" and "States.Timeout" in state["error"]
    assert json.loads(store.get("reports/proj/coll/collection-summary.json"))["failed_batches"] == ["b1"]


def test_missing_configuration_fails_fast(monkeypatch):
    monkeypatch.delenv("DATA_BUCKET", raising=False)
    with pytest.raises(RuntimeError, match="DATA_BUCKET environment variable is required"):
        handlers._env("DATA_BUCKET")
