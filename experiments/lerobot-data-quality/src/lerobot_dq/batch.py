"""Batch lifecycle: register a manifest, run its items, write reports, roll up the collection.

One manifest is one batch. A collection is whatever batches share its id, however many
days apart they arrive, so nothing here waits for a collection to be "finished".
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from .analyzers import Analyzer
from .audit import fuse_episode, processing_error_result, result_key, run_item
from .errors import ProcessingError
from .manifest import (
    SCHEMA_VERSION,
    Manifest,
    ManifestError,
    check_sources,
    digest,
    parse_manifest,
    to_dict,
)
from .report import MAX_ROWS, batch_report, collection_report
from .store import PreconditionFailed, SourceResolver, Store

STATUSES = ("pass", "review", "not_assessable", "processing_error")


def state_key(project: str, collection: str, batch: str) -> str:
    return f"state/{project}/{collection}/{batch}.json"


def work_prefix(project: str, collection: str, batch: str) -> str:
    return f"work/{project}/{collection}/{batch}/"


def report_prefix(project: str, collection: str, batch: str) -> str:
    return f"reports/{project}/{collection}/batches/{batch}/"


def register_batch(
    store: Store,
    raw: bytes,
    *,
    owner: str,
    key: str | None = None,
    allowed_prefixes: list[str] | None = None,
    clock=None,
) -> dict:
    """Validate a manifest and claim its batch id.

    Returns an action: `process`, `duplicate` (same content already claimed, nothing to do)
    or `rejected` (invalid, or different content under an existing batch id).
    `owner` identifies the caller, so a retry by the same execution is not seen as a duplicate.
    """
    now = (clock or _now)()
    try:
        data = json.loads(raw)
        manifest = parse_manifest(data, key=key)
        if allowed_prefixes is not None:
            check_sources(manifest, allowed_prefixes)
    except ManifestError as exc:
        return _reject(store, f"rejections/_invalid/{_sha(raw)}.json", key, exc.problems, now)
    except ValueError as exc:
        return _reject(store, f"rejections/_invalid/{_sha(raw)}.json", key, [f"not valid JSON: {exc}"], now)

    ids = (manifest.project, manifest.collection, manifest.batch)
    content = digest(data)
    claim = {
        "project": manifest.project,
        "collection": manifest.collection,
        "batch": manifest.batch,
        "retry_of": manifest.retry_of,
        "digest": content,
        "status": "running",
        "owner": owner,
        "attempts": 1,
        "episodes": len(manifest.episodes),
        "items": manifest.item_count,
        "registered_at": now,
        "updated_at": now,
    }
    try:
        store.put(state_key(*ids), _json(claim), if_none_match=True)
    except PreconditionFailed:
        existing, etag = store.get_with_etag(state_key(*ids))
        current = json.loads(existing)
        if current["digest"] != content:
            problem = f"batch {manifest.batch} already exists with different content; use a new batch id"
            rejection = f"rejections/{'/'.join(ids)}/{content[:16]}.json"
            return _reject(store, rejection, key, [problem], now)
        if current["owner"] != owner:
            if current["status"] != "failed":
                return {
                    "action": "duplicate",
                    "reason": f"batch is already {current['status']}",
                    **_ids(manifest),
                }
            # Same manifest after a failed run: take the batch over and reuse what was persisted.
            current.update(status="running", owner=owner, attempts=current["attempts"] + 1, updated_at=now)
            current.pop("error", None)
            try:
                store.put(state_key(*ids), _json(current), if_match=etag)
            except PreconditionFailed:
                return {"action": "duplicate", "reason": "another run took the batch over", **_ids(manifest)}

    prefix = work_prefix(*ids)
    items = [
        {
            **_ids(manifest),
            **({"retry_of": manifest.retry_of} if manifest.retry_of else {}),
            "episode_id": episode.episode_id,
            "camera_id": camera.camera_id,
            "uri": camera.uri,
            "start_s": camera.start_s,
            "end_s": camera.end_s,
            "task": episode.task or manifest.task,
        }
        for episode in manifest.episodes
        for camera in episode.cameras
    ]
    # The audit runs against this copy, so later changes to the uploaded file cannot affect it.
    store.put(prefix + "manifest.json", _json(to_dict(manifest)))
    store.put(prefix + "items.jsonl", "".join(json.dumps(i) + "\n" for i in items).encode())
    return {
        "action": "process",
        **_ids(manifest),
        "digest": content,
        "episodes": len(manifest.episodes),
        "items": len(items),
        "work_key": prefix + "items.jsonl",
    }


def finalize_batch(store: Store, project: str, collection: str, batch: str, *, clock=None) -> dict:
    """Combine item results into reports and mark the batch complete."""
    now = (clock or _now)()
    ids = (project, collection, batch)
    manifest = parse_manifest(json.loads(store.get(work_prefix(*ids) + "manifest.json")))

    def fuse(episode) -> dict:
        results = {}
        for camera in episode.cameras:
            stored = store.get(result_key(*ids, episode.episode_id, camera.camera_id))
            results[camera.camera_id] = json.loads(stored) if stored else None
        return fuse_episode(manifest, episode, results)

    # Records are written out and counted one at a time, so memory does not grow with their detail.
    tally, lines = _Tally(), []
    with ThreadPoolExecutor(max_workers=32) as pool:
        for record in pool.map(fuse, manifest.episodes):
            lines.append(json.dumps(record) + "\n")
            tally.add(record)

    prefix = report_prefix(*ids)
    summary = tally.summary(manifest, now)
    summary["reports"] = {
        "episodes": prefix + "episodes.jsonl",
        "report": prefix + "report.md",
        "accepted": prefix + "accepted-episodes.json",
        "retry_manifest": None,
    }
    if tally.failed:
        summary["reports"]["retry_manifest"] = prefix + "retry-manifest.json"
        store.put(prefix + "retry-manifest.json", _json(_retry_manifest(manifest, set(tally.failed))))
    else:
        store.delete(prefix + "retry-manifest.json")

    store.put(prefix + "episodes.jsonl", "".join(lines).encode())
    store.put(prefix + "accepted-episodes.json", _json({**_ids(manifest), "episodes": tally.accepted}))
    store.put(prefix + "report.md", batch_report(summary, tally.first).encode())
    store.put(prefix + "summary.json", _json(summary))

    _update_state(store, ids, status="complete", completed_at=now, updated_at=now, counts=summary["counts"])
    update_collection_summary(store, project, collection, clock=clock)
    return summary


def mark_batch_failed(store: Store, project: str, collection: str, batch: str, error: str, *, clock=None) -> None:
    now = (clock or _now)()
    _update_state(store, (project, collection, batch), status="failed", error=error[:2000], updated_at=now)
    update_collection_summary(store, project, collection, clock=clock)


def update_collection_summary(store: Store, project: str, collection: str, *, clock=None) -> dict:
    """Recompute the collection roll-up from batch state.

    Batches of one collection can finish at the same moment, so the write is conditional
    on the summary not having changed since it was read, and is recomputed if it has.
    """
    key = f"reports/{project}/{collection}/collection-summary.json"
    for _ in range(8):
        before = store.get_with_etag(key)
        rollup = _roll_up(store, project, collection, (clock or _now)())
        try:
            if before is None:
                store.put(key, _json(rollup), if_none_match=True)
            else:
                store.put(key, _json(rollup), if_match=before[1])
        except PreconditionFailed:
            continue
        store.put(f"reports/{project}/{collection}/collection-summary.md", collection_report(rollup).encode())
        return rollup
    raise ProcessingError("collection_summary", "collection summary kept changing; try again", retryable=True)


def run_local(
    store: Store,
    raw: bytes,
    analyzer: Analyzer,
    resolver: SourceResolver,
    *,
    owner: str,
    concurrency: int = 4,
    allowed_prefixes: list[str] | None = None,
    attempts: int = 3,
    backoff_s: float = 2.0,
    clock=None,
) -> dict:
    """The whole workflow in one process: what Step Functions does in the deployed stack."""
    registered = register_batch(store, raw, owner=owner, allowed_prefixes=allowed_prefixes, clock=clock)
    if registered["action"] != "process":
        return {"registered": registered, "summary": None}
    ids = (registered["project"], registered["collection"], registered["batch"])
    try:
        items = [json.loads(line) for line in store.get(registered["work_key"]).decode().splitlines()]
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            list(pool.map(lambda item: _run_with_retry(store, item, analyzer, resolver, attempts, backoff_s), items))
        summary = finalize_batch(store, *ids, clock=clock)
    except Exception as exc:
        mark_batch_failed(store, *ids, f"{type(exc).__name__}: {exc}", clock=clock)
        raise
    return {"registered": registered, "summary": summary}


def _run_with_retry(store, item, analyzer, resolver, attempts, backoff_s) -> None:
    for attempt in range(1, attempts + 1):
        try:
            run_item(store, item, analyzer, resolver, raise_retryable=attempt < attempts)
            return
        except ProcessingError:
            time.sleep(backoff_s * 2 ** (attempt - 1))
        except Exception as exc:
            # One bad item must not stop the batch.
            key = result_key(*(item[k] for k in ("project", "collection", "batch", "episode_id", "camera_id")))
            error = processing_error_result(item, "internal", f"{type(exc).__name__}: {exc}")
            store.put(key, json.dumps(error).encode())
            return


class _Tally:
    """Running totals over episode records."""

    def __init__(self):
        self.counts = Counter({status: 0 for status in STATUSES})
        self.outcomes, self.reasons, self.usage = Counter(), Counter(), Counter()
        self.failed, self.accepted, self.first, self.episode_ids = [], [], [], []
        self.model = None

    def add(self, record: dict) -> None:
        self.counts[record["status"]] += 1
        self.episode_ids.append(record["episode_id"])
        if record["outcome"]:
            self.outcomes[record["outcome"]] += 1
        self.reasons.update({_reason_family(reason) for reason in record["reasons"]})
        for camera in record["cameras"]:
            model = camera.get("finding", {}).get("model", {})
            self.usage.update({name: model.get(name, 0) for name in ("calls", "input_tokens", "output_tokens")})
        self.model = self.model or record.get("model")
        if record["status"] == "processing_error":
            self.failed.append(record["episode_id"])
        if record["status"] == "pass":
            window = {name: record[name] for name in ("episode_id", "usable_start_s", "usable_end_s")}
            self.accepted.append(window)
        if len(self.first) < MAX_ROWS:
            self.first.append(record)

    def summary(self, manifest: Manifest, now: str) -> dict:
        summary = {
            **_ids(manifest),
            "retry_of": manifest.retry_of,
            "completed_at": now,
            "episodes": len(self.episode_ids),
            "items": manifest.item_count,
            "counts": dict(self.counts),
            "outcomes": dict(self.outcomes),
            "reasons": dict(self.reasons.most_common()),
            "model": self.model,
            "usage": {name: self.usage[name] for name in ("calls", "input_tokens", "output_tokens")},
            "processing_error_episodes": self.failed,
        }
        if manifest.retry_of:
            summary["episode_ids"] = self.episode_ids
        return summary


def _reason_family(reason: str) -> str:
    """`input:camera_1:missing` -> `input:missing`, so reasons can be counted across cameras."""
    parts = reason.split(":")
    if parts[0] in ("input", "processing"):
        return f"{parts[0]}:{parts[-1]}"
    if parts[0] == "check":
        return ":".join(parts[:2])
    if parts[0] == "missing_camera":
        return parts[0]
    return reason


def _retry_manifest(manifest: Manifest, failed: set[str]) -> dict:
    """A new batch holding only the episodes that hit processing errors."""
    match = re.fullmatch(r"(.*)-retry(\d+)", manifest.batch)
    base, number = (match.group(1), int(match.group(2)) + 1) if match else (manifest.batch, 1)
    retry = to_dict(manifest)
    retry["batch"] = f"{base[:52]}-retry{number}"
    retry["retry_of"] = manifest.batch
    retry["episodes"] = [e for e in retry["episodes"] if e["episode_id"] in failed]
    return retry


def _roll_up(store: Store, project: str, collection: str, now: str) -> dict:
    states = [json.loads(store.get(key)) for key in store.list(f"state/{project}/{collection}/")]
    states.sort(key=lambda s: (s["registered_at"], s["batch"]))

    summaries = {}
    for state in states:
        if state["status"] == "complete":
            raw = store.get(report_prefix(project, collection, state["batch"]) + "summary.json")
            if raw:
                summaries[state["batch"]] = json.loads(raw)

    totals = Counter({"episodes": 0, **{status: 0 for status in STATUSES}})
    for summary in summaries.values():
        totals.update(summary["counts"])
        totals["episodes"] += summary["episodes"]
    for summary in summaries.values():
        parent = summaries.get(summary.get("retry_of"))
        if parent:
            # Episodes redone by a retry batch are counted once, with their newer result.
            redone = set(summary["episode_ids"]) & set(parent["processing_error_episodes"])
            totals["processing_error"] -= len(redone)
            totals["episodes"] -= len(redone)

    return {
        "schema_version": SCHEMA_VERSION,
        "project": project,
        "collection": collection,
        "updated_at": now,
        "totals": dict(totals),
        "pending_batches": [s["batch"] for s in states if s["status"] == "running"],
        "failed_batches": [s["batch"] for s in states if s["status"] == "failed"],
        "batches": [
            {
                "batch": s["batch"],
                "status": s["status"],
                "retry_of": s.get("retry_of"),
                "registered_at": s["registered_at"],
                "completed_at": s.get("completed_at"),
                "episodes": s["episodes"],
                "counts": s.get("counts"),
                "error": s.get("error"),
                "report": report_prefix(project, collection, s["batch"]) + "report.md"
                if s["status"] == "complete"
                else None,
            }
            for s in states
        ],
    }


def _update_state(store: Store, ids: tuple[str, str, str], **changes) -> None:
    state = json.loads(store.get(state_key(*ids)))
    state.update(changes)
    store.put(state_key(*ids), _json(state))


def _reject(store: Store, rejection_key: str, key: str | None, problems: list[str], now: str) -> dict:
    store.put(rejection_key, _json({"manifest_key": key, "rejected_at": now, "problems": problems}))
    return {"action": "rejected", "reason": "; ".join(problems)[:1000], "rejection_key": rejection_key}


def _ids(manifest: Manifest) -> dict:
    return {"project": manifest.project, "collection": manifest.collection, "batch": manifest.batch}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _json(value: dict) -> bytes:
    return json.dumps(value, indent=2).encode()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
