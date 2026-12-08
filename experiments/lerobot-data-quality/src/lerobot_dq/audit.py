"""Audit one camera recording of one episode, then combine cameras into an episode verdict.

Three outcomes are kept apart on purpose:
  audited           the recording was assessed (a failed task is still a valid result)
  input_error       the recording is missing, corrupt, undecodable or truncated
  processing_error  the model or a service failed; nothing is known about the recording
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from .analyzers import BOUNDARY_TOLERANCE_S, Analyzer, ClipRequest
from .checks import run_checks
from .errors import InputError, ProcessingError
from .manifest import Episode, Manifest
from .store import Source, SourceResolver, Store
from .video import probe_clip

SCHEMA_VERSION = 1


def result_key(project: str, collection: str, batch: str, episode_id: str, camera_id: str) -> str:
    return f"results/{project}/{collection}/{batch}/{episode_id}/{camera_id}.json"


def audit_item(item: dict, analyzer: Analyzer, resolver: SourceResolver, *, raise_retryable: bool = False) -> dict:
    """Checks, then the model. Input and processing problems come back as results, not exceptions."""
    result = _base_result(item)
    try:
        source = resolver.resolve(item["uri"])
        result["source"].update(size_bytes=source.size_bytes, etag=source.etag, version_id=source.version_id)

        stats, checks = _inspect(source, item.get("start_s"), item.get("end_s"), resolver)
        result["video"] = stats.to_dict()
        result["checks"] = [c.to_dict() for c in checks]
        blocked = next((c for c in checks if c.blocking and not c.ok), None)
        if blocked:
            raise InputError("truncated" if blocked.name == "duration" else "undecodable", blocked.detail)

        duration = stats.last_frame_s - stats.first_frame_s + 1 / stats.fps
        clip = ClipRequest(
            source,
            item.get("start_s"),
            item.get("end_s"),
            duration,
            item.get("task"),
            item["episode_id"],
            item["camera_id"],
        )
        finding = analyzer.analyze(clip)
        return {**result, "kind": "audited", "duration_s": round(duration, 3), "finding": finding.to_dict()}
    except InputError as exc:
        return {**result, "kind": "input_error", "error": {"code": exc.code, "message": str(exc)}}
    except ProcessingError as exc:
        if exc.retryable and raise_retryable:
            raise
        return {**result, "kind": "processing_error", "error": {"code": exc.code, "message": str(exc)}}


def _inspect(source: Source, start_s: float | None, end_s: float | None, resolver: SourceResolver):
    """Decode the clip and run the deterministic checks.

    Reading from S3 over the network, a dropped connection looks exactly like a corrupt or
    truncated file. So a remote source that fails is checked again on a complete local copy
    before it is called an input error.
    """
    try:
        stats = probe_clip(source.location, start_s, end_s)
        checks = run_checks(stats, start_s, end_s)
        if not source.is_s3 or all(c.ok for c in checks if c.blocking):
            return stats, checks
    except InputError:
        if not source.is_s3:
            raise
    with resolver.local_copy(source) as path:
        stats = probe_clip(path, start_s, end_s)
        return stats, run_checks(stats, start_s, end_s)


def processing_error_result(item: dict, code: str, message: str) -> dict:
    return {**_base_result(item), "kind": "processing_error", "error": {"code": code, "message": message}}


def _base_result(item: dict) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        **{k: item[k] for k in ("project", "collection", "batch", "episode_id", "camera_id")},
        "source": {"uri": item["uri"], "start_s": item.get("start_s"), "end_s": item.get("end_s")},
        "audited_at": _now(),
    }


def run_item(
    store: Store, item: dict, analyzer: Analyzer, resolver: SourceResolver, *, raise_retryable: bool = False
) -> dict:
    """Audit an item unless a usable result is already stored. Processing errors are always redone."""
    ids = (item["project"], item["collection"], item["episode_id"], item["camera_id"])
    key = result_key(ids[0], ids[1], item["batch"], ids[2], ids[3])
    candidates = [key]
    if item.get("retry_of"):
        # A retry batch picks up what its parent batch already finished.
        candidates.append(result_key(ids[0], ids[1], item["retry_of"], ids[2], ids[3]))
    for candidate in candidates:
        stored = store.get(candidate)
        if stored and json.loads(stored)["kind"] != "processing_error":
            if candidate != key:
                store.put(key, stored)
            return {"key": key, "kind": json.loads(stored)["kind"], "reused": True}

    result = audit_item(item, analyzer, resolver, raise_retryable=raise_retryable)
    store.put(key, json.dumps(result).encode())
    return {"key": key, "kind": result["kind"], "reused": False}


def fuse_episode(manifest: Manifest, episode: Episode, results: dict[str, dict | None]) -> dict:
    """One record per episode from its per-camera results."""
    record = {
        "schema_version": SCHEMA_VERSION,
        "project": manifest.project,
        "collection": manifest.collection,
        "batch": manifest.batch,
        "episode_id": episode.episode_id,
        "task": episode.task or manifest.task,
        "status": None,
        "reasons": [],
        "outcome": None,
        "flags": [],
        "usable_start_s": None,
        "usable_end_s": None,
        "cameras": [],
    }
    if manifest.source:
        record["dataset"] = manifest.source

    present = {c.camera_id for c in episode.cameras}
    input_problems = [f"missing_camera:{c}" for c in manifest.expected_cameras if c not in present]
    processing_problems = []
    audited = []
    for camera in episode.cameras:
        result = results.get(camera.camera_id)
        if result is None:
            processing_problems.append(f"processing:{camera.camera_id}:no_result")
            record["cameras"].append(
                {"camera_id": camera.camera_id, "kind": "processing_error", "source": {"uri": camera.uri}}
            )
            continue
        record["cameras"].append({k: v for k, v in result.items() if k in _CAMERA_FIELDS})
        if result["kind"] == "input_error":
            input_problems.append(f"input:{camera.camera_id}:{result['error']['code']}")
        elif result["kind"] == "processing_error":
            processing_problems.append(f"processing:{camera.camera_id}:{result['error']['code']}")
        else:
            audited.append(result)

    if input_problems:
        record.update(status="not_assessable", reasons=input_problems + processing_problems)
    elif processing_problems:
        record.update(status="processing_error", reasons=processing_problems)
    else:
        _fuse_findings(record, audited)
        record["status"] = "review" if record["reasons"] else "pass"
    return record


_MODEL_FIELDS = ("analyzer", "inference_profile", "model_id", "prompt_version", "media_mode")
_CAMERA_FIELDS = (
    "camera_id",
    "kind",
    "source",
    "duration_s",
    "video",
    "checks",
    "finding",
    "error",
    "audited_at",
)


def _fuse_findings(record: dict, audited: list[dict]) -> None:
    reasons = record["reasons"]
    findings = [r["finding"] for r in audited]
    record["model"] = {k: v for k, v in findings[0]["model"].items() if k in _MODEL_FIELDS}

    for result in audited:
        reasons += [f"check:{c['name']}:{result['camera_id']}" for c in result["checks"] if not c["ok"]]

    # A camera that cannot see the result says "unclear"; it does not contradict one that can.
    outcomes = {f["outcome"] for f in findings} - {"unclear"}
    if len(outcomes) == 1:
        record["outcome"] = outcomes.pop()
    else:
        record["outcome"] = "unclear"
        if outcomes:
            reasons.append("camera_disagreement:outcome")
    if record["outcome"] != "success":
        reasons.append(f"outcome:{record['outcome']}")

    record["flags"] = sorted({flag for f in findings for flag in f["flags"]})
    reasons += [f"flag:{flag}" for flag in record["flags"]]
    reasons += sorted({f"abstained:{a}" for f in findings for a in f["abstained"]})
    if any(f["boundary_confidence"] == "low" for f in findings):
        reasons.append("low_boundary_confidence")

    windows = [(f["usable_start_s"], f["usable_end_s"]) for f in findings if f["usable_start_s"] is not None]
    if not windows:
        reasons.append("no_usable_window")
        return
    starts, ends = zip(*windows, strict=True)
    # Keep everything any camera saw as activity.
    record["usable_start_s"], record["usable_end_s"] = min(starts), max(ends)
    if max(starts) - min(starts) > BOUNDARY_TOLERANCE_S or max(ends) - min(ends) > BOUNDARY_TOLERANCE_S:
        reasons.append("camera_disagreement:boundaries")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
