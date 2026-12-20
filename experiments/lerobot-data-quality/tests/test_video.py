import av
import pytest

from lerobot_dq import video
from lerobot_dq.checks import run_checks
from lerobot_dq.errors import InputError
from lerobot_dq.video import cut_clip, probe_clip


def uri(samples, episode_id, camera="front"):
    episode = next(e for e in samples["manifest"]["episodes"] if e["episode_id"] == episode_id)
    return next(c for c in episode["cameras"] if c["camera_id"] == camera)


def test_range_inside_a_shard_is_decoded_exactly(samples):
    camera = uri(samples, "shard-001")
    stats = probe_clip(camera["uri"], camera["start_s"], camera["end_s"])
    assert (stats.frames, stats.decoded_frames) == (60, 60)
    assert stats.first_frame_s == pytest.approx(4.0)
    assert stats.last_frame_s == pytest.approx(8.0 - 1 / 15)
    assert all(check.ok for check in run_checks(stats, camera["start_s"], camera["end_s"]))


def test_whole_file_is_decoded_without_a_range(samples):
    camera = uri(samples, "padded-000")
    stats = probe_clip(camera["uri"], None, None)
    assert stats.frames == stats.decoded_frames == 121  # 2.5 s + 3 s + 2.5 s at 15 fps, rounded per segment
    assert all(check.ok for check in run_checks(stats, None, None))


def test_truncated_clip_fails_the_duration_check(samples):
    camera = uri(samples, "truncated-000")
    stats = probe_clip(camera["uri"], camera["start_s"], camera["end_s"])
    checks = {check.name: check for check in run_checks(stats, camera["start_s"], camera["end_s"])}
    assert checks["decode"].ok
    assert not checks["duration"].ok and checks["duration"].blocking
    assert "expected 0.00-4.00 s, found 0.00-2.00 s" in checks["duration"].detail


def test_corrupt_file_is_an_input_error(samples):
    with pytest.raises(InputError) as error:
        probe_clip(uri(samples, "corrupt-000")["uri"], None, None)
    assert error.value.code == "undecodable"


def test_long_clips_are_checked_on_keyframes(samples, monkeypatch):
    monkeypatch.setattr(video, "FULL_DECODE_LIMIT_S", 1.0)
    camera = uri(samples, "shard-001")
    stats = probe_clip(camera["uri"], camera["start_s"], camera["end_s"])
    assert stats.decode_mode == "keyframes"
    assert stats.frames == 60 and 0 < stats.decoded_frames < 60
    assert all(check.ok for check in run_checks(stats, camera["start_s"], camera["end_s"]))


def test_missing_frames_fail_the_timestamp_check(samples):
    camera = uri(samples, "shard-000")
    stats = probe_clip(camera["uri"], camera["start_s"], camera["end_s"])
    stats.max_gap_s = 3 / stats.fps
    checks = {check.name: check for check in run_checks(stats, camera["start_s"], camera["end_s"])}
    assert not checks["timestamps"].ok and not checks["timestamps"].blocking


def test_cut_clip_copies_the_range_without_touching_the_source(samples, tmp_path):
    camera = uri(samples, "shard-001")
    before = open(camera["uri"], "rb").read()
    data, cut_start = cut_clip(camera["uri"], camera["start_s"], camera["end_s"])
    assert open(camera["uri"], "rb").read() == before
    assert cut_start == pytest.approx(4.0)

    out = tmp_path / "cut.mp4"
    out.write_bytes(data)
    with av.open(str(out)) as container:
        assert sum(1 for _ in container.decode(video=0)) == 60
