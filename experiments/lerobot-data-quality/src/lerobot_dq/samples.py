"""Sample inputs: synthetic clips for the offline demo, and public LeRobot episodes for live runs.

Derived clips (padded, truncated, joined) are new files. Originals are never modified.
"""

from __future__ import annotations

import json
import os
import urllib.request
from fractions import Fraction
from pathlib import Path

import av

from .lerobot import manifest_from_lerobot
from .manifest import SCHEMA_VERSION
from .video import cut_clip

PUBLIC_REPO = "lerobot/svla_so101_pickplace"
PUBLIC_REVISION = "f641879e22172be7e8161d5e6c1503c2d2feb657"

_HF = "https://huggingface.co"


def make_synthetic(
    dest: str | Path, *, project="demo", collection="pick-place", batch="batch-001"
) -> tuple[dict, list]:
    """Small generated clips covering each case the audit must tell apart.

    Returns the manifest and a reference list. The reference doubles as the answer key
    for the mock analyzer, so the offline demo produces a meaningful report.
    """
    media = Path(dest).resolve() / "media"
    media.mkdir(parents=True, exist_ok=True)
    cameras = ["front", "wrist"]
    fps = 15

    def clip(name: str, segments: list[tuple[float, bool]]) -> str:
        path = media / name
        if not path.exists():
            write_synthetic_clip(path, segments, fps=fps)
        return str(path)

    episode = [(0.5, False), (3.0, True), (0.5, False)]
    episodes, reference = [], []

    # Three episodes in one file per camera, like a LeRobot v3 shard.
    for index in range(3):
        episodes.append(
            {
                "episode_id": f"shard-{index:03d}",
                "cameras": [
                    {
                        "camera_id": c,
                        "uri": clip(f"shard_{c}.mp4", episode * 3),
                        "start_s": 4.0 * index,
                        "end_s": 4.0 * index + 4.0,
                    }
                    for c in cameras
                ],
            }
        )
        reference.append(
            {
                "episode_id": f"shard-{index:03d}",
                "usable_start_s": 0.5,
                "usable_end_s": 3.5,
                "outcome": "success",
                "expected_status": "pass",
            }
        )

    def whole(episode_id: str, name: str, segments, only: list[str] | None = None) -> None:
        episodes.append(
            {
                "episode_id": episode_id,
                "cameras": [{"camera_id": c, "uri": clip(f"{name}_{c}.mp4", segments)} for c in only or cameras],
            }
        )

    whole("padded-000", "padded", [(2.5, False), (3.0, True), (2.5, False)])
    reference.append(
        {
            "episode_id": "padded-000",
            "usable_start_s": 2.5,
            "usable_end_s": 5.5,
            "outcome": "success",
            "expected_status": "pass",
            "pad_head_s": 2.5,
            "pad_tail_s": 2.5,
        }
    )

    whole("failed-000", "failed", episode)
    reference.append(
        {
            "episode_id": "failed-000",
            "usable_start_s": 0.5,
            "usable_end_s": 3.5,
            "outcome": "failure",
            "expected_status": "review",
        }
    )

    whole("occluded-000", "occluded", episode)
    reference.append(
        {
            "episode_id": "occluded-000",
            "usable_start_s": 0.5,
            "usable_end_s": 3.5,
            "outcome": "success",
            "flags": ["occlusion"],
            "expected_status": "review",
        }
    )

    # The file holds 2 s but the manifest claims 4 s.
    whole("truncated-000", "truncated", [(0.5, False), (1.5, True)])
    for camera in episodes[-1]["cameras"]:
        camera.update(start_s=0.0, end_s=4.0)
    reference.append({"episode_id": "truncated-000", "expected_status": "not_assessable"})

    whole("corrupt-000", "corrupt", episode, only=["wrist"])
    corrupt = media / "corrupt_front.mp4"
    corrupt.write_bytes(os.urandom(4096))
    episodes[-1]["cameras"].insert(0, {"camera_id": "front", "uri": str(corrupt)})
    reference.append({"episode_id": "corrupt-000", "expected_status": "not_assessable"})

    whole("missing-000", "missing", episode, only=["wrist"])
    episodes[-1]["cameras"].insert(0, {"camera_id": "front", "uri": str(media / "never_uploaded_front.mp4")})
    reference.append({"episode_id": "missing-000", "expected_status": "not_assessable"})

    whole("one-camera-000", "one_camera", episode, only=["front"])
    reference.append({"episode_id": "one-camera-000", "expected_status": "not_assessable"})

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "project": project,
        "collection": collection,
        "batch": batch,
        "task": "move the block to the right side of the table",
        "expected_cameras": cameras,
        "source": {"format": "synthetic"},
        "episodes": episodes,
    }
    return manifest, reference


