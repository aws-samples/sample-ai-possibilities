import json

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from lerobot_dq.lerobot import manifest_from_lerobot
from lerobot_dq.manifest import parse_manifest

CAMERAS = ("observation.images.up", "observation.images.side")


def write_info(root, version, video_path):
    features = {key: {"dtype": "video"} for key in CAMERAS} | {"action": {"dtype": "float32"}}
    info = {"codebase_version": version, "fps": 30, "chunks_size": 1000, "video_path": video_path, "features": features}
    (root / "meta").mkdir(parents=True)
    (root / "meta" / "info.json").write_text(json.dumps(info))


@pytest.fixture
def dataset_v3(tmp_path):
    """Three episodes packed into one MP4 per camera, offsets in a parquet file."""
    write_info(tmp_path, "v3.0", "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4")
    bounds = [(0.0, 10.1), (10.1, 18.5), (18.5, 26.0)]
    columns = {"episode_index": [0, 1, 2], "tasks": [["pick the brick"]] * 3, "stats/action/mean": [0.1, 0.2, 0.3]}
    for key in CAMERAS:
        columns[f"videos/{key}/chunk_index"] = [0, 0, 0]
        columns[f"videos/{key}/file_index"] = [0, 0, 0]
        columns[f"videos/{key}/from_timestamp"] = [b[0] for b in bounds]
        columns[f"videos/{key}/to_timestamp"] = [b[1] for b in bounds]
    folder = tmp_path / "meta" / "episodes" / "chunk-000"
    folder.mkdir(parents=True)
    pq.write_table(pa.table(columns), folder / "file-000.parquet")
    return tmp_path


def build(root, **options):
    return manifest_from_lerobot(root, project="p", collection="c", batch="b", **options)


def test_v3_episodes_share_a_shard_and_carry_their_offsets(dataset_v3):
    manifest = build(dataset_v3, uri_prefix="s3://bucket/uploads/p/c/dataset/")
    parse_manifest(manifest)

    assert [e["episode_id"] for e in manifest["episodes"]] == ["episode_000000", "episode_000001", "episode_000002"]
    assert manifest["expected_cameras"] == list(CAMERAS)
    second = manifest["episodes"][1]
    assert second["task"] == "pick the brick"
    assert second["cameras"][0] == {
        "camera_id": "observation.images.up",
        "uri": "s3://bucket/uploads/p/c/dataset/videos/observation.images.up/chunk-000/file-000.mp4",
        "start_s": 10.1,
        "end_s": 18.5,
    }
    # One file, three episodes: the file is never treated as a single episode.
    assert len({e["cameras"][0]["uri"] for e in manifest["episodes"]}) == 1


def test_episode_and_camera_selection(dataset_v3):
    manifest = build(dataset_v3, episodes=[2], cameras=["observation.images.side"], source={"revision": "abc"})
    assert [e["episode_id"] for e in manifest["episodes"]] == ["episode_000002"]
    assert manifest["expected_cameras"] == ["observation.images.side"]
    assert manifest["source"] == {"format": "lerobot", "codebase_version": "v3.0", "revision": "abc"}
    assert manifest["episodes"][0]["cameras"][0]["uri"].startswith(str(dataset_v3.resolve()))

    with pytest.raises(ValueError, match="episodes not in the dataset"):
        build(dataset_v3, episodes=[7])
    with pytest.raises(ValueError, match="cameras not in the dataset"):
        build(dataset_v3, cameras=["observation.images.front"])


def test_v2_has_one_file_per_episode_and_no_offsets(tmp_path):
    write_info(tmp_path, "v2.1", "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4")
    lines = [{"episode_index": i, "tasks": ["stack cups"], "length": 100} for i in range(2)]
    (tmp_path / "meta" / "episodes.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    manifest = build(tmp_path, uri_prefix="s3://bucket/groot-data/ur3/dataset")
    parse_manifest(manifest)
    assert manifest["episodes"][1]["cameras"][1] == {
        "camera_id": "observation.images.side",
        "uri": "s3://bucket/groot-data/ur3/dataset/videos/chunk-000/observation.images.side/episode_000001.mp4",
    }
