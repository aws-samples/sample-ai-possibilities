"""Batch manifest: the only thing that identifies an upload.

A manifest names a project, a collection and a batch, and lists episodes with the
camera recordings that belong to each. Several episodes may point at the same MP4
with different time ranges (LeRobot v3 shards).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

SCHEMA_VERSION = 1
# Recordings (episode x camera) in one batch. Larger sets go in several batches of the same collection.
MAX_ITEMS = 20_000

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ManifestError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class CameraSource:
    camera_id: str
    uri: str
    start_s: float | None = None
    end_s: float | None = None


@dataclass(frozen=True)
class Episode:
    episode_id: str
    cameras: tuple[CameraSource, ...]
    task: str | None = None


@dataclass(frozen=True)
class Manifest:
    project: str
    collection: str
    batch: str
    episodes: tuple[Episode, ...]
    expected_cameras: tuple[str, ...]
    task: str | None = None
    retry_of: str | None = None
    source: dict = field(default_factory=dict)

    @property
    def item_count(self) -> int:
        return sum(len(e.cameras) for e in self.episodes)


def manifest_key(project: str, collection: str, batch: str) -> str:
    return f"manifests/{project}/{collection}/{batch}.json"


def digest(data: dict) -> str:
    """Content hash that ignores key order and whitespace."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def parse_manifest(data: object, *, key: str | None = None) -> Manifest:
    """Validate a manifest and return it. Raises ManifestError listing every problem."""
    problems: list[str] = []
    if not isinstance(data, dict):
        raise ManifestError(["manifest must be a JSON object"])

    if data.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}")

    ids = {name: data.get(name) for name in ("project", "collection", "batch")}
    for name, value in ids.items():
        if not _valid_id(value):
            problems.append(f"{name} must match {_ID.pattern}")
    if not problems and key is not None and key != manifest_key(**ids):
        problems.append(f"manifest key {key!r} does not match its content ({manifest_key(**ids)})")

    retry_of = data.get("retry_of")
    if retry_of is not None and not _valid_id(retry_of):
        problems.append("retry_of must be a batch id")

    task = _optional_str(data, "task", "manifest", problems)
    episodes = _parse_episodes(data.get("episodes"), problems)

    seen_cameras = sorted({c.camera_id for e in episodes for c in e.cameras})
    expected = data.get("expected_cameras", seen_cameras)
    if not isinstance(expected, list) or not all(_valid_id(c) for c in expected):
        problems.append("expected_cameras must be a list of camera ids")
        expected = seen_cameras

    source = data.get("source", {})
    if not isinstance(source, dict):
        problems.append("source must be an object")
        source = {}

    if problems:
        raise ManifestError(problems)
    return Manifest(
        project=ids["project"],
        collection=ids["collection"],
        batch=ids["batch"],
        episodes=tuple(episodes),
        expected_cameras=tuple(expected),
        task=task,
        retry_of=retry_of,
        source=source,
    )


def check_sources(manifest: Manifest, allowed_prefixes: list[str]) -> None:
    """Reject sources outside the prefixes this project may read.

    Templates may use {project} and {collection}. Without this, a contributor could
    list another project's videos in their own manifest and read them through the report.
    """
    allowed = [p.format(project=manifest.project, collection=manifest.collection) for p in allowed_prefixes]
    outside = sorted(
        {c.uri for e in manifest.episodes for c in e.cameras if not any(c.uri.startswith(p) for p in allowed)}
    )
    if outside:
        shown = ", ".join(outside[:5]) + (" ..." if len(outside) > 5 else "")
        raise ManifestError([f"{len(outside)} source(s) outside the allowed prefixes {allowed}: {shown}"])


def to_dict(manifest: Manifest) -> dict:
    out: dict = {
        "schema_version": SCHEMA_VERSION,
        "project": manifest.project,
        "collection": manifest.collection,
        "batch": manifest.batch,
        "expected_cameras": list(manifest.expected_cameras),
        "episodes": [
            {
                "episode_id": e.episode_id,
                **({"task": e.task} if e.task else {}),
                "cameras": [
                    {
                        "camera_id": c.camera_id,
                        "uri": c.uri,
                        **({"start_s": c.start_s} if c.start_s is not None else {}),
                        **({"end_s": c.end_s} if c.end_s is not None else {}),
                    }
                    for c in e.cameras
                ],
            }
            for e in manifest.episodes
        ],
    }
    if manifest.task:
        out["task"] = manifest.task
    if manifest.retry_of:
        out["retry_of"] = manifest.retry_of
    if manifest.source:
        out["source"] = manifest.source
    return out


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def _optional_str(obj: dict, name: str, where: str, problems: list[str]) -> str | None:
    value = obj.get(name)
    if value is not None and not isinstance(value, str):
        problems.append(f"{where}: {name} must be a string")
        return None
    return value


def _parse_episodes(raw: object, problems: list[str]) -> list[Episode]:
    if not isinstance(raw, list) or not raw:
        problems.append("episodes must be a non-empty list")
        return []
    items = sum(len(e.get("cameras") or []) for e in raw if isinstance(e, dict))
    if items > MAX_ITEMS:
        problems.append(f"too many recordings ({items} > {MAX_ITEMS}); split into several batches")
        return []

    episodes: list[Episode] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        where = f"episodes[{index}]"
        if not isinstance(item, dict) or not _valid_id(item.get("episode_id")):
            problems.append(f"{where}: episode_id must match {_ID.pattern}")
            continue
        episode_id = item["episode_id"]
        where = f"episode {episode_id}"
        if episode_id in seen:
            problems.append(f"{where}: duplicate episode_id")
            continue
        seen.add(episode_id)
        cameras = _parse_cameras(item.get("cameras"), where, problems)
        task = _optional_str(item, "task", where, problems)
        episodes.append(Episode(episode_id=episode_id, cameras=tuple(cameras), task=task))
    return episodes


def _parse_cameras(raw: object, where: str, problems: list[str]) -> list[CameraSource]:
    if not isinstance(raw, list) or not raw:
        problems.append(f"{where}: cameras must be a non-empty list")
        return []
    cameras: list[CameraSource] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or not _valid_id(item.get("camera_id")):
            problems.append(f"{where}: camera_id must match {_ID.pattern}")
            continue
        camera_id = item["camera_id"]
        if camera_id in seen:
            problems.append(f"{where}: duplicate camera_id {camera_id}")
            continue
        seen.add(camera_id)
        uri = item.get("uri")
        if not isinstance(uri, str) or not uri:
            problems.append(f"{where}/{camera_id}: uri is required")
            continue
        start, end = item.get("start_s"), item.get("end_s")
        if not _valid_range(start, end):
            problems.append(f"{where}/{camera_id}: start_s/end_s must be numbers with 0 <= start_s < end_s")
            continue
        cameras.append(CameraSource(camera_id, uri, _as_float(start), _as_float(end)))
    return cameras


def _valid_range(start: object, end: object) -> bool:
    for value in (start, end):
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
            return False
    return start is None or end is None or start < end


def _as_float(value: object) -> float | None:
    return None if value is None else float(value)