def synthetic_manifest(
    dest: str | Path, items: int, *, project="scale", collection="synthetic", batch="batch-001"
) -> dict:
    """A large manifest that reuses one small shard, for exercising the workflow at scale."""
    manifest, _ = make_synthetic(dest, project=project, collection=collection, batch=batch)
    shard = [e for e in manifest["episodes"] if e["episode_id"].startswith("shard-")]
    per_episode = len(manifest["expected_cameras"])
    manifest["episodes"] = [
        {"episode_id": f"ep-{index:06d}", "cameras": shard[index % len(shard)]["cameras"]}
        for index in range(-(-items // per_episode))
    ]
    return manifest


def write_synthetic_clip(path: Path, segments: list[tuple[float, bool]], *, fps: int = 15, size=(320, 240)) -> None:
    """A block on a table. Each segment is (seconds, moving); the block only moves when asked to."""
    width, height = size
    block = 40
    background = bytes((38, 42, 50)) * width * height
    colour = bytes((230, 120, 60)) * block
    position = 0.0

    with av.open(str(path), "w") as output:
        stream = output.add_stream("libx264", rate=fps)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        stream.options = {"preset": "ultrafast", "crf": "30", "g": str(fps)}
        index = 0
        for seconds, moving in segments:
            count = round(seconds * fps)
            for _ in range(count):
                if moving:
                    position += (width - block - 20) / count
                x = 10 + int(position) % (width - block - 10)
                image = bytearray(background)
                for y in range(100, 100 + block):
                    start = (y * width + x) * 3
                    image[start : start + block * 3] = colour
                frame = av.VideoFrame(width, height, "rgb24")
                frame.planes[0].update(bytes(image))
                frame.pts = index
                frame.time_base = Fraction(1, fps)
                index += 1
                for packet in stream.encode(frame):
                    output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)


def make_public_samples(
    dest: str | Path,
    *,
    project: str = "svla-so101",
    collection: str = "pickplace",
    batch: str = "sample-001",
    controls: tuple[int, ...] = (0, 1, 2, 3, 4, 5),
    padded: tuple[tuple[int, float, float], ...] = (
        (1, 3.0, 4.0),
        (2, 2.0, 0.0),
        (3, 0.0, 5.0),
        (4, 6.0, 3.0),
    ),
    truncated: int = 6,
    joined: tuple[int, int] = (7, 8),
) -> dict:
    """Download a few episodes of the pinned public dataset and derive test clips from them.

    Controls are audited straight from the original shard using metadata offsets. Padded
    clips hold the first and last frame for a known time, so the idle padding is known exactly.
    One episode is cut to half its length and listed twice: once claiming the full length
    (a truncated input) and once as it is (a valid recording of an unfinished attempt).
    """
    dest = Path(dest).resolve()
    dataset = dest / "media" / "dataset"
    derived = dest / "media" / "derived"
    derived.mkdir(parents=True, exist_ok=True)
    download_lerobot(PUBLIC_REPO, PUBLIC_REVISION, dataset)

    provenance = {"repo_id": PUBLIC_REPO, "revision": PUBLIC_REVISION, "license": "apache-2.0"}
    wanted = sorted({*controls, *(p[0] for p in padded), truncated, *joined})
    full = manifest_from_lerobot(
        dataset, project=project, collection=collection, batch=batch, episodes=wanted, source=provenance
    )
    by_index = {int(e["episode_id"].split("_")[1]): e for e in full["episodes"]}
    episodes = [by_index[i] for i in controls]
    reference = []

    for index, head, tail in padded:
        original = by_index[index]
        cameras = []
        for camera in original["cameras"]:
            out = derived / f"padded_{index:06d}_{camera['camera_id']}.mp4"
            if not out.exists():
                _reencode(camera["uri"], camera["start_s"], camera["end_s"], out, head, tail)
            cameras.append({"camera_id": camera["camera_id"], "uri": str(out)})
        episode_id = f"{original['episode_id']}-padded"
        episodes.append({"episode_id": episode_id, "task": original.get("task"), "cameras": cameras})
        reference.append(
            {
                "episode_id": episode_id,
                "control_episode_id": original["episode_id"],
                "pad_head_s": head,
                "pad_tail_s": tail,
            }
        )

    original = by_index[truncated]
    cameras = []
    for camera in original["cameras"]:
        length = camera["end_s"] - camera["start_s"]
        out = derived / f"truncated_{truncated:06d}_{camera['camera_id']}.mp4"
        if not out.exists():
            _reencode(camera["uri"], camera["start_s"], camera["start_s"] + length / 2, out)
        # The manifest still claims the full length.
        cameras.append({"camera_id": camera["camera_id"], "uri": str(out), "start_s": 0.0, "end_s": length})
    episode_id = f"{original['episode_id']}-truncated"
    episodes.append({"episode_id": episode_id, "task": original.get("task"), "cameras": cameras})
    reference.append({"episode_id": episode_id, "expected_status": "not_assessable"})

    # The same half-length files, declared honestly: a valid recording of an attempt that was not finished.
    episode_id = f"{original['episode_id']}-incomplete"
    whole_files = [{"camera_id": c["camera_id"], "uri": c["uri"]} for c in cameras]
    episodes.append({"episode_id": episode_id, "task": original.get("task"), "cameras": whole_files})
    reference.append({"episode_id": episode_id, "expected_status": "review"})

    first, second = by_index[joined[0]], by_index[joined[1]]
    boundary_tests = []
    for a, b in zip(first["cameras"], second["cameras"], strict=True):
        out = derived / f"joined_{joined[0]:06d}_{joined[1]:06d}_{a['camera_id']}.mp4"
        if not out.exists():
            data, _ = cut_clip(a["uri"], a["start_s"], b["end_s"])
            out.write_bytes(data)
        boundary_tests.append(
            {
                "uri": str(out),
                "camera_id": a["camera_id"],
                "task": first.get("task"),
                "expected_boundary_s": a["end_s"] - a["start_s"],
            }
        )

    manifest = {**full, "episodes": episodes}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (dest / "reference.jsonl").write_text("".join(json.dumps(r) + "\n" for r in reference))
    (dest / "boundary-tests.json").write_text(json.dumps(boundary_tests, indent=2))
    return manifest


def download_lerobot(repo_id: str, revision: str, dest: Path) -> None:
    """Fetch metadata and videos of a LeRobot dataset at a pinned revision. Skips files already present."""
    listing = []
    for folder in ("meta", "videos"):
        url = f"{_HF}/api/datasets/{repo_id}/tree/{revision}/{folder}?recursive=true"
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
            listing += [entry["path"] for entry in json.load(response) if entry["type"] == "file"]
    for path in listing:
        if path.endswith(("stats.json", "stats.parquet")):
            continue
        target = dest / path
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(target.suffix + ".part")
        urllib.request.urlretrieve(f"{_HF}/datasets/{repo_id}/resolve/{revision}/{path}", partial)  # noqa: S310
        partial.rename(target)


def _reencode(source: str, start_s: float, end_s: float, out: Path, head_s: float = 0.0, tail_s: float = 0.0) -> None:
    """Re-encode a clip range to H.264, holding the first and last frame for the padding."""
    with av.open(source) as container:
        stream = container.streams.video[0]
        fps = stream.average_rate
        half = 0.5 / float(fps)
        if start_s:
            container.seek(int(start_s / stream.time_base), stream=stream, backward=True)
        frames = []
        for frame in container.decode(stream):
            at = float(frame.pts * stream.time_base)
            if at < start_s - half:
                continue
            if at >= end_s - half:
                break
            frames.append(frame)

    sequence = [frames[0]] * round(head_s * float(fps)) + frames + [frames[-1]] * round(tail_s * float(fps))
    with av.open(str(out), "w") as output:
        encoder = output.add_stream("libx264", rate=fps)
        encoder.width, encoder.height, encoder.pix_fmt = stream.width, stream.height, "yuv420p"
        encoder.options = {"crf": "24", "g": "30"}
        for index, frame in enumerate(sequence):
            copy = frame.reformat(format="yuv420p")
            copy.pts = index
            copy.time_base = Fraction(1, fps)
            for packet in encoder.encode(copy):
                output.mux(packet)
        for packet in encoder.encode():
            output.mux(packet)
