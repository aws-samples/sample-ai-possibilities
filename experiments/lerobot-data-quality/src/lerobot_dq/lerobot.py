"""Build a manifest from LeRobot dataset metadata.

v3 datasets pack many episodes into one MP4 per camera and record each episode's
offsets in meta/episodes/*.parquet. v2 datasets keep one MP4 per episode per camera.
"""

from __future__ import annotations

import json
from pathlib import Path

from .manifest import SCHEMA_VERSION


def manifest_from_lerobot(
    root: str | Path,
    *,
    project: str,
    collection: str,
    batch: str,
    uri_prefix: str | None = None,
    episodes: list[int] | None = None,
    cameras: list[str] | None = None,
    source: dict | None = None,
) -> dict:
    """`uri_prefix` is where the dataset root lives (a folder or s3://bucket/prefix)."""
    root = Path(root)
    info = json.loads((root / "meta" / "info.json").read_text())
    version = info["codebase_version"]
    video_keys = [name for name, feature in info["features"].items() if feature.get("dtype") == "video"]
    if cameras:
        unknown = sorted(set(cameras) - set(video_keys))
        if unknown:
            raise ValueError(f"cameras not in the dataset: {unknown}; available: {video_keys}")
        video_keys = cameras
    prefix = (uri_prefix or str(root.resolve())).rstrip("/")

    rows = _episodes_v3(root) if version.startswith("v3") else _episodes_v2(root)
    wanted = None if episodes is None else set(episodes)
    out = []
    for row in sorted(rows, key=lambda r: r["episode_index"]):
        index = row["episode_index"]
        if wanted is not None and index not in wanted:
            continue
        sources = []
        for key in video_keys:
            if version.startswith("v3"):
                path = info["video_path"].format(
                    video_key=key,
                    chunk_index=row[f"videos/{key}/chunk_index"],
                    file_index=row[f"videos/{key}/file_index"],
                )
                span = {
                    "start_s": row[f"videos/{key}/from_timestamp"],
                    "end_s": row[f"videos/{key}/to_timestamp"],
                }
            else:
                path = info["video_path"].format(
                    video_key=key, episode_chunk=index // info["chunks_size"], episode_index=index
                )
                span = {}
            sources.append({"camera_id": key, "uri": f"{prefix}/{path}", **span})
        episode = {"episode_id": f"episode_{index:06d}", "cameras": sources}
        if row.get("tasks"):
            episode["task"] = row["tasks"][0]
        out.append(episode)

    if wanted is not None and len(out) != len(wanted):
        found = {int(e["episode_id"].split("_")[1]) for e in out}
        raise ValueError(f"episodes not in the dataset: {sorted(wanted - found)}")
    return {
        "schema_version": SCHEMA_VERSION,
        "project": project,
        "collection": collection,
        "batch": batch,
        "expected_cameras": video_keys,
        "source": {"format": "lerobot", "codebase_version": version, **(source or {})},
        "episodes": out,
    }


def _episodes_v3(root: Path) -> list[dict]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError("reading LeRobot v3 metadata needs pyarrow: pip install 'lerobot-dq[lerobot]'") from exc
    rows: list[dict] = []
    for path in sorted((root / "meta" / "episodes").rglob("*.parquet")):
        table = pq.read_table(path)
        keep = [c for c in table.column_names if not c.startswith("stats/")]
        rows += table.select(keep).to_pylist()
    return rows


def _episodes_v2(root: Path) -> list[dict]:
    lines = (root / "meta" / "episodes.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]
