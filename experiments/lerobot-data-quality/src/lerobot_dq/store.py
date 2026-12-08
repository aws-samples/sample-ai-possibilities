"""Where manifests, results and reports live, and how source videos are located.

The same key layout is used on a local folder and in S3, so the CLI and the Lambda
workers run identical code.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from .errors import InputError, ProcessingError

_CONTENT_TYPES = {".json": "application/json", ".jsonl": "application/x-ndjson", ".md": "text/markdown"}


class PreconditionFailed(Exception):
    """A conditional write lost the race."""


class Store(Protocol):
    def get(self, key: str) -> bytes | None: ...
    def get_with_etag(self, key: str) -> tuple[bytes, str] | None: ...
    def put(self, key: str, data: bytes, *, if_none_match: bool = False, if_match: str | None = None) -> None: ...
    def list(self, prefix: str) -> list[str]: ...
    def delete(self, key: str) -> None: ...
    def uri(self, key: str) -> str: ...


class LocalStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        # Makes conditional writes atomic for threads in this process.
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        found = self.get_with_etag(key)
        return found[0] if found else None

    def get_with_etag(self, key: str) -> tuple[bytes, str] | None:
        path = self.root / key
        if not path.is_file():
            return None
        data = path.read_bytes()
        return data, hashlib.md5(data, usedforsecurity=False).hexdigest()

    def put(self, key: str, data: bytes, *, if_none_match: bool = False, if_match: str | None = None) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        if if_none_match:
            try:
                with open(path, "xb") as handle:
                    handle.write(data)
            except FileExistsError as exc:
                raise PreconditionFailed(key) from exc
            return
        with self._lock:
            if if_match is not None:
                current = self.get_with_etag(key)
                if current is None or current[1] != if_match:
                    raise PreconditionFailed(key)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tmp-", delete=False) as handle:
                handle.write(data)
            os.replace(handle.name, path)

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        parent = base if base.is_dir() else base.parent
        if not parent.is_dir():
            return []
        files = (p for p in parent.rglob("*") if p.is_file() and not p.name.startswith(".tmp-"))
        keys = (p.relative_to(self.root).as_posix() for p in files)
        return sorted(k for k in keys if k.startswith(prefix))

    def delete(self, key: str) -> None:
        (self.root / key).unlink(missing_ok=True)

    def uri(self, key: str) -> str:
        return str(self.root / key)


class S3Store:
    def __init__(self, bucket: str, prefix: str = "", client=None):
        import boto3

        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.client = client or boto3.client("s3")

    def get(self, key: str) -> bytes | None:
        found = self.get_with_etag(key)
        return found[0] if found else None

    def get_with_etag(self, key: str) -> tuple[bytes, str] | None:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self.prefix + key)
        except self.client.exceptions.NoSuchKey:
            return None
        return response["Body"].read(), response["ETag"]

    def put(self, key: str, data: bytes, *, if_none_match: bool = False, if_match: str | None = None) -> None:
        from botocore.exceptions import ClientError

        conditions = {}
        if if_none_match:
            conditions["IfNoneMatch"] = "*"
        if if_match is not None:
            conditions["IfMatch"] = if_match
        content_type = _CONTENT_TYPES.get(Path(key).suffix, "application/octet-stream")
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=self.prefix + key, Body=data, ContentType=content_type, **conditions
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise PreconditionFailed(key) from exc
            raise

    def list(self, prefix: str) -> list[str]:
        paginator = self.client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=self.bucket, Prefix=self.prefix + prefix)
        return [o["Key"][len(self.prefix) :] for page in pages for o in page.get("Contents", [])]

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self.prefix + key)

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{self.prefix}{key}"


def open_store(location: str, client=None) -> Store:
    """`s3://bucket[/prefix]` or a local folder."""
    if location.startswith("s3://"):
        parsed = urlparse(location)
        return S3Store(parsed.netloc, parsed.path, client)
    return LocalStore(location)


@dataclass(frozen=True)
class Source:
    """A source video, resolved to something PyAV can open."""

    uri: str
    location: str
    size_bytes: int
    etag: str | None = None
    version_id: str | None = None

    @property
    def is_s3(self) -> bool:
        return self.uri.startswith("s3://")


# Largest source that will be copied locally to confirm a problem (the Pegasus S3 input limit).
MAX_LOCAL_COPY_BYTES = 2 * 1024**3


class SourceResolver:
    def __init__(self, s3_client=None):
        self._s3 = s3_client

    @contextmanager
    def local_copy(self, source: Source):
        """Download a complete copy of an S3 source, for checks that must not depend on the network."""
        from botocore.exceptions import BotoCoreError, ClientError

        if source.size_bytes > MAX_LOCAL_COPY_BYTES:
            raise ProcessingError("source_too_large", f"{source.uri} is too large to verify on a local copy")
        parsed = urlparse(source.uri)
        extra = {"VersionId": source.version_id} if source.version_id not in (None, "null") else None
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "source")
            try:
                self._s3.download_file(parsed.netloc, parsed.path.lstrip("/"), path, ExtraArgs=extra)
            except (ClientError, BotoCoreError, OSError) as exc:
                raise ProcessingError("source_read", f"cannot download {source.uri}: {exc}", retryable=True) from exc
            yield path

    def resolve(self, uri: str) -> Source:
        if uri.startswith("s3://"):
            return self._resolve_s3(uri)
        path = Path(urlparse(uri).path if uri.startswith("file://") else uri)
        if not path.is_file():
            raise InputError("missing", f"{uri} does not exist")
        return Source(uri=uri, location=str(path), size_bytes=path.stat().st_size)

    def _resolve_s3(self, uri: str) -> Source:
        from botocore.exceptions import ClientError

        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        parsed = urlparse(uri)
        bucket, key = parsed.netloc, parsed.path.lstrip("/")
        try:
            head = self._s3.head_object(Bucket=bucket, Key=key)
        except ClientError as exc:
            status = exc.response["ResponseMetadata"]["HTTPStatusCode"]
            if status == 404:
                raise InputError("missing", f"{uri} does not exist") from exc
            retryable = status >= 500 or status == 429
            raise ProcessingError("source_access", f"cannot read {uri}: {exc}", retryable=retryable) from exc
        params = {"Bucket": bucket, "Key": key}
        if head.get("VersionId") not in (None, "null"):
            params["VersionId"] = head["VersionId"]
        # PyAV reads only the byte ranges it needs through the presigned URL.
        url = self._s3.generate_presigned_url("get_object", Params=params, ExpiresIn=3600)
        return Source(
            uri=uri,
            location=url,
            size_bytes=head["ContentLength"],
            etag=head.get("ETag"),
            version_id=head.get("VersionId"),
        )
