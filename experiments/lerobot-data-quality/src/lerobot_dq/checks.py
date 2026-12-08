"""Deterministic checks on one decoded clip. No model involved."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .video import ClipStats

GAP_FRAMES = 1.5
DURATION_TOLERANCE_S = 0.2
# Container durations are less exact than a range declared in the manifest.
CONTAINER_TOLERANCE_S = 1.0
MIN_DECODED_RATIO = 0.95


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    # A failed blocking check means the input cannot be assessed at all.
    blocking: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def run_checks(stats: ClipStats, start_s: float | None, end_s: float | None) -> list[Check]:
    return [_decode(stats), _duration(stats, start_s, end_s), _timestamps(stats)]


def _decode(stats: ClipStats) -> Check:
    if stats.frames == 0 or stats.decoded_frames == 0:
        return Check("decode", False, "no frames decoded in the requested range", blocking=True)
    # In keyframe mode only a sample of frames is decoded, so the counts are not comparable.
    ok = stats.decode_mode == "keyframes" or stats.decoded_frames >= MIN_DECODED_RATIO * stats.frames
    detail = (
        f"decoded {stats.decoded_frames} of {stats.frames} frames ({stats.decode_mode}), "
        f"{stats.codec} {stats.width}x{stats.height} @ {stats.fps:g} fps"
    )
    return Check("decode", ok, detail, blocking=True)


def _duration(stats: ClipStats, start_s: float | None, end_s: float | None) -> Check:
    expected_end = end_s if end_s is not None else stats.container_duration_s
    if stats.frames == 0 or expected_end is None or not stats.fps:
        return Check("duration", True, "not checked", blocking=True)
    expected_start = start_s or 0.0
    found_end = stats.last_frame_s + 1 / stats.fps
    tolerance = DURATION_TOLERANCE_S if end_s is not None else CONTAINER_TOLERANCE_S
    ok = stats.first_frame_s <= expected_start + tolerance and found_end >= expected_end - tolerance
    detail = f"expected {expected_start:.2f}-{expected_end:.2f} s, found {stats.first_frame_s:.2f}-{found_end:.2f} s"
    return Check("duration", ok, detail, blocking=True)


def _timestamps(stats: ClipStats) -> Check:
    if stats.frames < 2 or not stats.fps:
        return Check("timestamps", True, "not checked")
    limit = GAP_FRAMES / stats.fps
    ok = stats.duplicate_timestamps == 0 and stats.max_gap_s <= limit
    detail = f"largest gap {stats.max_gap_s * 1000:.0f} ms (limit {limit * 1000:.0f} ms)"
    if stats.duplicate_timestamps:
        detail += f", {stats.duplicate_timestamps} duplicate timestamps"
    return Check("timestamps", ok, detail)
