"""AWS Lambda entry points: thin wrappers over the functions the CLI uses."""

from __future__ import annotations

import json
import os
from functools import cache

from . import batch as batches
from .analyzers import build_analyzer
from .audit import run_item
from .errors import ProcessingError
from .store import S3Store, SourceResolver

MAX_MANIFEST_BYTES = 32 * 1024 * 1024


class TransientError(Exception):
    """Raised so that Step Functions retries the item with backoff."""


def register(event: dict, _context) -> dict:
    """Validate the uploaded manifest, claim its batch id and write the work list."""
    import boto3

    s3 = boto3.client("s3")
    version = {"VersionId": event["version_id"]} if event.get("version_id") else {}
    head = s3.head_object(Bucket=event["bucket"], Key=event["key"], **version)
    if head["ContentLength"] > MAX_MANIFEST_BYTES:
        return {
            "action": "rejected",
            "reason": f"manifest is larger than {MAX_MANIFEST_BYTES} bytes; split the batch",
        }
    raw = s3.get_object(Bucket=event["bucket"], Key=event["key"], **version)["Body"].read()
    return batches.register_batch(
        _store(),
        raw,
        owner=event["execution"],
        key=event["key"],
        allowed_prefixes=json.loads(_env("ALLOWED_SOURCE_PREFIXES")),
    )


def audit_item(event: dict, _context) -> dict:
    """Audit one recording. A stored result is reused, so a retry does not repeat finished work."""
    try:
        return run_item(_store(), event, _analyzer(), SourceResolver(), raise_retryable=True)
    except ProcessingError as exc:
        raise TransientError(f"{exc.code}: {exc}") from exc


def finalize(event: dict, _context) -> dict:
    summary = batches.finalize_batch(_store(), event["project"], event["collection"], event["batch"])
    keep = (
        "project",
        "collection",
        "batch",
        "retry_of",
        "completed_at",
        "episodes",
        "items",
        "counts",
        "reports",
    )
    return {"bucket": _env("DATA_BUCKET"), **{k: summary[k] for k in keep}}


def mark_failed(event: dict, _context) -> dict:
    error = json.dumps(event.get("error", {}))
    batches.mark_batch_failed(_store(), event["project"], event["collection"], event["batch"], error)
    return {"status": "failed"}


@cache
def _store() -> S3Store:
    return S3Store(_env("DATA_BUCKET"))


@cache
def _analyzer():
    name = _env("ANALYZER")
    if name == "mock":
        return build_analyzer("mock")
    import boto3
    from botocore.config import Config

    # Step Functions owns retries, and the read timeout stays below the function timeout
    # so a slow call fails cleanly instead of killing the function.
    config = Config(read_timeout=int(_env("MODEL_TIMEOUT_S")), connect_timeout=10, retries={"max_attempts": 1})
    return build_analyzer(
        name,
        profile_id=_env("INFERENCE_PROFILE"),
        media_mode=_env("MEDIA_MODE"),
        bucket_owner=_env("BUCKET_OWNER"),
        client=boto3.client("bedrock-runtime", config=config),
    )


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} environment variable is required")
    return value
