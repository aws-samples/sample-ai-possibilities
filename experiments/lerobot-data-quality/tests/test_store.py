import io

import boto3
import pytest
from botocore.stub import ANY, Stubber

from lerobot_dq.errors import InputError, ProcessingError
from lerobot_dq.store import LocalStore, PreconditionFailed, S3Store, SourceResolver, open_store


def test_local_conditional_writes(tmp_path):
    store = LocalStore(tmp_path)
    store.put("state/a.json", b"one", if_none_match=True)
    with pytest.raises(PreconditionFailed):
        store.put("state/a.json", b"two", if_none_match=True)

    data, etag = store.get_with_etag("state/a.json")
    store.put("state/a.json", b"two", if_match=etag)
    with pytest.raises(PreconditionFailed):
        store.put("state/a.json", b"three", if_match=etag)
    assert store.get("state/a.json") == b"two"


def test_local_list_and_delete(tmp_path):
    store = LocalStore(tmp_path)
    for key in ("state/p/c/b1.json", "state/p/c/b2.json", "state/p/c-other/b1.json"):
        store.put(key, b"{}")
    assert store.list("state/p/c/") == ["state/p/c/b1.json", "state/p/c/b2.json"]
    assert store.list("state/none/") == []
    store.delete("state/p/c/b1.json")
    store.delete("state/p/c/b1.json")
    assert store.get("state/p/c/b1.json") is None


@pytest.fixture
def s3(monkeypatch):
    # Dummy values so the stubbed client never looks for real credentials.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    client = boto3.client("s3", region_name="us-east-1")
    with Stubber(client) as stubber:
        yield client, stubber


def test_s3_conditional_write_maps_to_precondition_failed(s3):
    client, stubber = s3
    expected = {"Bucket": "b", "Key": "pre/state/a.json", "Body": b"{}", "ContentType": "application/json"}
    stubber.add_response("put_object", {}, {**expected, "IfNoneMatch": "*"})
    stubber.add_client_error("put_object", "PreconditionFailed", http_status_code=412)
    stubber.add_client_error("put_object", "ConditionalRequestConflict", http_status_code=409)
    stubber.add_client_error("put_object", "AccessDenied", http_status_code=403)

    store = S3Store("b", "pre", client)
    store.put("state/a.json", b"{}", if_none_match=True)
    with pytest.raises(PreconditionFailed):
        store.put("state/a.json", b"{}", if_none_match=True)
    with pytest.raises(PreconditionFailed):
        store.put("state/a.json", b"{}", if_match='"etag"')
    with pytest.raises(client.exceptions.ClientError):
        store.put("state/a.json", b"{}")


def test_s3_get_and_list(s3):
    client, stubber = s3
    stubber.add_response("get_object", {"Body": io.BytesIO(b"hi"), "ETag": '"e1"'}, {"Bucket": "b", "Key": "k"})
    stubber.add_client_error("get_object", "NoSuchKey", http_status_code=404)
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "state/p/c/b1.json"}], "IsTruncated": False},
        {"Bucket": "b", "Prefix": "state/p/c/"},
    )
    store = open_store("s3://b", client)
    assert store.get_with_etag("k") == (b"hi", '"e1"')
    assert store.get("missing") is None
    assert store.list("state/p/c/") == ["state/p/c/b1.json"]
    assert store.uri("reports/x.md") == "s3://b/reports/x.md"


def test_source_resolution(s3, tmp_path):
    client, stubber = s3
    stubber.add_response(
        "head_object", {"ContentLength": 42, "ETag": '"e"', "VersionId": "v1"}, {"Bucket": "b", "Key": "uploads/a.mp4"}
    )
    stubber.add_client_error("head_object", "404", http_status_code=404)
    stubber.add_client_error("head_object", "403", http_status_code=403)
    stubber.add_client_error("head_object", "503", http_status_code=503, expected_params={"Bucket": ANY, "Key": ANY})

    resolver = SourceResolver(client)
    source = resolver.resolve("s3://b/uploads/a.mp4")
    assert (source.size_bytes, source.version_id, source.is_s3) == (42, "v1", True)
    assert source.location.startswith("https://") and "versionId=v1" in source.location

    with pytest.raises(InputError) as missing:
        resolver.resolve("s3://b/uploads/missing.mp4")
    assert missing.value.code == "missing"
    with pytest.raises(ProcessingError) as denied:
        resolver.resolve("s3://b/uploads/denied.mp4")
    assert not denied.value.retryable
    with pytest.raises(ProcessingError) as unavailable:
        resolver.resolve("s3://b/uploads/a.mp4")
    assert unavailable.value.retryable

    local = tmp_path / "clip.mp4"
    local.write_bytes(b"x")
    assert SourceResolver().resolve(f"file://{local}").size_bytes == 1
    with pytest.raises(InputError):
        SourceResolver().resolve(str(tmp_path / "nope.mp4"))
